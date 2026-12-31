"""Stale-ask taker: buy the asks a fast Binance move has left behind, and log every delay on the way.

Source: the speed study (research/trader-niulai4/latency/summary.md, BTC 5m, Aug 14 to Sep 24).
When a Binance move changes the TWAP fair value of a window by 5c or more within 1 s, the side whose fair value
rose often still shows asks at the old price. A taker that sends 100 ms after the Binance trade made +16% per $
on a $5 clip; at 500 ms nothing was left after fees (150 ms exchange delay from Sep 4).

The lab strategy calls `FairMoveDetector.update` on every Binance update, so the bot reacts to the feed, not to
the 100 ms clock. A decision buys the levels priced at fair - 3c or lower, up to the bot's clip, at the book of
send time + ORDER_LEG_S + a hold drawn from the slower half of the live holds (the paper fill engine does the walk). Live, the same
decision sends a FAK capped at the same limit at once: the exchange adds the hold itself. Each decision writes one JSON
line to the stale-ask log: Binance trade time, our receive time, decision and send time, the book used, the
reaction delay L (Binance trade to order send, in ms), fair value, ask, fee and the row id. Every line also
has the book at the paper fill time (`book_at_fill` for a paper send, `book_at_shadow` for the others). The outcome and PnL
come later from the row (`deploy/box/stale_ask_report.py` joins them); the line also holds the execution
result (`outcome`, `fill_shares`, `fill_spent`) and the mode, so a live bot and its paper twin compare per event.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Deque, Dict, List, Optional, Sequence, Tuple

from _workers.services.strategies.lab.signals import FEEDS

logger = logging.getLogger(__name__)

EVENT_MOVE = 0.05             # fair value change that makes an event
EVENT_LOOKBACK_S = 1.0        # ... within this many seconds
DEAD_TIME_S = 2.0             # no second event on the same side within this time
MARGIN = 0.03                 # buy only levels at fair - MARGIN or lower
# The stale-ask rules and their margin (bot btc_lab_<rule>_5m): the same taker with another limit, so paper
# twins can test it on the same events. staleaskp2 pays up to 2c above fair.
MARGINS: Dict[str, float] = {"staleask": MARGIN, "staleaskm2": 0.02, "staleaskm1": 0.01, "staleaskm0": 0.0,
                             "staleaskp2": -0.02, "hourendtk": 0.01}
# The 1h end-game taker (strategy-lab/mechanism_hour_endgame_v2.md, rule frozen in commit 69512eac; live probe of
# section 8). On an hourly market (settled on the Binance 1h candle: Up if close >= open) every Binance update in the
# last ENDGAME_S[rule] seconds is a decision, not a 5c move: the fair value of Up is
#     F = Phi((ln(S / O) + tick / (2 O)) / (sigma sqrt(tau)))
# with O the first Binance trade at or after the hour start (read from the Binance REST aggTrades, not from the
# forwarded stream: the stream drops a trade at the same price as the last one, and a restart or a reconnect near
# the start loses the first trades), S the update's price, sigma the volatility of the 1 s log returns of the last
# 300 s (floor ENDGAME_SIGMA_FLOOR per sqrt(s); no decision when the buffer has too few ticks for sigma) and tau
# the seconds left (floor 0.05). A side whose best ask a is in [ENDGAME_ASK_LOW, ENDGAME_ASK_HIGH] and has
# F - a - fee(a) >= the margin gets one FAK capped at a (the larger edge wins). One order per market (a side that
# is held after an order with no clean answer blocks the other side too); after a kill, the next decision waits
# ENDGAME_KILL_GAP_S. Skips of the L1 code: a Binance receive gap over ENDGAME_GAP_MAX_S in the last
# ENDGAME_GAP_LOOKBACK_S; live guard (rule 8.9): no decision on an update older than ENDGAME_MAX_FEED_AGE_MS
# (receive - trade time). The decision, the paper hold draw and the live send are the stale-ask ones
# (`_stale_decide`).
ENDGAME_S: Dict[str, float] = {"hourendtk": 30.0}
ENDGAME_ASK_LOW, ENDGAME_ASK_HIGH = 0.50, 0.99
ENDGAME_KILL_GAP_S = 1.0
ENDGAME_OPEN_WAIT_MS = 30000          # no trade at or after the start within this time: no open, no trade this hour
ENDGAME_OPEN_RETRY_S = 5.0            # the next REST read of the open after a read with no answer
ENDGAME_SIGMA_FLOOR = 0.3e-4          # per sqrt(s)
ENDGAME_GAP_MAX_S = 60.0              # L1 hour_endgame.GAP_MAX_S
ENDGAME_GAP_LOOKBACK_S = 370.0        # L1: SIGMA_S + 70
ENDGAME_MAX_FEED_AGE_MS = 1000.0
ENDGAME_TICKS: Dict[str, float] = {"btc": 0.01, "eth": 0.01, "sol": 0.01, "xrp": 0.0001}
# Defaults under the bot's own settings: the exchange minimum, 5 shares at the limit (a probe measures, rule 8.6).
# The stake is a USD amount (5 x limit) and the live FAK spends that amount: a match under the limit buys more than
# 5 shares (at most 5 x limit / match price), the USD exposure stays at most 5 x limit. The paper walk is the same.
ENDGAME_DEFAULTS: Dict[str, float] = {"sizing": 1, "shares": 5}
BINANCE_AGGTRADES_URL = "https://api.binance.com/api/v3/aggTrades"
PARAMS_KEY = "margin_cents"   # the bot's own limit, in its updown_parameters: fair - margin_cents / 100
# Buys per side and window (one fill per row: the bot gets one row per buy), and the seconds from a buy's decision
# to the next decision on that side, so each buy comes from a new Binance move. 1 for bots made before the setting.
BUYS_KEY = "buys"
BUY_GAP_KEY = "buy_gap_s"
BUY_GAP_S = 60.0
MIN_GAP_KEY = "min_gap_cents"    # buy only when the best ask is at least this far under the fair value; 0 = off
# The gap as a share of the ask, (fair - ask) / ask in %, the return per $ before the fee: a 7c gap on a 10c ask
# is 70%. With both set, a gap passes when it meets either one: the gap must be min(min_gap_cents, pct x ask).
MIN_GAP_PCT_KEY = "min_gap_pct"
ALTERNATE_KEY = "alternate"      # 1: the sides take turns (after an Up buy only Down, then Up), no buy_gap_s
# Two filters from the 24 h live run and the 6-day replay (Oct 25): the fills that paid hit asks that had rested in
# the book; and a quiet book in the half second before the post goes with a long exchange hold (median 704 ms in
# the quietest quarter of the market's level changes, 234 ms in the busiest; docs/live_trading.md section 4).
MIN_ASK_AGE_KEY = "min_ask_age_s"      # buy only when the best ask level has rested at least this long (s); 0 = off
VOL_SCALE_KEY = "vol_scale"            # the fair value's volatility times this (1 = as measured; the Oct 18-21 fit: 1.4)
MIN_BOOK_EVENTS_KEY = "min_book_events"  # no order when the market's book had fewer level changes than this in the
BOOK_EVENTS_WINDOW_S = 0.5             # ... last BOOK_EVENTS_WINDOW_S before the decision; 0 = off
BOOK_MAX_AGE_S = 5.0                   # no decision when the market's last book message is older than this (s), or the
                                       # market stream is down: the book may be behind the exchange (10-28, 14 s frozen).
                                       # 5 s, not 1 s: quiet books of 1 to 2 s made +$10.70 on Oct 27-30 (owner, 10-30)
# 1: when the first order of a decision buys nothing (live: the FAK is killed; paper: no ask at the limit after the
# hold), send one more order at once, capped at the decision's fair value (margin 0). The retry has no gap, ask-age
# or quiet-book filter: it is sent when the best ask is at or under the fair value. 0 = one shot (bots before Oct 29).
RETRY_AT_FAIR_KEY = "retry_at_fair"
# An event from the feed's own price move instead of the fair value (strategy-lab/mechanism_staleask_oldquote.md):
# the feed's price moves this many bp or more within EVENT_LOOKBACK_S; 0 = the 5c fair-value event.
EVENT_MOVE_BP_KEY = "event_move_bp"
# The alt own-move taker altz (strategy-lab/mechanism_altz_staleask.md, frozen 2026-11-22): an event when the
# feed's price moves event_move_z or more times the coin's own 1 s volatility (signals.sigma_bp, last 300 s) within
# EVENT_LOOKBACK_S. The order is capped at the side's best ask + ask_plus_cents (no fair-value limit), only while
# that ask is in [Z_ASK_LOW, Z_ASK_HIGH] and the time is in [start + Z_BEGIN_S, end - Z_STOP_BEFORE_END_S].
EVENT_MOVE_Z_KEY = "event_move_z"
ASK_PLUS_KEY = "ask_plus_cents"
Z_ASK_LOW, Z_ASK_HIGH = 0.05, 0.95
Z_BEGIN_S, Z_STOP_BEFORE_END_S = 10.0, 30.0
# The highest price the bot pays, in cents, on top of fair - margin (strategy-lab/mechanism_staleask_oldquote.md
# section 7: the cheap side, ask under 0.70, is max_ask_cents 69); 0 or missing = no cap.
MAX_ASK_KEY = "max_ask_cents"

# The stake of one buy (the bot's `sizing` setting, an index into SIZING): the budget (order_size_usdc), a share
# count at the limit, or Kelly on the bot's fair value p: f = (p - c)/(1 - c), c = ask + fee,
# stake = KELLY_FRACTION x f x budget, at most the budget. A stake under MIN_STAKE_USDC, or under MIN_SHARES at
# the limit (the venue's order minimum: the FAK amount is sized at its cap), is not sent.
SIZING_KEY = "sizing"
SIZING = ("usd", "shares", "kelly", "half_kelly")
KELLY_FRACTION = {"kelly": 1.0, "half_kelly": 0.5}
MIN_STAKE_USDC = 1.0
MIN_SHARES = 5.0
MAX_STAKE_USDC = 1000.0       # the highest budget setting: a share count never stakes more

ORDER_LEG_S = 0.012           # half the warm CLOB round trip from the Lightsail box (real_delay.md)
EXCHANGE_DELAY_S = 0.15       # Polymarket taker delay since Sep 4 (the published hold; the shadow book uses it)
# The hold the exchange really put on the live bot's FAK orders, in ms: the post-to-answer time of each live taker
# order (order_events ack post_ms) less the 24 ms network round trip, fills and kills, all live taker orders to
# 2026-10-29 05:16 UTC (618 orders of BTC 5m, from 2026-10-24 23:25; median 297, p90 1220, max 5069). Paper draws
# one of these per decision: the hold varies from order to order and is often far above the published 150 ms, and
# during a long hold the sellers cancel the asks that would lose (the misses were the paper winners).
HOLD_SAMPLES_MS: Tuple[int, ...] = (
    173, 176, 176, 176, 176, 177, 177, 177, 177, 177, 177, 177, 177, 178, 178, 178,
    178, 178, 179, 179, 179, 179, 179, 179, 180, 180, 180, 180, 180, 180, 180, 181,
    181, 181, 181, 181, 181, 181, 181, 181, 181, 181, 181, 181, 182, 182, 182, 182,
    182, 182, 182, 182, 182, 182, 183, 183, 183, 183, 183, 183, 183, 184, 184, 184,
    184, 184, 184, 184, 184, 184, 185, 185, 185, 185, 185, 185, 186, 186, 186, 186,
    186, 186, 186, 187, 187, 187, 187, 187, 187, 187, 187, 187, 187, 187, 187, 188,
    188, 188, 188, 188, 188, 188, 188, 188, 189, 189, 189, 189, 189, 189, 189, 189,
    189, 189, 189, 189, 190, 190, 190, 190, 190, 190, 190, 190, 190, 190, 190, 190,
    190, 190, 191, 191, 191, 191, 191, 192, 192, 192, 192, 192, 193, 193, 193, 194,
    194, 194, 194, 194, 194, 194, 194, 195, 195, 195, 195, 196, 196, 196, 197, 197,
    198, 198, 198, 199, 199, 200, 201, 203, 203, 205, 205, 205, 206, 207, 208, 209,
    210, 211, 211, 211, 212, 212, 212, 213, 213, 214, 215, 215, 215, 215, 216, 216,
    216, 217, 217, 217, 218, 219, 219, 220, 220, 221, 221, 222, 224, 224, 224, 224,
    226, 226, 226, 227, 227, 228, 228, 229, 231, 231, 231, 231, 231, 234, 234, 234,
    235, 235, 235, 235, 236, 238, 239, 240, 240, 240, 241, 241, 241, 242, 243, 244,
    244, 245, 246, 247, 247, 247, 248, 248, 248, 249, 249, 251, 252, 252, 253, 254,
    254, 254, 254, 255, 256, 256, 256, 257, 257, 259, 260, 260, 261, 263, 264, 266,
    267, 267, 268, 268, 269, 269, 270, 271, 272, 272, 273, 277, 277, 278, 281, 281,
    282, 283, 283, 283, 283, 284, 284, 285, 285, 285, 286, 287, 287, 291, 292, 292,
    293, 294, 295, 296, 296, 297, 299, 300, 300, 300, 301, 301, 304, 309, 310, 312,
    313, 313, 315, 316, 316, 321, 322, 322, 324, 327, 329, 330, 331, 332, 332, 333,
    336, 337, 338, 339, 339, 343, 344, 345, 346, 346, 349, 351, 353, 354, 355, 356,
    357, 364, 365, 366, 367, 368, 369, 372, 374, 376, 377, 382, 383, 384, 385, 385,
    385, 386, 387, 390, 390, 393, 394, 394, 395, 400, 402, 404, 406, 408, 411, 416,
    418, 428, 436, 437, 438, 440, 441, 443, 448, 453, 455, 455, 456, 458, 465, 466,
    467, 470, 473, 476, 481, 481, 486, 486, 491, 495, 497, 501, 502, 506, 507, 507,
    507, 508, 509, 509, 515, 515, 519, 522, 525, 529, 531, 533, 533, 534, 537, 540,
    544, 553, 554, 557, 560, 562, 564, 567, 572, 575, 577, 585, 589, 593, 595, 598,
    605, 608, 609, 612, 614, 615, 620, 622, 625, 625, 628, 629, 636, 640, 648, 650,
    653, 655, 665, 666, 669, 669, 670, 673, 678, 686, 694, 698, 698, 701, 706, 708,
    716, 716, 719, 719, 727, 727, 727, 737, 746, 752, 761, 764, 767, 769, 773, 776,
    778, 783, 795, 818, 827, 828, 834, 840, 846, 852, 858, 860, 870, 882, 885, 892,
    893, 899, 906, 907, 918, 918, 938, 939, 957, 968, 969, 970, 973, 976, 980, 990,
    994, 1006, 1010, 1011, 1014, 1015, 1023, 1025, 1033, 1040, 1044, 1045, 1083, 1084, 1097, 1098,
    1109, 1114, 1114, 1116, 1125, 1130, 1132, 1144, 1168, 1183, 1209, 1212, 1220, 1223, 1224, 1232,
    1235, 1252, 1262, 1318, 1365, 1367, 1396, 1397, 1409, 1423, 1444, 1481, 1494, 1495, 1499, 1509,
    1512, 1530, 1548, 1563, 1590, 1627, 1633, 1646, 1654, 1664, 1668, 1693, 1719, 1726, 1781, 1846,
    1858, 1887, 1901, 1919, 1922, 1951, 2070, 2095, 2120, 2132, 2191, 2205, 2259, 2338, 2548, 2550,
    2624, 2632, 2765, 3128, 3309, 3341, 3522, 3860, 4714, 5069,
)
# The hold by the activity of the market's book before the post (docs/live_trading.md section 4): HOLD_BUCKET_EDGES
# splits the level changes the bot applied to the market's book in the BOOK_EVENTS_WINDOW_S before the decision
# into quarters (bisect_right: a count equal to an edge goes up), and HOLD_BUCKETS_MS holds the live holds (ms,
# sorted) seen in each quarter. Paper draws the hold of a decision from its quarter; empty tables draw from
# HOLD_SAMPLES_MS whatever the count. Source: 444 live orders of 2026-10-24 23:25 to 10-25 23:15 UTC with a count
# from the box recorder (price_change frames of the market in the 500 ms before the post; PMData's rows give the
# same count within 5%, correlation 0.94), and 153 live orders of 2026-10-27 21:41 to 10-29 05:16 UTC with the
# bot's own book_events count (its quartiles 138 / 256 / 432 match the edges). A quiet book goes with a long hold:
# medians 708 / 330 / 241 / 226 ms, p90 1,928 / 1,403 / 661 / 529 (150 / 147 / 145 / 155 orders).
HOLD_BUCKET_EDGES: Tuple[int, ...] = (145, 253, 410)
HOLD_BUCKETS_MS: Tuple[Tuple[int, ...], ...] = (
    (
        180, 181, 182, 182, 185, 185, 185, 185, 188, 191, 191, 192, 195, 197, 198, 199,
        200, 228, 232, 235, 241, 246, 261, 274, 287, 292, 298, 302, 303, 327, 329, 346,
        354, 356, 369, 390, 391, 391, 394, 402, 449, 462, 466, 481, 495, 495, 514, 516,
        525, 532, 535, 538, 540, 546, 557, 564, 569, 579, 597, 598, 609, 619, 620, 621,
        625, 659, 666, 673, 678, 682, 699, 701, 704, 706, 707, 708, 716, 723, 737, 754,
        773, 825, 827, 855, 898, 912, 922, 928, 944, 975, 979, 981, 986, 997, 1006, 1015,
        1019, 1022, 1040, 1089, 1114, 1116, 1118, 1130, 1132, 1144, 1174, 1224, 1229, 1239, 1241, 1259,
        1318, 1367, 1370, 1407, 1431, 1449, 1500, 1518, 1530, 1554, 1563, 1597, 1631, 1640, 1652, 1664,
        1677, 1702, 1726, 1733, 1781, 1853, 1891, 1928, 1929, 2095, 2120, 2138, 2195, 2196, 2205, 2346,
        2555, 2639, 3348, 3530, 4714, 5069,
    ),
    (
        181, 181, 181, 182, 183, 183, 184, 186, 186, 187, 187, 188, 188, 188, 188, 189,
        189, 189, 189, 190, 191, 191, 192, 193, 193, 194, 194, 196, 196, 197, 197, 198,
        199, 202, 204, 205, 206, 221, 224, 224, 229, 231, 236, 239, 240, 240, 249, 255,
        256, 261, 263, 263, 265, 270, 271, 273, 279, 280, 282, 282, 285, 287, 290, 290,
        293, 293, 294, 300, 300, 308, 316, 329, 329, 330, 336, 337, 352, 364, 370, 372,
        382, 382, 383, 393, 393, 420, 437, 448, 453, 453, 455, 463, 487, 488, 500, 506,
        511, 513, 515, 515, 544, 577, 602, 606, 625, 636, 641, 675, 676, 694, 719, 731,
        761, 769, 785, 792, 858, 860, 870, 888, 893, 899, 944, 975, 990, 1015, 1031, 1049,
        1089, 1097, 1129, 1212, 1403, 1409, 1486, 1504, 1516, 1654, 1862, 1909, 1960, 2269, 2558, 2630,
        3128, 3314, 3860,
    ),
    (
        178, 179, 179, 180, 181, 181, 182, 182, 182, 183, 183, 183, 184, 185, 185, 186,
        186, 187, 187, 187, 188, 189, 189, 189, 189, 189, 190, 190, 190, 190, 191, 191,
        191, 191, 192, 192, 192, 193, 193, 193, 194, 194, 194, 195, 195, 196, 197, 198,
        199, 200, 200, 201, 203, 204, 206, 211, 212, 216, 216, 222, 224, 225, 225, 225,
        226, 231, 231, 234, 235, 236, 240, 240, 241, 243, 243, 245, 251, 252, 253, 255,
        256, 261, 268, 268, 272, 272, 278, 283, 287, 289, 299, 300, 301, 305, 312, 316,
        321, 328, 331, 345, 345, 359, 361, 372, 373, 374, 382, 385, 401, 413, 423, 437,
        447, 455, 471, 471, 493, 502, 509, 513, 516, 519, 568, 568, 611, 615, 616, 628,
        630, 655, 661, 721, 752, 767, 795, 854, 871, 885, 977, 1047, 1121, 1227, 1276, 1500,
        2776,
    ),
    (
        179, 182, 182, 182, 182, 183, 183, 184, 184, 185, 185, 185, 186, 186, 186, 187,
        187, 187, 188, 188, 189, 189, 189, 189, 189, 190, 190, 190, 190, 190, 191, 191,
        191, 191, 191, 191, 192, 192, 193, 194, 194, 194, 195, 195, 196, 196, 196, 196,
        198, 199, 199, 201, 202, 202, 203, 203, 206, 208, 210, 210, 211, 211, 212, 212,
        212, 213, 215, 215, 218, 220, 220, 220, 221, 221, 222, 222, 223, 226, 227, 229,
        234, 234, 239, 239, 241, 241, 244, 245, 247, 247, 249, 252, 252, 254, 256, 256,
        257, 260, 262, 262, 263, 263, 265, 266, 275, 277, 283, 286, 288, 288, 292, 298,
        299, 300, 307, 312, 315, 317, 322, 327, 338, 338, 339, 343, 351, 377, 382, 389,
        394, 401, 409, 413, 414, 415, 445, 470, 474, 484, 492, 529, 531, 537, 545, 571,
        585, 647, 665, 727, 777, 841, 915, 1030, 1098, 1214, 2075,
    ),
)
# Paper draws only from the slowest (1 - HOLD_FLOOR_QUANTILE) share of the list in use: 0.5 keeps the holds at or
# above the median (owner's choice, 2026-10-29), a cautious bound, because an independent draw fills too often on
# the fast moves where the real hold is long (docs/live_trading.md section 4). Same rule as the engine's slow_holds.
HOLD_FLOOR_QUANTILE = 0.5
# Up/down markets with no taker delay: the exchange's market flag `itode` is off on the 4h markets of BTC, ETH,
# SOL and XRP (on for 5m, 15m and 1h; GET clob.polymarket.com/clob-markets/<condition_id>, Oct 25). Paper fills
# there ORDER_LEG_S after the decision.
NO_HOLD_SLUG_PARTS: Tuple[str, ...] = ("-updown-4h-",)
FEE_RATE = 0.07
BOOK_LEVELS_LOGGED = 10
HISTORY_KEEP_S = 5.0

LOG_PATH_ENV = "STALE_ASK_LOG_PATH"
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
DEFAULT_LOG_PATH = os.path.join(_REPO_ROOT, "stale_ask_fills.jsonl")

Levels = Sequence[Tuple[float, float]]


def fee_per_share(price: float, rate: float = FEE_RATE) -> float:
    return rate * price * (1 - price)


def limit_price(fair: float, margin: float = MARGIN) -> float:
    """The highest price the bot pays: fair - margin, rounded down to the 1c tick, at most 99c."""
    return min(0.99, round(math.floor((fair - margin) * 100 + 1e-9) / 100, 2))


def max_ask_for(params: Optional[Dict]) -> Optional[float]:
    """The bot's price cap (a price, 0.01 to 0.99), or None when the bot has no cap."""
    cents = _number((params or {}).get(MAX_ASK_KEY))
    return round(min(cents, 99.0) / 100.0, 2) if cents is not None and cents >= 1 else None


