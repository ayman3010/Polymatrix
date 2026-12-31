"""One calibrated fill model for every replay and paper twin (research rules 8.6 and 8.17).

Fit and check: server/backtesting/research/fill-calibration/README.md (live orders of 2026-11-13 to 2026-11-15).
Home: server/_core/trading/ (engine plan step 1); backtesting/research/common/fill_model.py re-exports it.
Users: the engine PaperVenue, the backtest Broker (infra/execution.py), the app paper engine (lab/maker_delays.py, execution/paper_resting_orders.py, the paper FAK path of
execution/order_execution_service.py), the sports maker probes (dry-run), and the research replays (maker_fills,
fak_fill). Only numpy: the box workers import this module.

Families
  maker_join     a post-only bid at the best bid or below it: it waits in the queue of its price level.
  maker_improve  a post-only bid above the best bid (a new level): no queue is ahead when it rests.
  taker_fak      a FAK buy with a cap price: it fills at the best ask when it reaches the book, if ask <= cap.

The parts of the model
  1. Delay. A bid rests (a FAK order meets the book) at decision + post delay. The post delay is a draw from the live
     send-to-ack times of the same order path (POST_MS[path]), less the one-way return leg (RETURN_LEG_MS). A cancel
     takes effect at cancel decision + a draw from CANCEL_MS[path] less the return leg. A FAK draw includes the
     exchange hold of the 5m markets.
  2. Queue place. At rest, the shares ahead of us = QUEUE_SHARE[venue] x the size of our price level (our own shares
     not included). 1.0 = the back of the queue, 0.0 = the front. The share stands in for the cancels ahead of us.
  3. Prints that reach a BUY bid at token price p:
       - a taker SELL of our token at p or lower, or a taker BUY of the other token at 1 - p or higher (a mint match);
       - at p: the print volume first takes the queue ahead, then fills us (a partial fill is possible);
       - through p (a better price for the taker): our level is gone; we fill, capped by the print size.
  4. A resting bid at p fills at p.
"""
from __future__ import annotations

import random
from typing import NamedTuple, Optional, Sequence, Tuple

import numpy as np

FAMILIES = ("maker_join", "maker_improve", "taker_fak")
RETURN_LEG_MS = 12.0          # half the warm 24 ms round trip box <-> CLOB: the order is live before the ack arrives

# --- FIT (fill-calibration/calibrate.py, fit half of the live orders; copy the numbers from fit.json) ---------------
# Quantiles 0%, 5%, ..., 100% in ms of the live send-to-ack (post) and send-to-answer (cancel) times per order path.
POST_MS = {
    # lab makers (app workers on the box)
    "signalbid": (46, 73.5, 102, 109, 136, 170, 190, 205, 227, 245, 361, 389, 487, 556, 714, 787, 847, 1063, 1336, 1904,
                  2214),
    "thinmk": (27.4, 32.8, 34.6, 36.1, 37.4, 38.8, 40.2, 41.6, 43, 44.8, 47, 49, 51.8, 54.8, 58.6, 63.3, 70, 79.8, 96.3,
               138, 3530),
    "touchprobe": (25.9, 28.7, 29.4, 30, 30.6, 31.1, 31.7, 32.2, 32.6, 33.1, 33.7, 34.2, 34.9, 35.8, 36.6, 37.5, 38.7,
                   40.7, 44, 60.2, 1259),
    # FAK takers (lab): the time includes the exchange hold of the 5m markets (hourend: 1h markets, 3 orders only)
    "staleask": (215, 294, 378, 395, 484, 570, 607, 680, 775, 791, 902, 968, 1020, 1060, 1120, 1160, 1192, 1225, 1442,
                 1765, 2449),
    "hourendtk": (188, 189, 190, 191, 192, 193, 194, 195, 196, 197, 198, 198, 199, 199, 200, 200, 200, 201, 201, 202, 202),
    # sports pre-game probes (their own process; all 1,481 live posts of 2026-11-14 and 15)
    "probe": (25.5, 28.3, 29.3, 30.1, 30.8, 31.4, 32.1, 32.8, 33.6, 34.4, 35.4, 36.3, 37.4, 38.8, 40.6, 42.2, 44.7, 48.8,
              57.7, 83.9, 1803),
    # any other lab maker: the touch probe table (the warm order path, as the Nov 13 table before)
    "default": (25.9, 28.7, 29.4, 30, 30.6, 31.1, 31.7, 32.2, 32.6, 33.1, 33.7, 34.2, 34.9, 35.8, 36.6, 37.5, 38.7,
                40.7, 44, 60.2, 1259),
}
CANCEL_MS = {
    "signalbid": (26.9, 27.8, 29.7, 30.3, 32.3, 33.3, 39.1, 41.5, 49.7, 89.2, 114, 153, 176, 210, 228, 236, 292, 468,
                  546, 718, 3393),
    "thinmk": (2.2, 29, 30.1, 31.1, 32.1, 33, 34.1, 35.2, 36.3, 37.7, 39.4, 41.3, 43.2, 45.7, 48.6, 51.9, 56.6, 64.1,
               76.7, 106, 10404),
    "touchprobe": (24.9, 27.4, 28.1, 28.9, 29.6, 30.3, 30.9, 31.5, 31.9, 32.4, 32.8, 33.4, 34, 34.8, 35.7, 37, 38.5,
                   41.2, 45.3, 65.4, 1788),
    "probe": (25.3, 27.5, 28.1, 28.6, 29.0, 29.6, 30.1, 30.6, 31.1, 31.8, 32.3, 33.1, 33.9, 35.0, 36.1, 37.6, 39.1, 41.6,
              46.2, 56.6, 2870),
    "default": (24.9, 27.4, 28.1, 28.9, 29.6, 30.3, 30.9, 31.5, 31.9, 32.4, 32.8, 33.4, 34, 34.8, 35.7, 37, 38.5, 41.2,
                45.3, 65.4, 1788),
}
FAK_DEFAULT = "staleask"      # the FAK table for a rule with no table of its own

