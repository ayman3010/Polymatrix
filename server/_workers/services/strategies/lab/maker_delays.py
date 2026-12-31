"""Measured delays of live post-only bids and their cancels, for the paper maker bots and the maker replay.

Source (from 2026-11-13): the live ETH touch probe (bot a15f4f71, ETH 5m, 2026-11-13 05:46 to 10:44 UTC, the order
path since Nov 1), server/backtesting/research/twin-calibration/delays.py. `post_ms`: send to answer of 3,155 bids
(ack lines); `cancel_ms`: send to answer of 2,884 cancels with status `canceled` (the bid still rested). Quantiles
0%, 5%, ..., 100% in ms: post p50 34, p90 45; cancel p50 32, p90 44.

The Oct 28 probe (BTC 5m, the order path before Nov 1; OCT28_* below) was 2.4 times slower at the median and 11
times at p90 (post p50 81, p90 501, p95 886 ms), and slower on fast markets. On Nov 13 the time does not change with the 1 s ETH
Binance move at the send (post p50 33, 34, 34 ms and cancel p50 33, 33, 34 ms in the 3 buckets, sends to 08:00 UTC),
so the bucket tables are the overall table. With the Oct 28 tables the paper twin of the touch probe rested its bids
late: 21% of its bids were at or over the best ask when they rested (live: 6% refused). In the replay of those
windows, these tables alone take the settled P&L gap to live from -18.90 to -7.31 USD (research/twin-calibration).
The tables measure the order path (box to exchange), not a rule, so every paper resting bot uses them.

The bid rests (and the cancel takes effect) at the exchange before the answer comes back, so a draw is the measured
time less the one-way leg back to the box (half the 24 ms warm round trip). The exchange holds neither a post-only
bid nor a cancel (docs/live_trading.md); these times are the request path and the engine's own work."""
from __future__ import annotations

import random
from typing import Optional, Sequence

from _core.trading import fill_model

POST_MS_QUANTILES = (26, 29, 30, 31, 31, 32, 32, 33, 33, 34, 34, 35, 36, 36, 37, 38, 40, 42, 45, 63, 1330)
CANCEL_MS_QUANTILES = (25, 27, 28, 28, 29, 29, 30, 30, 31, 31, 32, 33, 33, 34, 35, 36, 38, 40, 44, 60, 1924)
# By the absolute 1 s Binance move at the send: under 0.3 bp, 0.3 to 1 bp, 1 bp or more (the same table, see above).
MOVE_EDGES_BP = (0.3, 1.0)
POST_MS_BY_MOVE = (POST_MS_QUANTILES,) * 3
CANCEL_MS_BY_MOVE = (CANCEL_MS_QUANTILES,) * 3

# The live maker probe of 2026-10-28 (BTC 5m, 17:25 to 23:10 UTC; ./data/research/maker_probe_2026-10-28,
# derived/bids.csv): 1,126 accepted bids, 1,020 confirmed cancels; by move: under 0.3 bp (737 bids, 646 cancels),
# 0.3 to 1 bp (229, 243), 1 bp or more (160, 131). Kept for the record and for replays of that period.
OCT28_POST_MS_QUANTILES = (31, 38, 40, 41, 43, 46, 48, 52, 58, 67, 81, 93, 110, 135, 162, 208, 252, 330, 501, 886, 4299)
OCT28_CANCEL_MS_QUANTILES = (29, 32, 33, 36, 38, 41, 45, 52, 62, 73, 90, 109, 134, 171, 203, 257, 328, 442, 598, 1013,
                             3606)
OCT28_POST_MS_BY_MOVE = (
    (32, 38, 39, 40, 42, 43, 44, 46, 48, 52, 54, 63, 77, 92, 110, 144, 204, 251, 387, 758, 4299),
    (31, 39, 42, 48, 54, 64, 70, 80, 87, 99, 119, 136, 153, 179, 206, 243, 284, 330, 462, 1108, 2967),
    (39, 53, 64, 70, 90, 98, 107, 123, 136, 148, 161, 215, 239, 270, 304, 358, 474, 543, 778, 1107, 2862),
)
OCT28_CANCEL_MS_BY_MOVE = (
    (29, 32, 33, 34, 35, 36, 38, 41, 43, 47, 52, 63, 76, 95, 125, 172, 224, 325, 501, 952, 3174),
    (29, 37, 42, 54, 64, 73, 83, 104, 123, 139, 164, 188, 222, 263, 308, 350, 434, 533, 664, 1058, 2656),
    (39, 59, 76, 90, 101, 109, 126, 145, 168, 188, 198, 233, 249, 287, 382, 430, 528, 613, 821, 1246, 3606),
)
RETURN_LEG_MS = 12.0


def _draw(quantiles: Sequence[float], rng: Optional[random.Random]) -> float:
    """Seconds: a uniform draw on the quantile curve (linear between the 5% points), less the return leg."""
    u = (rng or random).random() * (len(quantiles) - 1)
    lo = int(u)
    hi = min(lo + 1, len(quantiles) - 1)
    ms = quantiles[lo] + (quantiles[hi] - quantiles[lo]) * (u - lo)
    return max(ms - RETURN_LEG_MS, 0.0) / 1000.0


def _bucket(move_bp: float) -> int:
    move = abs(move_bp)
    return sum(move >= edge for edge in MOVE_EDGES_BP)


def post_s(rng: Optional[random.Random] = None, move_bp: Optional[float] = None, rule: Optional[str] = None) -> float:
    """Time from the decision to a paper bid resting in the book.

    With `rule` (from 2026-11-15): the live send-to-ack table of that rule's own order path in the shared fill model
    (research/common/fill_model.py; signalbid p50 361 ms, thinmk 47 ms, touchprobe 34 ms; other rules: the touch
    probe table). Without it: the Nov 13 table below."""
    if rule is not None:
        return fill_model.post_ms(fill_model.twin_path(rule), rng) / 1000.0
    return _draw(POST_MS_QUANTILES if move_bp is None else POST_MS_BY_MOVE[_bucket(move_bp)], rng)


def cancel_s(rng: Optional[random.Random] = None, move_bp: Optional[float] = None, rule: Optional[str] = None) -> float:
    """Time from the decision to a paper cancel taking effect (prints in between can still fill the bid)."""
    if rule is not None:
        return fill_model.cancel_ms(rule, rng) / 1000.0
    return _draw(CANCEL_MS_QUANTILES if move_bp is None else CANCEL_MS_BY_MOVE[_bucket(move_bp)], rng)