def capped_limit(limit: float, params: Optional[Dict]) -> float:
    """The limit under the bot's price cap: no level above the cap is bought, and an ask above it gets no order."""
    cap = max_ask_for(params)
    return limit if cap is None else min(limit, cap)


def margin_for(rule: str, params: Optional[Dict]) -> float:
    """The bot's margin: margin_cents from its saved parameters, else the margin of its rule name (bots made
    before the margin was a parameter)."""
    cents = (params or {}).get(PARAMS_KEY)
    if isinstance(cents, (int, float)) and not isinstance(cents, bool) and math.isfinite(cents):
        return round(cents / 100.0, 4)
    return MARGINS.get(rule, MARGIN)


def _number(value) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def buys_for(params: Optional[Dict]) -> int:
    count = _number((params or {}).get(BUYS_KEY))
    return int(count) if count is not None and count == int(count) and count >= 1 else 1


def buy_gap_for(params: Optional[Dict]) -> float:
    gap = _number((params or {}).get(BUY_GAP_KEY))
    return gap if gap is not None and gap >= 0 else BUY_GAP_S


def min_gap_for(params: Optional[Dict]) -> float:
    """The smallest fair − ask gap (in price) that gets an order; 0 when the bot has no such setting."""
    cents = _number((params or {}).get(MIN_GAP_KEY))
    return cents / 100.0 if cents is not None and cents > 0 else 0.0


