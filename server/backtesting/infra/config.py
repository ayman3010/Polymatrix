import bisect
from dataclasses import dataclass, replace
import hashlib
from decimal import Decimal, ROUND_HALF_UP

from .types import DAY, SECOND, ZERO, dec, utc_us
from _core.trading import fill_model

# Received price history kept for strategy views and reference-file reads.
PRICE_HISTORY_US = 1200 * SECOND
# Polymarket crypto taker fee per share: TAKER_FEE_RATE * p * (1 - p). Every taker fill pays
# at least this; a backtest cannot lower the rate or switch the fee off.
TAKER_FEE_RATE = Decimal("0.07")

# Delays measured on our paper and live bots (Lightsail eu-west-1; docs/live_trading.md section 6):
#   market data: added to the PMData row receive time, so it is our box receive less the PMData receive for the
#     same CLOB book message: p50 4.6 ms, p10 2.8, p90 6.9 (720k messages, 6 BTC 5m markets, Oct 25 2026; box
#     on chrony, PMData clock not known). The message age at our box is p50 10.7 ms; PMData r already has 6.1 ms.
#   decision: about 8 ms server time plus 3 to 4 ms to sign the order
#   order and fill notice legs: half of the 24 ms warm CLOB round trip (Oct 25 live orders)
#   cancel: takes effect 50 ms after it is sent (strategy-lab/mechanism_ten_second_taker_maker_pair.md)
# The venue hold of a taker order comes on top of the order leg (MEASURED_HOLDS_MS below).
# Simulations use each value made LATENCY_SLACK slower, so results lean to the cautious side.
MEASURED_LATENCY_US = {"inbound_us": 4_600, "compute_us": 11_500, "outbound_us": 12_000,
                       "ack_us": 12_000, "cancel_us": 50_000}
LATENCY_SLACK = Decimal("1.2")


def slack(us: int) -> int:
    """A measured delay made LATENCY_SLACK slower, rounded to whole milliseconds."""
    return int((Decimal(us) * LATENCY_SLACK / 1000).to_integral_value(ROUND_HALF_UP)) * 1000


DEFAULT_LATENCY_US = {name: slack(value) for name, value in MEASURED_LATENCY_US.items()}

