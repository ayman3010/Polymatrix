"""Taker hold from the market state at send time: the regression hold model (execution setting hold_model = 1).

Frozen fit, 2026-10-26: OLS of y = log(hold_ms - 172) on the live FAK buys of bot 56b89c7f (BTC 5m), all 465 orders
sent 2026-10-24 23:25 to 2026-10-25 23:09 UTC. Fit code: research/hold-model/fit_engine_model.py (commit 612173d4),
inputs from research/hold-model/covariates.py; in-sample R^2 0.50. Out of sample (fit to Oct 25 10:30, 269 later
orders): log score +0.29 nats per order (t 6.3) and CRPS 42 ms lower (t 1.5) than a random pick from the
measured holds. Like the random pick, the model does not see the level shift of the holds after 12:30 UTC.

Covariates at the send time S (the order's venue arrival less the order delay), all from data the engine holds
at S. Binance: the last delivered update (receipt time, which includes the measured feed age) at or before S,
S - 100 ms and S - 1 s. The fit used the same rule on Binance aggTrades (trade time <= S - 107 ms). Book:
PMData l2 rows (book, price_change, tick_size_change) of the market's Up book with receipt time in [S - 1 s, S)
and [S - 500 ms, S); a quiet book is zero rows in [S - 500 ms, S). Each covariate is clipped to its training
range. Hold = 172 ms + exp(prediction + one training residual), capped at the longest live hold, with the
residual picked by the same hash as the random pick (market, order key, arrival), so reruns agree. A hold floor
quantile q > 0 (page setting "slower half") picks the residual only from the largest (1 - q) share of the residuals.
"""
from __future__ import annotations

import bisect
import hashlib
import math
from collections import deque

from .types import SECOND

FLOOR_MS = 172.0
CAP_MS = 3522.0                        # longest live hold in the fit sample
BINANCE_STALE_US = 120 * SECOND         # no Binance update for this long before S - 1 s: no feed, fall back
FIT = {"date": "2026-10-26", "orders": 465, "first": "2026-10-24T23:25:16Z", "last": "2026-10-25T23:09:28Z",
       "bot": "56b89c7f", "fit_commit": "612173d4", "r2": 0.498}