def min_gap_pct_for(params: Optional[Dict]) -> float:
    """The smallest (fair − ask) / ask that gets an order, as a fraction; 0 when the bot has no such setting."""
    pct = _number((params or {}).get(MIN_GAP_PCT_KEY))
    return pct / 100.0 if pct is not None and pct > 0 else 0.0


def gap_too_small(fair: float, ask: float, min_gap: float, min_gap_pct: float) -> bool:
    """True when the fair − ask gap meets neither the bot's gap in price nor its gap as a share of the ask."""
    if not min_gap and not min_gap_pct:
        return False
    gap = fair - ask
    if min_gap and gap >= min_gap - 1e-9:
        return False
    if min_gap_pct and ask > 0 and gap >= min_gap_pct * ask - 1e-9:
        return False
    return True


def alternates(params: Optional[Dict]) -> bool:
    return _number((params or {}).get(ALTERNATE_KEY)) == 1


def min_ask_age_for(params: Optional[Dict]) -> float:
    """The shortest rest (s) of the best ask level that gets an order; 0 when the bot has no such setting."""
    seconds = _number((params or {}).get(MIN_ASK_AGE_KEY))
    return seconds if seconds is not None and seconds > 0 else 0.0


def vol_scale_for(params: Optional[Dict]) -> float:
    """The factor on the fair value's volatility; 1 when the bot has no such setting."""
    scale = _number((params or {}).get(VOL_SCALE_KEY))
    return scale if scale is not None and scale > 0 else 1.0