# Polymarket holds a marketable (taker) order before it matches, on markets with the taker-delay flag (`itode`):
# the up/down markets of 1 h or less (5m, 15m, 1h). The 4h and daily markets have no hold. Resting (post-only)
# orders and cancels are not held. A held order cannot be cancelled. Reference: docs/live_trading.md.
HELD_MAX_DURATION_US = 3600 * SECOND
# The hold on 319 live FAK orders (BTC 5m and 15m, 2026-10-24 23:25 to 10-25 16:21 UTC, AWS eu-west-1): the
# post-to-answer time less the 24 ms network round trip, fills and kills together, sorted (source:
# strategy-lab/holds/live_holds_2026-10-25.csv in the project folder). Median 268, p90 1045, max 3522 ms; a floor
# near 175 ms and a long tail. The hold changes by phase (median 403 ms 00-03 UTC, 240 ms 03-14, 568 ms after 14:00)
# and is longer in the first 60 s of a window. The engine draws at random from all of them: no conditioning on
# hour, window time or market state (owner decision, Oct 25: such a link is not proven).
MEASURED_HOLDS_MS = (
    173, 176, 176, 176, 176, 177, 177, 177, 177, 177, 177, 177, 178, 178, 178, 178,
    178, 179, 179, 180, 180, 180, 180, 180, 181, 181, 181, 181, 181, 181, 181, 181,
    182, 182, 182, 182, 182, 182, 182, 183, 183, 184, 184, 184, 184, 184, 185, 185,
    185, 186, 186, 186, 187, 187, 187, 187, 187, 187, 188, 188, 188, 188, 188, 188,
    188, 188, 188, 189, 189, 189, 189, 189, 190, 190, 190, 190, 191, 191, 191, 191,
    192, 192, 193, 193, 194, 194, 194, 195, 195, 195, 196, 197, 198, 200, 205, 205,
    206, 209, 210, 210, 211, 213, 215, 215, 216, 216, 216, 217, 217, 218, 219, 219,
    221, 221, 222, 224, 224, 224, 226, 226, 227, 227, 228, 231, 231, 231, 231, 231,
    234, 235, 235, 236, 238, 240, 240, 241, 241, 242, 244, 244, 246, 247, 248, 249,
    251, 254, 254, 254, 254, 254, 255, 256, 257, 257, 260, 261, 264, 267, 268, 268,
    269, 269, 270, 271, 272, 272, 277, 277, 278, 281, 282, 283, 283, 284, 284, 285,
    285, 285, 287, 287, 291, 292, 292, 294, 295, 296, 298, 299, 300, 304, 309, 310,
    313, 316, 321, 324, 332, 332, 337, 339, 339, 344, 345, 346, 353, 354, 355, 356,
    356, 364, 365, 366, 367, 368, 374, 384, 385, 386, 386, 394, 395, 404, 408, 411,
    418, 428, 440, 443, 465, 466, 467, 473, 476, 481, 486, 486, 495, 497, 506, 506,
    519, 553, 554, 560, 562, 564, 572, 575, 589, 593, 595, 598, 605, 608, 612, 629,
    648, 653, 655, 669, 670, 686, 698, 719, 727, 727, 773, 776, 784, 818, 828, 834,
    840, 858, 882, 892, 907, 940, 957, 970, 976, 980, 994, 1014, 1023, 1040, 1044, 1045,
    1083, 1084, 1125, 1168, 1183, 1209, 1220, 1235, 1396, 1423, 1481, 1494, 1509, 1512, 1548, 1626,
    1646, 1693, 1726, 1846, 1901, 2070, 2191, 2259, 2548, 2624, 2632, 2765, 3309, 3341, 3522,
)
MEASURED_HOLD = "measured"
# The hold by the activity of the market's book before the order (docs/live_trading.md section 4): on 444 live
# orders of 2026-10-24 23:25 to 10-25 23:15 UTC, the market's level changes in the 500 ms before the post separated
# the holds best. HOLD_ACTIVITY_EDGES are the quartile edges of that count (bisect_right: a count equal to an edge
# goes up; counted on the box recorder's price_change frames, which PMData's rows match within 5%, correlation
# 0.94), and HOLD_SAMPLES_BY_ACTIVITY_MS holds the live holds (ms, sorted; outcome - post - 24 ms) seen in each
# quarter: medians 704 / 293 / 244 / 234 ms, p90 1,853 / 1,129 / 630 / 484. Half of the orders a paper twin filled
# and live lost came from the quiet quarter. `hold_model` ACTIVITY_HOLD draws each hold from the quarter
# of the order's market at its send time (scenario activity_holds); an empty table falls back to MEASURED_HOLDS_MS.
HOLD_ACTIVITY_WINDOW_US = 500_000
HOLD_ACTIVITY_EDGES = (145, 253, 410)
HOLD_SAMPLES_BY_ACTIVITY_MS: tuple[tuple[int, ...], ...] = (
    (
        180, 181, 182, 182, 185, 185, 185, 191, 191, 195, 197, 198, 199, 200, 232, 235,
        246, 261, 274, 287, 292, 298, 302, 303, 329, 354, 356, 391, 391, 394, 449, 462,
        466, 481, 495, 495, 514, 516, 525, 532, 535, 538, 540, 546, 564, 569, 579, 597,
        598, 619, 621, 659, 678, 682, 699, 704, 707, 723, 754, 773, 825, 855, 898, 912,
        922, 928, 944, 975, 979, 981, 986, 997, 1015, 1019, 1022, 1040, 1089, 1116, 1118, 1174,
        1229, 1239, 1241, 1259, 1370, 1407, 1431, 1449, 1500, 1518, 1554, 1597, 1631, 1640, 1652, 1677,
        1702, 1726, 1733, 1853, 1891, 1928, 1929, 2138, 2195, 2196, 2346, 2555, 2639, 3348, 3530,
    ),
    (
        181, 183, 183, 186, 186, 187, 187, 188, 188, 188, 188, 189, 189, 191, 191, 192,
        193, 193, 194, 196, 196, 197, 197, 199, 202, 204, 206, 221, 224, 229, 231, 236,
        239, 240, 240, 249, 255, 256, 261, 263, 263, 265, 270, 271, 273, 279, 280, 282,
        282, 285, 287, 290, 290, 293, 293, 294, 300, 300, 308, 329, 337, 352, 364, 370,
        372, 382, 382, 393, 420, 437, 448, 453, 463, 487, 488, 500, 506, 511, 513, 515,
        602, 606, 636, 641, 675, 676, 694, 731, 769, 785, 792, 858, 888, 944, 975, 1031,
        1049, 1089, 1129, 1403, 1486, 1504, 1516, 1862, 1909, 1960, 2269, 2558, 2630, 3314,
    ),
    (
        178, 180, 181, 182, 182, 182, 183, 184, 185, 186, 186, 187, 187, 188, 189, 189,
        189, 190, 190, 191, 191, 191, 191, 192, 192, 193, 193, 194, 195, 195, 196, 197,
        198, 199, 200, 200, 201, 203, 204, 206, 212, 216, 216, 222, 224, 225, 225, 225,
        226, 231, 231, 234, 236, 240, 241, 243, 245, 251, 252, 253, 255, 256, 261, 268,
        268, 272, 272, 278, 287, 289, 299, 305, 312, 316, 321, 328, 345, 345, 359, 361,
        372, 373, 374, 401, 413, 423, 447, 455, 471, 471, 493, 509, 513, 516, 519, 568,
        568, 611, 616, 630, 655, 661, 721, 854, 871, 977, 1047, 1121, 1227, 1276, 1500, 2776,
    ),
    (
        182, 182, 182, 183, 184, 184, 185, 185, 186, 186, 187, 187, 188, 188, 189, 189,
        189, 189, 190, 190, 191, 191, 191, 191, 191, 192, 193, 194, 194, 194, 195, 195,
        196, 196, 199, 202, 202, 203, 206, 210, 210, 211, 211, 215, 218, 220, 220, 221,
        221, 222, 222, 223, 226, 227, 234, 234, 239, 241, 241, 244, 245, 247, 249, 252,
        254, 256, 257, 262, 262, 263, 263, 265, 266, 275, 277, 286, 288, 288, 292, 298,
        299, 300, 307, 317, 322, 327, 338, 339, 351, 382, 389, 394, 401, 409, 413, 414,
        415, 445, 474, 484, 492, 529, 545, 571, 647, 777, 841, 915, 1030, 1214, 2075,
    ),
)
# hold_model (page setting "Taker hold"): RANDOM_HOLD picks each hold from MEASURED_HOLDS_MS with no link to the market
# (the recipe before Oct 26, scenario independent_holds; it fills too often on fast moves); REGRESSION_HOLD uses the
# regression hold model (infra/hold_model.py) on the market state at send, with the random pick as fallback (the
# default from Oct 26: on the 269 live orders after Oct 25 10:30 UTC it agreed with live on 216.5 orders per draw, the
# activity draw on 211.0 and the random pick on 204.7; all fill about 80% vs 65% live);
# ACTIVITY_HOLD draws from the live holds of the market's book-activity quarter at send.
# MOVE_ACTIVITY_HOLD draws from the live holds of the same Binance move and book activity at send (2D groups below).
# hold_floor_quantile applies to all four: REGRESSION_HOLD keeps only the largest residuals (and floors its fallback).
RANDOM_HOLD, REGRESSION_HOLD, ACTIVITY_HOLD, MOVE_ACTIVITY_HOLD, RUN_HOLD = 0, 1, 2, 3, 4
HOLD_MODELS = (RANDOM_HOLD, REGRESSION_HOLD, ACTIVITY_HOLD, MOVE_ACTIVITY_HOLD, RUN_HOLD)
# The hold by the Binance move and the book activity (research/hold-model/hold_model_eval_2026-10-30.md): live holds
# are long on big moves, when the price runs during the hold, and when the book is quiet. HOLD_MOVE_EDGES_BP split the
# |Binance move| over the 1 s before the send (bp, the price known at send) and HOLD_MOVE_ACTIVITY_EDGES the market's
# level changes in the 500 ms before the send (bisect_right: a value equal to an edge goes up); each cell of
# HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS[move][activity] holds the live holds (ms, sorted) seen there. Built by
# research/hold-model/build_move_activity_tables.py (--move-edges 0.01,1.2 --activity 3); HOLD_MOVE_ACTIVITY_FIT names
# the orders. Fit on the orders before 2026-10-27 21:00 UTC only, so the live bot 84e088d5 after it is out of sample.
HOLD_MOVE_ACTIVITY_FIT: dict = {"orders": 465, "first": "2026-10-24T23:25Z", "last": "2026-10-25T23:09Z"}
HOLD_MOVE_EDGES_BP: tuple[float, ...] = (0.01, 1.2)
HOLD_MOVE_ACTIVITY_EDGES: tuple[int, ...] = (181, 360)
HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS: tuple[tuple[tuple[int, ...], ...], ...] = (
    (
        (  # n 64, median 324
            176, 176, 177, 177, 180, 181, 182, 183, 185, 187, 187, 187, 188, 188, 190, 190, 191, 192, 194, 195, 195,
            218, 226, 235, 241, 255, 277, 281, 282, 293, 296, 297, 324, 332, 339, 349, 351, 385, 386, 387, 395, 491,
            519, 533, 540, 553, 575, 593, 698, 719, 727, 769, 776, 840, 892, 970, 980, 1125, 1183, 1444, 1494, 1548,
            1858, 2191,
        ),
        (  # n 70, median 192
            173, 176, 176, 177, 177, 177, 178, 179, 180, 181, 181, 182, 182, 182, 182, 183, 183, 184, 184, 184, 184,
            185, 186, 187, 187, 187, 188, 188, 188, 189, 189, 190, 190, 190, 191, 192, 194, 194, 194, 195, 198, 199,
            200, 216, 216, 217, 219, 226, 228, 231, 231, 238, 241, 252, 254, 261, 267, 269, 277, 296, 299, 300, 337,
            353, 366, 411, 416, 448, 507, 1045,
        ),
        (  # n 73, median 189
            177, 177, 178, 178, 178, 179, 179, 180, 180, 180, 180, 181, 181, 181, 181, 181, 181, 182, 182, 182, 183,
            184, 184, 184, 184, 185, 186, 186, 186, 186, 186, 187, 187, 187, 188, 188, 189, 189, 189, 189, 190, 190,
            191, 191, 193, 194, 195, 196, 197, 197, 205, 206, 210, 211, 211, 213, 215, 217, 220, 221, 227, 231, 234,
            236, 240, 240, 246, 248, 301, 605, 773, 1209, 2070,
        ),
    ),
    (
        (  # n 69, median 938
            190, 224, 253, 266, 294, 322, 356, 365, 390, 440, 458, 473, 481, 497, 507, 507, 533, 562, 572, 612, 614,
            629, 636, 655, 669, 678, 694, 698, 746, 818, 846, 882, 918, 918, 938, 939, 957, 1010, 1011, 1014, 1033,
            1044, 1084, 1109, 1114, 1168, 1223, 1232, 1252, 1365, 1397, 1423, 1499, 1509, 1512, 1590, 1627, 1633,
            1646, 1668, 1693, 1719, 1846, 1887, 1919, 1951, 2132, 2632, 3341,
        ),
        (  # n 71, median 367
            178, 180, 181, 187, 193, 209, 214, 227, 231, 235, 244, 247, 247, 249, 249, 251, 263, 268, 269, 270, 271,
            278, 284, 285, 286, 287, 287, 300, 304, 309, 322, 344, 354, 357, 364, 367, 368, 376, 394, 406, 418, 428,
            443, 456, 465, 486, 495, 509, 529, 560, 564, 595, 598, 608, 650, 686, 716, 727, 764, 783, 968, 969, 1040,
            1083, 1220, 1262, 1481, 1495, 2550, 2624, 3309,
        ),
        (  # n 69, median 283
            177, 188, 189, 203, 205, 207, 215, 215, 216, 217, 219, 221, 222, 224, 224, 226, 231, 234, 234, 235, 242,
            245, 248, 248, 254, 254, 254, 256, 257, 257, 259, 268, 273, 281, 283, 283, 285, 291, 292, 292, 295, 310,
            313, 313, 316, 321, 332, 339, 346, 374, 384, 385, 394, 400, 436, 438, 441, 467, 476, 486, 506, 509, 522,
            525, 534, 567, 906, 1025, 1116,
        ),
    ),
    (
        (  # n 21, median 976
            345, 372, 455, 508, 554, 589, 653, 670, 907, 973, 976, 994, 1023, 1235, 1396, 1726, 1922, 2259, 2338,
            2548, 3522,
        ),
        (  # n 15, median 622
            256, 260, 272, 285, 466, 481, 501, 622, 648, 669, 778, 828, 852, 858, 1901,
        ),
        (  # n 13, median 355
            244, 264, 267, 272, 284, 333, 355, 404, 408, 515, 640, 834, 2765,
        ),
    ),
)
LONGEST_HOLD_MS = max(max(MEASURED_HOLDS_MS), *(max(samples) for samples in HOLD_SAMPLES_BY_ACTIVITY_MS),
                      *(max(cell) for row in HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS for cell in row if cell))