# Versions: a test window freezes the version of its twin (engine spec `fill_model.version`). A new fit adds a version;
# an old version never changes. VERSION is the one the twins use now.
# fm-2026-11-15.2 (engine plan step 0): + 'signalbid/first_post', the live BTC move maker chain from the signal
# receive to the ack of its first post after a signal (the clock turn, the code and the post; 71 first posts of
# 2026-11-15, p50 772 ms, p90 2,463 ms; research/fill-calibration/step0_signalbid.py). The twin waits this from
# its own decision, so it rests when the live bid rests. All other tables are the same as fm-2026-11-15.
FIRST_POST_MS_20261115 = (101.3, 204.1, 248.5, 340.1, 364.8, 420.7, 463.2, 509.7, 660.0, 738.2, 771.9, 796.0, 862.5,
                          929.4, 1089.3, 1379.7, 1649.4, 1812.3, 2462.5, 3060.6, 5481.6)
# Binance trade time to our receive (Tokyo to Ireland), for replays that start from the exchange time of the trade.
FEED_MS_BINANCE = (101.6, 102.8, 103.3, 105.0, 109.1, 112.3, 114.3, 116.0, 119.1, 121.9, 125.5, 128.6, 137.8, 142.3,
                   155.3, 163.5, 165.5, 174.6, 182.1, 252.6, 444.6)
# fm-2026-11-15.3 (speed fixes, research/signal-maker section 9): the signalbid step runs on the Binance trade itself and
# sends its post at once (no clock turn, no DB read before the send), live and twin alike. The twin decides on the same
# trade as live, so it waits only send to book: 'signalbid/fast_post' = our BTC move-maker posts from the send to the
# first public book frame that shows the bid (research/exchange-hold, visible.csv, 41 posts of 2026-11-15, p50 120 ms,
# p90 434 ms). PROVISIONAL: the low tail (2 to 15 ms) is a match with another 5-share order, so it is raised to 24 ms
# (the warm round trip, 22 ms, plus the book update); replace it with the live fast-path stamps (signal_post lines).
FAST_POST_MS_20261115 = (24.0, 24.0, 24.0, 24.0, 24.0, 25.3, 44.4, 70.4, 94.3, 103.8, 119.6, 123.8, 143.3, 169.7,
                         221.7, 264.8, 334.0, 336.0, 433.7, 673.8, 1289.7)
# fm-2026-11-16 (research/signal-maker section 10): the same twin path as fm-2026-11-15.3 (the twin waits
# 'signalbid/fast_post' from its send start: its own feed and chain are real), plus the measured fast-path chain of the
# twin for replays that start from the exchange time of the crossing trade. 31 first posts after a trigger, paper twin
# c7c807d7, 2026-11-16 05:00 to 06:06 UTC ('signal_post' lines): 'signalbid/fast_feed' = Binance trade time to box
# receive (p50 133 ms, p90 588 ms); 'signalbid/fast_chain' = box receive to send start (p50 0.6 ms, p90 3.0 ms).
# A replay waits fast_feed + fast_chain + fast_post. All other tables are the same as fm-2026-11-15.3.
FAST_FEED_MS_20261116 = (101.5, 105.5, 107.7, 109.3, 110.3, 111.5, 112.2, 121.0, 127.8, 131.1, 133.1, 139.5, 145.0,
                         158.6, 237.2, 290.4, 459.0, 511.3, 588.3, 845.4, 2278.9)