def spot_feed_for(params: Optional[Dict]) -> str:
    """The spot feed whose moves the detector reads (setting feed: 0 Binance, 1 Coinbase, 2 Binance perp)."""
    index = _number((params or {}).get("feed"))
    return FEEDS[int(index)] if index is not None and 0 <= int(index) < len(FEEDS) else FEEDS[0]


def min_book_events_for(params: Optional[Dict]) -> int:
    """The fewest level changes in the last BOOK_EVENTS_WINDOW_S that get an order; 0 = off."""
    count = _number((params or {}).get(MIN_BOOK_EVENTS_KEY))
    return int(count) if count is not None and count > 0 else 0


def event_move_bp_for(params: Optional[Dict]) -> float:
    """The feed move (bp within EVENT_LOOKBACK_S) that makes an event; 0 = the fair-value event."""
    bp = _number((params or {}).get(EVENT_MOVE_BP_KEY))
    return bp if bp is not None and bp > 0 else 0.0


def event_move_z_for(params: Optional[Dict]) -> float:
    """The feed move in units of the coin's own 1 s volatility that makes an event (altz); 0 = off."""
    z = _number((params or {}).get(EVENT_MOVE_Z_KEY))
    return z if z is not None and z > 0 else 0.0


def z_limit(ask: Optional[float], params: Optional[Dict]) -> Optional[float]:
    """The altz cap: the side's best ask + ask_plus_cents (default 0), at most Z_ASK_HIGH; None when the ask is
    missing or outside [Z_ASK_LOW, Z_ASK_HIGH]."""
    if ask is None or not (Z_ASK_LOW - 1e-9 <= ask <= Z_ASK_HIGH + 1e-9):
        return None
    plus = _number((params or {}).get(ASK_PLUS_KEY)) or 0.0
    return round(min(Z_ASK_HIGH, ask + max(plus, 0.0) / 100.0), 2)