# Dated venue rule log, UTC; the Sep 4 hour is not known. From Sep 4 (published 150 ms) each order gets one draw from
# MEASURED_HOLDS_MS: the live holds are not a fixed 150 ms, and the long ones lose the fills that a fixed hold keeps.
TAKER_DELAY_RULES = (
    ("2026-08-01T00:00:00Z", 250_000),
    ("2026-08-17T00:00:00Z", 50_000),
    ("2026-09-04T00:00:00Z", MEASURED_HOLD),
)
_TAKER_DELAY_STARTS = tuple((utc_us(begin), value) for begin, value in TAKER_DELAY_RULES)


def is_held(market) -> bool:
    """True when the venue holds taker orders on this market (up/down markets of 1 h or less)."""
    return market is None or market.end_us - market.start_us <= HELD_MAX_DURATION_US


# RUN_HOLD (research/hold-model, rule C): the venue matches a marketable order once the price has made a share f of
# its run in the RUN_HOLD_WINDOW_US (3.5 s) after the arrival. ask(t) = the best ask of the order's outcome at or under
# its limit (limit + 1c with none), run = min(ask(arrival + RUN_HOLD_WINDOW_US), limit + 1c) - ask(arrival). With run > 0 and a drawn f > 0, the match is
# at the first book time where ask(t) >= ask(arrival) + f * run, at least RUN_HOLD_FLOOR_US after the arrival, on the
# book of that time. With no run, or f = 0, the hold is one of RUN_HOLD_NORUN_MS. f and the no-run holds are the live
# FAK buys before 2026-10-27 21:00 UTC (RUN_HOLD_FIT): at the real match, the ask had done f of its 3.5 s run (311
# orders with a run: f = 0 for 22 %, median 1); RUN_HOLD_NORUN_MS are the real holds of the 154 orders with no run.
# Out of sample (2026-10-27 21:00 to 10-30 00:00, 218 paper-twin decisions, $5): +$15 against live +$10 with the 3.5 s
# window (+$26 with 2 s; draws of hold times: +$64 to +$99). The hold reads the venue book up to 2 s after the arrival (the venue, never the bot).
RUN_HOLD_FIT: dict = {"orders": 465, "with_run": 311, "first": "2026-10-24T23:25Z", "last": "2026-10-25T23:09Z"}
RUN_HOLD_WINDOW_US = 3_500_000
RUN_HOLD_PROBE_US = 10_000         # book probes while a run-hold order waits (lazy-book replays)
RUN_HOLD_FLOOR_US = 172_000
RUN_HOLD_SHARES: tuple[float, ...] = (
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.071, 0.091, 0.111, 0.143, 0.2, 0.2, 0.25, 0.25, 0.25, 0.333, 0.333, 0.333, 0.333,
    0.333, 0.333, 0.333, 0.333, 0.4, 0.4, 0.4, 0.429, 0.429, 0.474, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5,
    0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.556, 0.556, 0.571, 0.6, 0.6, 0.667, 0.667, 0.667, 0.667,
    0.667, 0.667, 0.667, 0.667, 0.667, 0.667, 0.667, 0.714, 0.727, 0.727, 0.75, 0.75, 0.75, 0.75, 0.75, 0.75,
    0.75, 0.75, 0.778, 0.778, 0.8, 0.8, 0.833, 0.833, 0.833, 0.857, 0.875, 0.875, 0.889, 0.9, 0.929, 0.98,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
)
RUN_HOLD_NORUN_MS: tuple[int, ...] = (
    176, 176, 176, 176, 177, 177, 177, 177, 177, 178, 179, 179, 180, 180, 180, 181,
    181, 181, 181, 181, 181, 182, 182, 182, 182, 182, 183, 184, 184, 184, 184, 185,
    185, 186, 186, 186, 186, 187, 187, 187, 187, 187, 188, 188, 188, 188, 188, 189,
    189, 189, 190, 190, 190, 190, 190, 191, 192, 193, 194, 194, 195, 196, 197, 197,
    199, 203, 205, 211, 215, 215, 215, 216, 216, 217, 217, 220, 221, 221, 222, 226,
    227, 228, 231, 231, 235, 238, 240, 241, 241, 244, 247, 248, 248, 254, 254, 255,
    256, 257, 257, 259, 263, 266, 269, 277, 277, 281, 282, 285, 292, 293, 295, 296,
    300, 301, 313, 332, 333, 345, 353, 356, 357, 365, 366, 386, 395, 411, 418, 436,
    448, 486, 509, 519, 533, 575, 605, 636, 653, 669, 678, 698, 719, 769, 776, 840,
    846, 892, 980, 1010, 1125, 1183, 1235, 1494, 1548, 1858,
)