FEATURES = ('log_abs_move_1s', 'signed_move_1s', 'log_abs_move_100ms', 'log_book_updates_1s', 'log_seconds_into_window', 'log_book_updates_500ms', 'quiet_book_500ms')
COEF = (8.935110, 3.310880, -0.881500, 0.854984, -0.176445, 0.070055, -0.783008, -2.883331)
LO = (0.000000, -0.756170, 0.000000, 0.000000, 1.461866, 0.000000, 0.000000)
HI = (1.422287, 3.146594, 1.421987, 7.271009, 5.634200, 6.745236, 1.000000)
RESIDUALS = (
    0.9584, 1.6706, 0.3363, -0.5402, -1.2665, 1.5871, -0.2632, 1.5466, 1.7859, 0.8349, 0.6228, 0.2928,
    0.0992, 0.6465, 0.7846, 0.9325, 0.3525, -0.4992, 0.3040, 1.6604, 2.4921, -0.7753, 0.6556, -0.7076,
    1.2917, 1.6982, -0.0577, 1.0518, -1.0422, 0.1951, 0.9824, 0.7085, -1.2604, -1.6771, -0.8893, 0.1910,
    0.7838, -1.2197, -0.9984, 1.3465, -0.0439, -0.6081, 0.5670, -0.1295, 0.9220, 0.1258, 1.1106, 0.5177,
    0.2415, -0.2871, 2.1537, 0.0820, -1.1790, 0.2116, 3.9740, -0.8979, 0.4591, 1.6429, -2.6749, -2.2228,
    -0.1061, -1.3650, 0.1371, 1.3430, -0.5549, -1.4060, -1.3598, -3.1205, -1.4348, -0.1149, 0.6496, 0.1341,
    1.6466, -1.5391, -0.1355, -1.0203, -0.7013, -1.8330, -1.4338, -0.9598, 0.5753, -0.9154, -1.3356, 0.2697,
    0.8083, -0.9798, -1.7137, -0.4459, -4.0450, -0.2401, -0.6315, -1.3510, 0.9513, -0.1102, 0.4285, -1.2568,
    -1.1432, -0.1518, -1.1178, -0.3693, 0.7100, -0.0387, 0.4145, -1.2287, 0.2706, 0.5528, -1.8769, -1.3736,
    -1.4654, 0.3435, 0.3698, -0.2413, -0.7907, -0.7353, -1.6805, -2.3558, -0.6879, -0.5641, -1.1108, -0.6015,
    -1.8161, 1.4228, -0.3957, 0.0462, -1.2209, 0.0547, 0.9656, 0.3134, 0.5862, -1.1673, 0.0302, 0.4707,
    -2.0056, -1.7305, -2.3685, -0.2326, -1.1058, -1.0026, -2.3603, -0.0871, -1.5268, -0.2853, -0.9983, -1.9704,
    -0.4036, -0.3287, -0.4283, -0.1444, -1.3347, -0.0330, -1.0320, -1.0725, -0.9528, -1.5384, -0.3235, -2.1052,
    -1.3351, -1.5261, -1.0609, -0.2937, 0.3858, 1.0920, -1.3481, -0.6803, -1.2482, -0.5285, 0.5103, 0.3899,
    -0.6719, -4.2792, -0.9569, -1.2553, -0.5872, 0.2237, -3.1977, -0.5460, -0.6068, -0.6447, -2.8891, -1.1745,
    -0.3199, 0.8586, 1.2305, -0.1611, 2.1452, -0.5919, -0.2404, -2.1205, 0.7602, -1.2945, -1.9076, -0.6229,
    -0.0269, -0.1251, -0.6409, -0.8813, 0.0892, -1.2887, 1.3464, -1.0708, -0.7420, -0.7608, -0.8934, 0.0197,
    -0.9887, 0.4688, 0.2024, -1.6589, 2.7871, -1.3261, -1.2541, 2.6120, -1.0208, -1.6520, 0.2597, -0.2593,
    -1.5035, -0.8932, 0.9266, 0.7055, 3.3484, 0.5447, 1.5588, 0.5171, 0.8128, -0.8985, 0.4760, -0.7991,
    -0.1518, -2.7786, -0.0157, -2.5809, -1.5749, -1.3983, -0.4704, -0.1541, 0.9541, -0.3093, 0.8289, 0.6127,
    0.5178, 0.6427, -0.0600, -1.1000, -1.8575, 1.2017, 1.8571, -0.7270, 2.5736, 0.7704, -1.4531, 0.3544,
    -0.6660, -0.0974, 1.0192, 1.3831, 0.0486, -0.1980, 2.2680, 2.0212, 0.4947, 1.1220, -0.3772, 0.0990,
    0.4760, 2.3491, -0.7992, 0.3583, 0.5399, 0.2436, 0.7754, 0.7704, 0.6819, 0.5372, -0.9778, -0.5240,
    -0.2994, 1.4021, -0.1867, 0.9339, 0.5634, 0.8749, 1.3980, -0.1472, -0.3445, -0.8705, 1.6170, 0.3224,
    -0.2111, -0.4073, 0.7878, 0.5641, 4.2690, 1.3372, 1.4930, 1.6497, 0.4303, -0.0865, 0.5309, 2.1672,
    1.2744, 0.0911, 1.0241, -1.3715, -0.5687, -0.1389, 1.3223, 0.8994, 1.6036, 0.8795, -0.3755, 2.5522,
    0.1758, -0.7298, -0.5165, 0.1970, -1.2831, 3.0111, 0.7773, 0.4615, -1.0728, 0.9132, 0.2104, 1.2088,
    0.5462, -0.6759, 0.9332, 1.1803, 1.3404, 1.5259, -0.2664, -0.1776, -0.9873, 0.2281, 2.1853, 0.9584,
    -0.2221, 2.6812, -0.9425, -0.4347, 0.6693, 1.8603, 0.7432, -0.4546, 1.8512, 0.2776, 0.1802, -1.0035,
    1.8119, 0.8693, 0.6220, 1.7196, 1.2860, 0.5686, 0.2419, -0.7915, -2.2827, 2.5272, 1.7947, -0.8021,
    -0.2009, 0.1909, 1.0769, -0.8774, 0.8473, 1.0038, -1.1977, 1.8490, 1.5098, 0.9594, 0.6294, -0.9169,
    -1.9490, -1.1885, 2.3295, -0.5336, -0.4888, 1.4922, 0.8241, -0.5057, 0.8620, -0.4190, -0.9112, -1.0231,
    0.0125, 0.0733, -0.3199, -1.8008, -0.7949, 0.2588, 0.6783, -1.1157, 0.6400, 0.7270, 0.6462, -1.5759,
    0.4231, 2.0496, -0.3191, -0.3088, 1.1805, 0.3392, 0.3762, 1.7959, -0.2140, -0.8252, 0.9846, 0.4483,
    -1.2920, -2.1565, 2.0016, 1.8163, 0.3095, -0.8187, -0.8340, 0.7795, -0.1566, 2.4128, -0.0529, -1.3079,
    -0.6822, -1.9496, 0.8471, -0.2183, -0.1060, -0.1667, 0.6324, -0.8574, -0.5207, 1.2243, 1.4720, 0.6095,
    -0.0907, 0.0119, 0.7317, -1.1539, -1.0142, 1.5499, 0.2772, 0.2113, 0.7546, 1.5530, 2.0575, 0.8036,
    0.8705, 1.2074, 1.0918, 0.1221, -0.6654, -0.0271, -3.2603, 0.9195, 0.8734, 0.3592, -0.4684, -0.1775,
    0.4395, -0.1639, 0.2865, 1.4557, 1.0726, 1.7056, -1.3598, 0.2838, -1.0463,
)