def retries_at_fair(params: Optional[Dict]) -> bool:
    return _number((params or {}).get(RETRY_AT_FAIR_KEY)) == 1


def sizing_for(params: Optional[Dict]) -> str:
    """The bot's sizing rule; "usd" (the budget per buy) for bots made before the setting."""
    index = _number((params or {}).get(SIZING_KEY))
    return SIZING[int(index)] if index is not None and index == int(index) and 0 <= index < len(SIZING) else "usd"


def below_minimum(stake: float, limit: float) -> bool:
    return stake < MIN_STAKE_USDC or stake < MIN_SHARES * limit - 1e-9


def kelly_fraction(p: float, ask: float, fee_rate: float = FEE_RATE) -> float:
    """Kelly f = (p·b - (1 - p))/b for a $1 share that costs c = ask + fee: b = (1 - c)/c, so f = (p - c)/(1 - c)."""
    cost = ask + fee_per_share(ask, fee_rate)
    return (p - cost) / (1 - cost) if cost < 1 else -math.inf


def stake_for(sizing: str, budget: float, params: Optional[Dict], fair: float, ask: Optional[float],
              limit: float) -> Tuple[float, Optional[float]]:
    """(stake in USDC, Kelly f or None) of one buy at this decision. Without an ask: the budget."""
    if ask is None or ask <= 0:
        return budget, None
    if sizing == "shares":
        shares = _number((params or {}).get("shares"))
        return (round(min(MAX_STAKE_USDC, shares * limit), 4) if shares is not None and shares > 0 else budget), None
    if sizing in KELLY_FRACTION:
        f = kelly_fraction(fair, ask)
        stake = min(budget, max(0.0, KELLY_FRACTION[sizing] * f * budget))
        return round(stake, 4), (round(f, 4) if math.isfinite(f) else None)
    return budget, None