def move_activity_samples(move_bp: float, changes: int) -> tuple[int, ...] | None:
    """The live holds of the (move, activity) cell of HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS, or None with no table."""
    if not HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS:
        return None
    cell = HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS[bisect.bisect_right(HOLD_MOVE_EDGES_BP, move_bp)][
        bisect.bisect_right(HOLD_MOVE_ACTIVITY_EDGES, changes)]
    return cell or None


def activity_bucket(changes: int) -> int:
    """The HOLD_SAMPLES_BY_ACTIVITY_MS index for a market with this many level changes before the order."""
    return bisect.bisect_right(HOLD_ACTIVITY_EDGES, changes)


def measured_hold_us(market_slug: str, key: str, now_us: int, floor_quantile: Decimal = ZERO,
                     samples: tuple[int, ...] = MEASURED_HOLDS_MS) -> int:
    """One random hold from `samples` (sorted ms; MEASURED_HOLDS_MS, or the holds of one activity bucket), fixed by
    the order (market, key, time) so reruns and any worker split agree. The draw does not depend on the order or the
    result. floor_quantile > 0 draws only from the slowest holds (a cautious bound)."""
    holds = samples[int(len(samples) * floor_quantile):]
    digest = hashlib.sha1(f"{market_slug}|{key}|{now_us}".encode()).digest()
    return holds[int.from_bytes(digest[:4], "big") % len(holds)] * 1000