FAST_CHAIN_MS_20261116 = (0.2, 0.3, 0.3, 0.3, 0.3, 0.3, 0.4, 0.5, 0.5, 0.5, 0.6, 0.6, 0.8, 0.9, 1.0, 1.0, 1.4, 2.0,
                          3.0, 22.2, 154.6)
DELAY_TABLES = {
    "fm-2026-11-15": {"post": POST_MS, "cancel": CANCEL_MS},
    "fm-2026-11-15.2": {"post": {**POST_MS, "signalbid/first_post": FIRST_POST_MS_20261115}, "cancel": CANCEL_MS},
    "fm-2026-11-15.3": {"post": {**POST_MS, "signalbid/first_post": FIRST_POST_MS_20261115,
                                 "signalbid/fast_post": FAST_POST_MS_20261115}, "cancel": CANCEL_MS},
    "fm-2026-11-16": {"post": {**POST_MS, "signalbid/first_post": FIRST_POST_MS_20261115,
                               "signalbid/fast_post": FAST_POST_MS_20261115,
                               "signalbid/fast_feed": FAST_FEED_MS_20261116,
                               "signalbid/fast_chain": FAST_CHAIN_MS_20261116}, "cancel": CANCEL_MS},
}
# fm-2026-11-18 (order-path fixes): the same tables as fm-2026-11-16. Live now posts the replacement of a cancelled bid
# when the user WebSocket reports the cancel (the cancel in effect + one return leg), not after a 0.35 s REST check.
# The twin does the same: its replacement waits CANCEL_CONFIRM_LEG_MS after its cancel takes effect
# (cancel_confirm_leg_s), and a feed update that comes while a step is busy runs right after it (latest one only).
DELAY_TABLES["fm-2026-11-18"] = DELAY_TABLES["fm-2026-11-16"]
VERSION = "fm-2026-11-18"
# The path of a lab twin's posts, by version and rule (the table key); a rule not listed uses its own name.
TWIN_PATHS = {
    "fm-2026-11-15": {},
    "fm-2026-11-15.2": {"signalbid": "signalbid/first_post"},
    "fm-2026-11-15.3": {"signalbid": "signalbid/fast_post"},
    "fm-2026-11-16": {"signalbid": "signalbid/fast_post"},
    "fm-2026-11-18": {"signalbid": "signalbid/fast_post"},
}
# The one-way leg of the user WebSocket push that reports a cancel (the twin's wait before a replacement post).
CANCEL_CONFIRM_LEG_MS = RETURN_LEG_MS
# Versions whose twins wait CANCEL_CONFIRM_LEG_MS after a cancel (older versions: 0).
_CONFIRM_LEG_VERSIONS = frozenset({"fm-2026-11-18"})
TWIN_PATH = TWIN_PATHS[VERSION]
# Share of the level size ahead of a resting bid, by venue. crypto: fit on the live lab makers (thinmk, touchprobe,
# signalbid). sports: the pre-game probes have no recorded book to fit on; their paper twin stays at the back of the
# queue until the cancel lines give a fit (README, "Sports probes").
QUEUE_SHARE = {"crypto": 0.3, "sports": 1.0}
# --- END FIT -------------------------------------------------------------------------------------------------------


class Fill(NamedTuple):
    t_ms: int
    shares: float
    price: float
    kind: str            # 'queue' (a print at our price after the queue ahead) or 'through' (a print through it)


def draw_ms(quantiles: Sequence[float], rng: Optional[random.Random] = None) -> float:
    """A uniform draw on the quantile curve (linear between the 5% points)."""
    u = (rng or random).random() * (len(quantiles) - 1)
    lo = int(u)
    hi = min(lo + 1, len(quantiles) - 1)
    return quantiles[lo] + (quantiles[hi] - quantiles[lo]) * (u - lo)


def tables(version: Optional[str] = None) -> Tuple[dict, dict]:
    """(post tables, cancel tables) of a version (None: VERSION). An unknown version raises KeyError."""
    t = DELAY_TABLES[version or VERSION]
    return t["post"], t["cancel"]


def cancel_confirm_leg_s(version: Optional[str] = None) -> float:
    """Seconds from a paper cancel in effect to its confirm (the replacement may post then): the push leg of the user
    WebSocket for fm-2026-11-18 and later, 0 before."""
    return CANCEL_CONFIRM_LEG_MS / 1000.0 if (version or VERSION) in _CONFIRM_LEG_VERSIONS else 0.0


def twin_path(rule: Optional[str], version: Optional[str] = None) -> Optional[str]:
    """The table key of a lab twin's posts for `rule` in a version (None: VERSION)."""
    return TWIN_PATHS[version or VERSION].get(rule, rule) if rule else rule