def endgame_fair_up(open_px: float, spot: float, sigma: float, tau_s: float, tick: float) -> float:
    """P(Up) of a window that settles on the Binance candle (close >= open), `sigma` per sqrt(s)."""
    sig = max(sigma, ENDGAME_SIGMA_FLOOR)
    x = (math.log(spot / open_px) + 0.5 * tick / open_px) / (sig * math.sqrt(max(tau_s, 0.05)))
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def binance_first_trade(coin: str, start_s: int, wait_ms: float = ENDGAME_OPEN_WAIT_MS,
                        timeout: float = 5.0) -> Optional[Tuple[float, int]]:
    """(price, trade ms) of the first Binance spot aggTrade in [start, start + wait_ms), or None when there is none
    yet. The candle open of the hourly markets (the 1h kline open is this trade). Raises on a network error."""
    import requests

    lo = int(start_s) * 1000
    response = requests.get(BINANCE_AGGTRADES_URL, params={
        "symbol": f"{coin.upper()}USDT", "startTime": lo, "endTime": lo + int(wait_ms) - 1, "limit": 1},
        timeout=timeout)
    response.raise_for_status()
    rows = response.json()
    if not rows:
        return None
    return float(rows[0]["p"]), int(rows[0]["T"])


def endgame_pick(fair_up: float, ask_up: Optional[float], ask_down: Optional[float],
                 margin: float) -> Optional[Tuple[str, float, float]]:
    """(side, ask, edge) of the side with the larger edge F - a - fee(a) >= margin, ask in the band; else None."""
    best = None
    for tok, fair, ask in (("U", fair_up, ask_up), ("D", 1.0 - fair_up, ask_down)):
        if ask is None or not (ENDGAME_ASK_LOW - 1e-9 <= ask <= ENDGAME_ASK_HIGH + 1e-9):
            continue
        edge = fair - ask - fee_per_share(ask)
        if edge >= margin - 1e-12 and (best is None or edge > best[2]):
            best = (tok, float(ask), edge)
    return best


