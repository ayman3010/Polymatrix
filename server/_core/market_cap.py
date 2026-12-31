"""Per-market exposure limit of a live bot and its paper twin (owner rule 2026-11-15, control 2; docs/risk.md).

The worst-case loss of a bot in one market is the largest loss over the possible winners:

    L = max over outcomes w of [ cost of all fills - shares held of w x 1.00 + USD of the open orders on the other
        outcomes ]

An open order on the winner can only gain, so it does not add. Two bids on both outcomes count as one bet (only one
side can lose), and a complete pair (both outcomes held) pays 1.00 a share. A new order is refused (reason
"market_cap") when L with that order is above the cap C and above L without it:

    C = max(S / 4, one order at the stage size)      (RULE = "max", the default)
    C = S / 4                                        (RULE = "strict")

S = the base stop of the bot in USD. No stop (S <= 0) means no cap. Mode: env MARKET_CAP_MODE=live refuses; the
default (dry) only logs what it would refuse ("market_cap_dry"), so the dry-run list comes first. This module is pure: the lab strategy
(server/_workers/services/strategies/lab_strategy.py) and the maker probes (esports_maker_probe.py) call it.
"""
from __future__ import annotations

import os
from typing import Dict, Optional

RULE = "max"
REASON = "market_cap"
MODE_ENV = "MARKET_CAP_MODE"        # "live" refuses; anything else (default "dry") only logs "market_cap_dry"


def enforced() -> bool:
    return os.getenv(MODE_ENV, "dry").strip().lower() == "live"


# ---- control 4: fills per ET day (owner rule 2026-11-15, 11:00 ET) --------------------------------------------------
# cap_i = (sigma_i / sd_i)^2 fills per US Eastern day (docs/risk.md). A bot whose fills of the current ET day reached
# its cap posts no new order (reason "day_cap"); resting bids go by the bot's normal path; held positions settle.
DAY_REASON = "day_cap"
DAY_MODE_ENV = "DAY_CAP_MODE"       # "live" refuses; the default (dry) only logs "day_cap_dry"
DAY_KEY = "max_fills_day"           # app bots: the key in strategy_instance.updown_parameters


def day_enforced() -> bool:
    return os.getenv(DAY_MODE_ENV, "dry").strip().lower() == "live"


def et_day(t: float) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(t, ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def et_day_start_utc(t: float):
    """The start of the ET day of `t`, as a naive UTC datetime (the future_orders time columns are naive UTC)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    local = datetime.fromtimestamp(t, ZoneInfo("America/New_York")).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def day_cap_of(params) -> Optional[int]:
    try:
        v = (params or {}).get(DAY_KEY)
        return int(v) if v is not None and int(v) >= 0 else None
    except (TypeError, ValueError):
        return None


def day_capped(fills_today: int, cap: Optional[int]) -> bool:
    return cap is not None and fills_today >= cap


def cap_usd(stop: Optional[float], one_order: float, rule: str = RULE) -> Optional[float]:
    """The cap C in USD, or None when the bot has no stop."""
    if stop is None or float(stop) <= 0:
        return None
    quarter = float(stop) / 4.0
    return quarter if rule == "strict" else max(quarter, float(one_order or 0))


def worst_case(cost: Dict[str, float], shares: Dict[str, float], open_usd: Dict[str, float],
               outcomes=None) -> float:
    """L in USD for one market. Each dict maps an outcome to: the USD paid for its fills, the shares held of it, the
    USD of the open orders on it. `outcomes` = all outcomes of the market (default: the keys seen, plus one more
    outcome when fewer than two are seen, since a binary market can always resolve to the side the bot has not)."""
    names = set(outcomes or ()) | set(cost) | set(shares) | set(open_usd)
    if len(names) < 2:
        names.add(None)
    paid = sum(float(v) for v in cost.values())
    opened = sum(float(v) for v in open_usd.values())
    worst = max(paid - float(shares.get(w, 0.0)) + opened - float(open_usd.get(w, 0.0)) for w in names)
    return round(max(0.0, worst), 6)


def refuse(cost: Dict[str, float], shares: Dict[str, float], open_usd: Dict[str, float], outcome: str,
           usd: float, cap: Optional[float], outcomes=None) -> tuple[bool, float]:
    """(True when a new order of `usd` on `outcome` takes L above the cap, L with the order). An order that does not
    raise L (for example the second leg of a pair) is never refused."""
    after = dict(open_usd)
    after[outcome] = float(after.get(outcome, 0.0)) + float(usd)
    loss = worst_case(cost, shares, after, outcomes)
    before = worst_case(cost, shares, open_usd, outcomes)
    return (cap is not None and loss > cap + 1e-9 and loss > before + 1e-9), loss