def post_ms(path: Optional[str] = None, rng: Optional[random.Random] = None, version: Optional[str] = None) -> float:
    """Decision to the order live at the exchange (ms), for the order path `path` (a lab rule, 'probe', ...)."""
    post = tables(version)[0]
    return max(draw_ms(post.get(path or "default", post["default"]), rng) - RETURN_LEG_MS, 0.0)


def cancel_ms(path: Optional[str] = None, rng: Optional[random.Random] = None, version: Optional[str] = None) -> float:
    """Cancel decision to the cancel in effect (ms); prints before that can still fill the bid."""
    cancel = tables(version)[1]
    return max(draw_ms(cancel.get(path or "default", cancel["default"]), rng) - RETURN_LEG_MS, 0.0)


def fak_ms(path: Optional[str] = None, rng: Optional[random.Random] = None, version: Optional[str] = None) -> float:
    """Decision to a FAK order meeting the book (ms): the live send-to-ack time of the path, less the return leg."""
    post = tables(version)[0]
    table = post.get(path or FAK_DEFAULT) or post.get(FAK_DEFAULT) or post["default"]
    return max(draw_ms(table, rng) - RETURN_LEG_MS, 0.0)


def ahead(level_size: Optional[float], venue: str = "crypto") -> float:
    """Shares ahead of a bid that rests on a level of `level_size` other shares."""
    if level_size is None:
        return float("inf")
    return QUEUE_SHARE.get(venue, QUEUE_SHARE["crypto"]) * max(float(level_size), 0.0)


def family_of(price: float, best_bid: Optional[float], tick: float = 0.01) -> str:
    """maker_improve if the bid is above the best bid of its token, else maker_join."""
    if best_bid is None or not np.isfinite(best_bid):
        return "maker_improve"
    return "maker_improve" if price > best_bid + tick / 2 else "maker_join"


def print_step(bid: float, print_price: float, print_size: float, queue_ahead: float, left: float,
               sweep_cap: bool = True) -> Tuple[float, float, Optional[str]]:
    """One print that reaches our BUY bid (its price in our token's terms, a mint print as 1 - p).

    Returns (shares filled, queue ahead after the print, kind). A print above our bid does not reach it."""
    if left <= 1e-9 or print_price > bid + 1e-9:
        return 0.0, queue_ahead, None
    if print_price < bid - 1e-9:
        return (min(left, print_size) if sweep_cap else left), queue_ahead, "through"
    if print_size <= queue_ahead:
        return 0.0, queue_ahead - print_size, None
    return min(left, print_size - queue_ahead), 0.0, "queue"


def maker_fills(side: int, price: float, size: float, rest_ms: float, end_ms: float, queue_ahead: float,
                pts: np.ndarray, pdir: np.ndarray, pup: np.ndarray, psz: np.ndarray,
                is_up: Optional[np.ndarray] = None, mint: bool = True, sweep_cap: bool = True) -> list:
    """Fills of one BUY bid of `size` shares at token price `price`, live in (rest_ms, end_ms].

    side +1: a bid on the Up token; side -1: a bid on the Down token. pts/pdir/pup/psz: the prints of the market
    sorted by time (compact `prints`: ts, dir, price_up, size; dir -1 hits Up bids, +1 hits Down bids).
    mint=False keeps only the prints of our own token (needs is_up): the old paper model, for checks."""
    lo = int(np.searchsorted(pts, rest_ms, side="right"))
    hi = int(np.searchsorted(pts, end_ms, side="right"))
    out, left, q = [], float(size), float(queue_ahead)
    for j in range(lo, hi):
        if pdir[j] != -side:
            continue
        if not mint and is_up is not None and bool(is_up[j]) != (side == 1):
            continue
        px = float(pup[j]) if side == 1 else 1.0 - float(pup[j])
        got, q, kind = print_step(price, round(px, 6), float(psz[j]), q, left, sweep_cap)
        if got > 1e-9:
            out.append(Fill(int(pts[j]), got, float(price), kind))
            left -= got
            if left <= 1e-9:
                break
    return out


def fak_fill(side: int, cap: float, arrive_ms: float, tts: np.ndarray, bid: np.ndarray, ask: np.ndarray
             ) -> Optional[float]:
    """Price of a FAK BUY on the token of `side` with cap `cap` that meets the book at arrive_ms; None = killed.

    tts/bid/ask: the Up-token top of book (compact `tob`), sorted by time. The Down ask is 1 - the Up bid."""
    i = int(np.searchsorted(tts, arrive_ms, side="right")) - 1
    if i < 0:
        return None
    a = float(ask[i]) if side == 1 else 1.0 - float(bid[i])
    if not np.isfinite(a) or a <= 0 or a >= 1:
        return None
    return a if a <= cap + 1e-9 else None