class FairMoveDetector:
    """Fair-value moves of EVENT_MOVE or more within EVENT_LOOKBACK_S, with a dead time per side.

    `update(t, fair_up)` returns "U" when the Up fair value rose by EVENT_MOVE or more since the latest value
    at or before t - EVENT_LOOKBACK_S, "D" when it fell that much, else None."""

    def __init__(self) -> None:
        self._history: Deque[Tuple[float, float]] = deque()
        self._last_event: Dict[str, float] = {"U": -math.inf, "D": -math.inf}
        self.base: Optional[float] = None       # the Up fair value the latest update was compared with

    def update(self, t: float, fair_up: float) -> Optional[str]:
        base = None
        for when, value in self._history:
            if when > t - EVENT_LOOKBACK_S:
                break
            base = value
        self.base = base
        self._history.append((t, fair_up))
        while len(self._history) > 1 and self._history[1][0] <= t - HISTORY_KEEP_S:
            self._history.popleft()
        if base is None:
            return None
        change = fair_up - base
        side = "U" if change >= EVENT_MOVE - 1e-12 else ("D" if change <= -EVENT_MOVE + 1e-12 else None)
        if side is None or t - self._last_event[side] < DEAD_TIME_S:
            return None
        self._last_event[side] = t
        return side


class PriceMoveDetector:
    """Feed price moves of `move_bp` or more within EVENT_LOOKBACK_S, with the dead time per side of
    FairMoveDetector. `update(t, move)` takes the move in bp over EVENT_LOOKBACK_S up to t and returns "U" for a
    rise, "D" for a fall, else None."""

    def __init__(self, move_bp: float) -> None:
        self.move_bp = move_bp
        self._last_event: Dict[str, float] = {"U": -math.inf, "D": -math.inf}

    def update(self, t: float, move: Optional[float]) -> Optional[str]:
        if move is None or not math.isfinite(move):
            return None
        side = "U" if move >= self.move_bp - 1e-9 else ("D" if move <= -self.move_bp + 1e-9 else None)
        if side is None or t - self._last_event[side] < DEAD_TIME_S:
            return None
        self._last_event[side] = t
        return side


@dataclass
class StaleFill:
    shares: float = 0.0
    spent: float = 0.0
    fee: float = 0.0
    levels: List[Tuple[float, float]] = field(default_factory=list)    # (price, shares taken)

    @property
    def avg_price(self) -> Optional[float]:
        return self.spent / self.shares if self.shares > 0 else None


def has_taker_delay(market_slug: str) -> bool:
    return not any(part in market_slug for part in NO_HOLD_SLUG_PARTS)


def hold_bucket(book_events: Optional[int]) -> Optional[int]:
    """The HOLD_BUCKETS_MS index of a decision with this many level changes before it; None with no count or no
    calibrated table."""
    if book_events is None or not HOLD_BUCKET_EDGES or len(HOLD_BUCKETS_MS) != len(HOLD_BUCKET_EDGES) + 1:
        return None
    return bisect.bisect_right(HOLD_BUCKET_EDGES, book_events)


def hold_ms(market_slug: str, side: str, decision_ms: float, book_events: Optional[int] = None) -> int:
    """The exchange hold paper gives this decision, fixed by the decision (reruns agree): one of the live holds of
    its activity bucket (`hold_bucket`), else one of HOLD_SAMPLES_MS, from the slowest (1 - HOLD_FLOOR_QUANTILE)
    share of that list; 0 on a market with no taker delay."""
    if not has_taker_delay(market_slug):
        return 0
    bucket = hold_bucket(book_events)
    samples = HOLD_SAMPLES_MS if bucket is None else HOLD_BUCKETS_MS[bucket]
    samples = samples[int(len(samples) * HOLD_FLOOR_QUANTILE):]
    digest = hashlib.sha1(f"{market_slug}|{side}|{int(decision_ms)}".encode()).digest()
    return samples[int.from_bytes(digest[:4], "big") % len(samples)]


def walk_levels(levels: Optional[Levels], limit: float, clip_usdc: float, fee_rate: float = FEE_RATE) -> StaleFill:
    """Take ask levels (best first) priced at `limit` or lower until `clip_usdc` is spent."""
    fill = StaleFill()
    remaining = clip_usdc
    for price, size in levels or ():
        if price > limit + 1e-9 or remaining <= 1e-9:
            break
        take = min(size, remaining / price)
        if take <= 0:
            continue
        fill.shares += take
        fill.spent += take * price
        fill.fee += take * fee_per_share(price, fee_rate)
        fill.levels.append((price, take))
        remaining -= take * price
    return fill


def feed_of(update: Dict) -> str:
    """'direct' for Binance's own trade stream (PR #6, BINANCE_DIRECT_FEED=1), 'relay' for the RTDS relay,
    'coinbase' for Coinbase's trade stream (setting feed 1), 'perp' for the Binance perp trades (setting feed 2)."""
    if update.get("stream") == "coinbase_spot":
        return "coinbase"
    if update.get("stream") == "perp_spot":
        return "perp"
    raw = update.get("raw")
    return "direct" if isinstance(raw, dict) and "T" in raw and "topic" not in raw else "relay"