def predict(x) -> float:
    """The model mean of log(hold_ms - 172) for one covariate vector (in FEATURES order), clipped to the training range."""
    return COEF[0] + sum(c * min(max(v, lo), hi) for c, v, lo, hi in zip(COEF[1:], x, LO, HI))


SORTED_RESIDUALS = tuple(sorted(RESIDUALS))


def hold_us(x, market_slug: str, key: str, now_us: int, floor_quantile=0) -> int:
    digest = hashlib.sha1(f"{market_slug}|{key}|{now_us}".encode()).digest()
    residuals = SORTED_RESIDUALS[int(len(RESIDUALS) * floor_quantile):] if floor_quantile else RESIDUALS
    residual = residuals[int.from_bytes(digest[:4], "big") % len(residuals)]
    return int(round(min(CAP_MS, FLOOR_MS + math.exp(predict(x) + residual)) * 1000))


def features(abs_move_1s_bp, signed_move_1s_bp, abs_move_100ms_bp, book_updates_1s, book_updates_500ms,
             seconds_into_window):
    return (math.log1p(abs_move_1s_bp), signed_move_1s_bp, math.log1p(abs_move_100ms_bp), math.log1p(book_updates_1s),
            math.log1p(seconds_into_window), math.log1p(book_updates_500ms), float(book_updates_500ms == 0))


class HoldInputs:
    """The venue-side record of recent book rows per market and Binance prices per asset, for the covariates."""

    def __init__(self):
        self.books = {}
        self.binance = {}

    def book(self, market, receipt_us):
        rows = self.books.get(market)
        if rows is None:
            rows = self.books[market] = deque()
        rows.append(receipt_us)
        while rows and rows[0] < receipt_us - 2 * SECOND:
            rows.popleft()

    def price(self, asset, receipt_us, price):
        points = self.binance.get(asset)
        if points is None:
            points = self.binance[asset] = deque()
        points.append((receipt_us, float(price)))
        # Keep the newest point older than 1.5 s, so the price at S - 1 s stays known in a quiet feed.
        while len(points) > 1 and points[1][0] <= receipt_us - 3 * SECOND // 2:
            points.popleft()

    def _price_at(self, points, t):
        i = bisect.bisect_right(points, (t, math.inf)) - 1
        return points[i] if i >= 0 else None

    def abs_move_1s_bp(self, market, send_us):
        """|Binance move| of the market's asset over the 1 s before send_us (bp), or None with no feed (MOVE_ACTIVITY_HOLD)."""
        points = self.binance.get(market.asset)
        if not points:
            return None
        points = list(points)
        now, before_1s = self._price_at(points, send_us), self._price_at(points, send_us - SECOND)
        if now is None or before_1s is None or before_1s[0] < send_us - SECOND - BINANCE_STALE_US:
            return None
        return abs(math.log(now[1] / before_1s[1])) * 1e4

    def covariates(self, market, send_us, outcome):
        """FEATURES at send_us, or None when a covariate is missing (no Binance feed)."""
        points = self.binance.get(market.asset)
        if not points:
            return None
        points = list(points)
        now, before_1s, before_100ms = (self._price_at(points, t) for t in (send_us, send_us - SECOND, send_us - SECOND // 10))
        if before_1s is None or before_1s[0] < send_us - SECOND - BINANCE_STALE_US:
            return None
        sign = 1.0 if outcome == "Up" else -1.0
        r1 = math.log(now[1] / before_1s[1])
        r100 = math.log(now[1] / before_100ms[1])
        rows = list(self.books.get(market.slug, ()))
        end = bisect.bisect_left(rows, send_us)
        n1s = end - bisect.bisect_left(rows, send_us - SECOND)
        n500 = end - bisect.bisect_left(rows, send_us - SECOND // 2)
        return features(abs(r1) * 1e4, sign * r1 * 1e4, abs(r100) * 1e4, n1s, n500, (send_us - market.start_us) / SECOND)
