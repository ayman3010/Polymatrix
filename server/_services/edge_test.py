"""t-test of a bot's edge per $ on settled markets, with a correction for the number of bots tried.

One sample per settled market: net P&L in that market (fees and rebates included) / USDC
deployed in that market. Fills in one market move together, so a per-fill t is too high.
Null hypothesis: edge = 0.
"""

import math
from statistics import NormalDist, fmean, stdev

# Edge per $ that "N needed" is computed for (research standard 8.2: +3% needs about 4,400 markets).
TARGET_EDGE = 0.03
TARGET_T = 2.0
# Below this many markets the sample sd is too low to trust (often no loss yet), so N needed
# uses the standard's default of about 100% per $ (a 50c coin flip).
MIN_N_FOR_SD = 30
DEFAULT_SD = 1.0
_EULER_GAMMA = 0.5772156649015329
# A day that loses all of its stake (1 + r <= 0) has its log return taken at 1 + r = 1%.
LOG_FLOOR = 0.01


def _expected_max_z(trials: int) -> float:
    """Expected maximum of `trials` standard normal draws (Bailey and Lopez de Prado, 2014)."""
    if trials < 2:
        return 0.0
    inv = NormalDist().inv_cdf
    return (1 - _EULER_GAMMA) * inv(1 - 1 / trials) + _EULER_GAMMA * inv(1 - 1 / (trials * math.e))


def edge_test(returns: list[float], trials: int) -> dict:
    """Raw t, N needed and the deflated t for one bot.

    deflated_t is the probabilistic Sharpe statistic against SR0, the best per-market Sharpe that
    `trials` bots with zero edge give by luck; it is a z-score, so 2 means p < 0.023 after the
    correction. deflated_p = P(true edge <= 0 | the best of `trials` tries).
    """
    n = len(returns)
    out = {"n": n, "trials": trials, "target_edge": TARGET_EDGE, "mean": None, "sd": None,
           "t": None, "n_needed": None, "deflated_t": None, "deflated_p": None}
    if n == 0:
        return out
    mean = fmean(returns)
    out["mean"] = mean
    if n < 2:
        return out
    sd = stdev(returns)
    out["sd"] = sd
    # Markets for t = 2 at the target edge, with this bot's own spread of per-market returns.
    sd_for_power = sd if n >= MIN_N_FOR_SD else max(sd, DEFAULT_SD)
    out["n_needed"] = math.ceil((TARGET_T * sd_for_power / TARGET_EDGE) ** 2) if sd_for_power > 0 else None
    if sd == 0:
        return out
    sr = mean / sd
    out["t"] = sr * math.sqrt(n)
    if n < 3:
        return out
    m3 = fmean((r - mean) ** 3 for r in returns) / sd ** 3
    m4 = fmean((r - mean) ** 4 for r in returns) / sd ** 4
    sr0 = _expected_max_z(trials) / math.sqrt(n)
    denom = 1 - m3 * sr + (m4 - 1) / 4 * sr ** 2
    if denom <= 0:
        return out
    z = (sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom)
    out["deflated_t"] = z
    out["deflated_p"] = 1 - NormalDist().cdf(z)
    return out


def daily_vol(markets) -> dict:
    """Volatility of the bot's daily return: sd of ln(1 + P&L of the day / USDC deployed that day).

    markets: (settled_at, pnl, cost) per settled market. A day is a UTC calendar day with at least
    one settled market. A per-market log return is not used: a lost market (r = -100%) has no log.
    """
    days: dict = {}
    for settled, pnl, cost in markets:
        if settled is None or not cost:
            continue
        day = days.setdefault(settled.date(), [0.0, 0.0])
        day[0] += pnl
        day[1] += cost
    logs = [math.log(max(1 + pnl / cost, LOG_FLOOR)) for pnl, cost in days.values() if cost > 0]
    return {
        "daily_vol": stdev(logs) if len(logs) >= 2 else None,
        "daily_mean_log": fmean(logs) if logs else None,
        "vol_days": len(logs),
    }