@dataclass
class DelayRecord:
    """One stale-ask decision. Times are unix ms; `l_ms` is the reaction delay (Binance trade to order send)."""

    market_slug: str
    side: str
    row_id: str
    feed: str
    binance_event_ms: Optional[float]
    receive_ms: Optional[float]
    decision_ms: float
    send_ms: float
    planned_fill_ms: float
    fair: float
    fair_before: Optional[float]
    limit: float
    ask_at_decision: Optional[float]
    book_at_decision: List[Tuple[float, float]]
    seconds_left: float
    status: str = "decided"            # decided -> sent / stale_book / no_stale_ask / small_gap / fresh_ask / quiet_book / small_stake / not_started / expired
    fill_ms: Optional[float] = None
    book_at_fill: List[Tuple[float, float]] = field(default_factory=list)
    sim_shares: float = 0.0
    sim_avg_price: Optional[float] = None
    sim_fee: float = 0.0
    feed_age_ms: Optional[float] = None        # receive - Binance trade time
    l_ms: Optional[float] = None               # send - Binance trade time
    mode: str = "paper"                        # paper: sim fill at send + 12 ms + hold_ms; live: real FAK at send
    strat_id: Optional[str] = None
    margin: float = MARGIN                     # limit = fair - margin
    min_gap: float = 0.0                       # the bot's min_gap_cents as a price; 0 = no gap filter
    min_gap_pct: float = 0.0                   # the bot's min_gap_pct as a fraction of the ask; 0 = no such filter
    min_ask_age: float = 0.0                   # the bot's min_ask_age_s; 0 = no age filter
    vol_scale: float = 1.0                     # the bot's vol_scale: the fair value's volatility times this
    min_book_events: int = 0                   # the bot's min_book_events; 0 = no quiet-book filter
    ask_age_ms: Optional[float] = None         # how long the best ask level had rested at the decision (None: unknown)
    book_age_ms: Optional[float] = None        # age of the market's last book message at the decision (None: no book)
    book_events: Optional[int] = None          # level changes of the market's book in the BOOK_EVENTS_WINDOW_S before
    outcome: Optional[str] = None              # filled / no_match / unresolved / stake_cap / stop_loss / failed / not_sent (no post)
    post_ms: Optional[float] = None            # live: when the order went to the exchange (send_ms is the decision)
    outcome_ms: Optional[float] = None
    fill_shares: Optional[float] = None        # from the execution result (paper engine or exchange)
    fill_spent: Optional[float] = None         # USDC, as stored on the row (live: the exchange's making amount)
    # The book ORDER_LEG_S + EXCHANGE_DELAY_S (162 ms, the published hold) after a decision with no paper walk:
    # one stopped at the decision (ask above the limit) or a live send. Logging only, so a looser limit and the
    # old fixed-delay model can be tested on the real book. A paper send has its fill book in book_at_fill.
    shadow_ms: Optional[float] = None
    book_at_shadow: List[Tuple[float, float]] = field(default_factory=list)
    shadow_sim_shares: Optional[float] = None  # the paper walk of that book up to the limit
    sizing: str = "usd"                        # the bot's sizing rule (SIZING)
    kelly_f: Optional[float] = None            # Kelly f at the ask of the decision (Kelly sizing only)
    stake_usdc: Optional[float] = None         # the stake of this buy (the walk's and the order's USDC)
    hold_ms: Optional[int] = None              # paper: the exchange hold drawn for this decision (HOLD_SAMPLES_MS)
    hold_bucket: Optional[int] = None          # paper: the HOLD_BUCKETS_MS bucket the hold came from (None: all holds)
    attempt: int = 1                           # 2: the retry at the fair value after a first order that bought nothing

    execution: Dict = field(default_factory=dict)  # observed benchmarks; never inputs to trading or sizing

    def record_outcome(self, outcome_ms: float, result: Optional[Dict]) -> None:
        """The execution result of the order sent for this decision (paper engine or exchange)."""
        self.outcome_ms = outcome_ms
        result = result or {}
        if result.get("success"):
            self.outcome = "filled"
            self.fill_shares = result.get("shares")
            self.fill_spent = result.get("spent")
        elif result.get("no_match"):
            self.outcome = "no_match"
        elif result.get("unresolved"):
            self.outcome = "unresolved"            # the exchange took the order; its fill is not known yet
        elif result.get("stake_cap"):
            self.outcome = "stake_cap"
        elif result.get("stop_loss"):
            self.outcome = "stop_loss"             # the bot's total PnL reached its stop loss: bot stopped
        elif result.get("not_sent"):
            self.outcome = "not_sent"              # nothing posted (the row was no longer open, or no order made)
        elif result:
            self.outcome = "failed"
        else:
            self.outcome = "not_sent"

    def __post_init__(self) -> None:
        if self.binance_event_ms is not None:
            self.l_ms = round(self.send_ms - self.binance_event_ms, 1)
            if self.receive_ms is not None:
                self.feed_age_ms = round(self.receive_ms - self.binance_event_ms, 1)

    def record_fill(self, fill_ms: float, book: Optional[Levels], fill: StaleFill) -> None:
        self.fill_ms = fill_ms
        self.book_at_fill = [(float(p), float(s)) for p, s in list(book or [])[:BOOK_LEVELS_LOGGED]]
        self.sim_shares = round(fill.shares, 4)
        self.sim_avg_price = None if fill.avg_price is None else round(fill.avg_price, 4)
        self.sim_fee = round(fill.fee, 6)

    def record_shadow(self, shadow_ms: float, book: Optional[Levels], fill: StaleFill) -> None:
        self.shadow_ms = shadow_ms
        self.book_at_shadow = [(float(p), float(s)) for p, s in list(book or [])[:BOOK_LEVELS_LOGGED]]
        self.shadow_sim_shares = round(fill.shares, 4)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


class StaleAskLog:
    """Append-only JSON-lines log of stale-ask decisions (path: env STALE_ASK_LOG_PATH)."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or os.getenv(LOG_PATH_ENV) or DEFAULT_LOG_PATH
        self._lock = threading.Lock()

    def write(self, record: DelayRecord, *, benchmark: bool = False) -> None:
        if benchmark:
            payload = asdict(record)
            payload["order_status"] = payload["status"]
            payload["status"] = "execution_benchmark"
            line = json.dumps(payload, separators=(",", ":"))
        else:
            line = record.to_json()
        try:
            with self._lock, open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as e:
            logger.warning("Stale-ask log %s not written: %s", self.path, e)
        logger.info("Stale ask %s", line)