@dataclass(frozen=True)
class Config:
    book_policy: str = "book_first"
    initial_cash: Decimal = Decimal("10000")
    inbound_us: int = DEFAULT_LATENCY_US["inbound_us"]
    compute_us: int = DEFAULT_LATENCY_US["compute_us"]
    outbound_us: int = DEFAULT_LATENCY_US["outbound_us"]
    ack_us: int = DEFAULT_LATENCY_US["ack_us"]
    # Time from a cancel leaving the strategy until the venue removes the order.
    cancel_us: int = DEFAULT_LATENCY_US["cancel_us"]
    # Venue taker hold on held markets; None follows TAKER_DELAY_RULES by date (measured draws from Sep 4).
    taker_delay_us: int | None = None
    # 0 draws from all measured holds; 0.5 only from the slower half (cautious bound, scenario slow_holds).
    hold_floor_quantile: Decimal = ZERO
    # One of HOLD_MODELS: RANDOM_HOLD (0), REGRESSION_HOLD (1, the default) or ACTIVITY_HOLD (2); see the comment there.
    hold_model: int = RUN_HOLD           # owner decision 2026-10-30: backtests only; paper and live bots unchanged
    buffer_us: int = 1_000
    underlying_offset_us: int = 0
    book_fresh_us: int = 5 * SECOND
    report_fresh_us: int = 5 * SECOND
    history_us: int = PRICE_HISTORY_US
    decision_interval_us: int = SECOND
    decision_on_clock: bool = True
    decision_on_delivery: bool = False
    decision_on_ack: bool = False
    # A taker order arriving after its latency meets the recorded venue book at
    # that moment, which already reflects everyone else; use all displayed depth.
    depth_fraction: Decimal = Decimal("1")
    participation: Decimal = Decimal("1")
    top_of_book_only: bool = False
    # A resting bid joins behind this share of the shown size at its price: the shared fill model (from 2026-11-15;
    # research/common/fill_model.py, fit on the live lab maker bids). It was 1 (the back of the queue).
    queue_ahead_fraction: Decimal = Decimal(str(fill_model.QUEUE_SHARE["crypto"]))
    # A resting order also moves up when the displayed size ahead of it drops by more than the prints at its price
    # (cancels ahead, pro rata). Off: only prints move it up, which filled paper bids late and too rarely.
    queue_cancels: bool = False
    fee_rate: Decimal = TAKER_FEE_RATE
    fee_multiplier: Decimal = Decimal("1")
    maker_rebate_fraction: Decimal = Decimal("0.20")
    taker_rebate_fraction: Decimal = ZERO
    rebate_minimum: Decimal = Decimal("1")
    redemption_delay_us: int = 300 * SECOND
    market_risk: Decimal = Decimal("0.01")
    asset_risk: Decimal = Decimal("0.10")
    total_risk: Decimal = Decimal("0.20")
    quote_penalty_ticks: int = 0
    size_fraction: Decimal = Decimal("1")
    assumption_note: str = "Fixed research rates, ticks/minimum size and latency; not exact historical account terms."

    def __post_init__(self):
        if self.book_policy not in {"book_first", "strict"}:
            raise ValueError("Unknown book policy")
        for name in ("inbound_us", "compute_us", "outbound_us", "ack_us", "cancel_us", "buffer_us",
                     "redemption_delay_us", "quote_penalty_ticks"):
            if getattr(self, name) < 0:
                raise ValueError(f"Negative {name}")
        if self.taker_delay_us is not None and self.taker_delay_us < 0:
            raise ValueError("Negative taker_delay_us")
        if not ZERO <= self.hold_floor_quantile < 1:
            raise ValueError("Invalid hold_floor_quantile")
        if self.hold_model not in HOLD_MODELS:
            raise ValueError("Invalid hold_model")
        if min(self.book_fresh_us, self.report_fresh_us, self.history_us, self.decision_interval_us) <= 0:
            raise ValueError("Positive intervals required")
        if self.initial_cash <= 0 or self.rebate_minimum < 0:
            raise ValueError("Invalid cash/fee configuration")
        if self.fee_rate < TAKER_FEE_RATE or self.fee_multiplier < 1:
            raise ValueError(f"Taker fees are always on: fee_rate must be at least {TAKER_FEE_RATE} "
                             "and fee_multiplier at least 1")
        for name in ("depth_fraction", "participation", "queue_ahead_fraction", "maker_rebate_fraction",
                     "taker_rebate_fraction", "market_risk", "asset_risk", "total_risk", "size_fraction"):
            if not ZERO <= getattr(self, name) <= 1:
                raise ValueError(f"Invalid fraction {name}")

    def _dated_hold(self, now_us: int):
        rule = 0
        for begin, value in _TAKER_DELAY_STARTS:
            if now_us < begin:
                break
            rule = value
        return rule

    def taker_delay(self, now_us: int, market=None, key: str = "", activity: int | None = None,
                    move_bp: float | None = None) -> int:
        """The hold of a taker order that arrives at now_us. 0 on a market with no hold. With no market (data
        windows), a measured draw gives the longest measured hold, so the window covers every draw. `activity` is
        the market's level changes in the HOLD_ACTIVITY_WINDOW_US before the send time (hold_model ACTIVITY_HOLD and
        MOVE_ACTIVITY_HOLD), `move_bp` the |Binance move| over the 1 s before it (MOVE_ACTIVITY_HOLD; None: no feed,
        the activity draw)."""
        if not is_held(market):
            return 0
        if self.taker_delay_us is not None:
            return self.taker_delay_us
        rule = self._dated_hold(now_us)
        if rule != MEASURED_HOLD:
            return rule
        if market is None:
            return LONGEST_HOLD_MS * 1000
        samples = MEASURED_HOLDS_MS
        cell = (move_activity_samples(move_bp, activity) if self.hold_model == MOVE_ACTIVITY_HOLD
                and activity is not None and move_bp is not None else None)
        if cell is not None:
            samples = cell
        elif (self.hold_model in (ACTIVITY_HOLD, MOVE_ACTIVITY_HOLD) and activity is not None
                and len(HOLD_SAMPLES_BY_ACTIVITY_MS) == len(HOLD_ACTIVITY_EDGES) + 1):
            samples = HOLD_SAMPLES_BY_ACTIVITY_MS[activity_bucket(activity)]
        return measured_hold_us(market.slug, key, now_us, self.hold_floor_quantile, samples)

    def drawn_hold(self, now_us: int, market) -> bool:
        """True when the hold of a taker order arriving at now_us is a per-order draw (random pick or model)."""
        return is_held(market) and self.taker_delay_us is None and self._dated_hold(now_us) == MEASURED_HOLD

    def fixed_taker_delay(self, now_us: int, market) -> int | None:
        """The hold when it is the same for every order at now_us on this market, else None (a measured draw)."""
        if not is_held(market) or self.taker_delay_us is not None or self._dated_hold(now_us) != MEASURED_HOLD:
            return self.taker_delay(now_us, market)
        return None

    def fee(self, size, price, *, maker=False, reference=False):
        if maker:
            return ZERO
        multiplier = 1 if reference else self.fee_multiplier
        return (size * self.fee_rate * price * (1 - price) * multiplier).quantize(
            Decimal("0.00001"), rounding=ROUND_HALF_UP)

    def reserve(self, size, limit):
        # Fees are maximal at .5; a better execution price must not exhaust the reserve.
        p = min(limit, Decimal("0.5"))
        return size * limit + self.fee(size, p) + Decimal("0.00001") * 100

    def buffered(self, receipt_us):
        return receipt_us if not self.buffer_us else (receipt_us // self.buffer_us + 1) * self.buffer_us

    @classmethod
    def from_dict(cls, raw):
        defaults = cls()
        return cls(**{k: dec(v) if isinstance(getattr(defaults, k), Decimal) else v for k, v in raw.items()})


def scenarios(base: Config):
    """Fixed measurement suite; every case starts with a fresh strategy/account."""
    return {
        "baseline": base,
        "slow": replace(base, inbound_us=500_000, compute_us=100_000, outbound_us=500_000, ack_us=500_000),
        "outbound_1s": replace(base, outbound_us=SECOND),
        "clock_minus_100ms": replace(base, underlying_offset_us=-100_000),
        "clock_plus_100ms": replace(base, underlying_offset_us=100_000),
        "freshness_2s": replace(base, book_fresh_us=2 * SECOND, report_fresh_us=2 * SECOND),
        "depth_25pct": replace(base, depth_fraction=Decimal("0.25")),
        "participation_1pct": replace(base, participation=Decimal("0.01")),
        "fees_plus_25pct": replace(base, fee_multiplier=base.fee_multiplier * Decimal("1.25")),
        "zero_rebates": replace(base, maker_rebate_fraction=ZERO, taker_rebate_fraction=ZERO),
        "cash_30min": replace(base, redemption_delay_us=1800 * SECOND),
        "cash_24h": replace(base, redemption_delay_us=DAY),
        "one_tick": replace(base, quote_penalty_ticks=1),
        "half_size": replace(base, size_fraction=Decimal("0.5")),
        "slow_holds": replace(base, hold_floor_quantile=Decimal("0.5")),
        "independent_holds": replace(base, hold_model=RANDOM_HOLD),
        "activity_holds": replace(base, hold_model=ACTIVITY_HOLD),
        "fast_queue_diagnostic": replace(base, queue_ahead_fraction=ZERO),
        "combined": replace(base, inbound_us=500_000, compute_us=100_000, outbound_us=500_000,
                            ack_us=500_000, depth_fraction=Decimal("0.25"),
                            fee_multiplier=base.fee_multiplier * Decimal("1.25"), redemption_delay_us=1800 * SECOND),
    }
