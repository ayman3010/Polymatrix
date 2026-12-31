"""Taker rebate program: weighted volume (wV) and tier, from docs.polymarket.com/programs/taker-rebates.

Read 2026-10-25:
    wV = Trade Size x (1 - Entry Price) x Category Weight x Bonuses
Trade Size = shares x the price paid, in USD. Only taker trades that pay a fee earn wV: a market whose
fee schedule rate is 0 (Geopolitics and the other free markets) earns none. The tier comes from the
last 30 days of wV. Bonuses are promotions with no public data, so they are left at 1. The page shows
BUY examples only; a SELL is counted the same way at its own fill price.
"""

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

WINDOW_DAYS = 30

# (category, weight, tag slugs), checked in this order; the first match wins.
CATEGORY_WEIGHTS = (
    ("Geopolitics", 0.0, {"geopolitics", "world-events"}),
    ("Crypto", 2.3, {"crypto", "crypto-prices"}),
    ("Sports", 1.0, {"sports", "esports"}),
    ("Politics", 1.3, {"politics", "elections"}),
    ("Finance", 1.3, {"finance", "stocks", "business"}),
    ("Mentions", 1.3, {"mentions"}),
    ("Tech", 1.3, {"tech", "ai"}),
    ("Economics", 1.7, {"economics", "economy", "fed", "inflation"}),
    ("Culture", 1.7, {"culture", "pop-culture"}),
    ("Weather", 1.7, {"weather", "climate"}),
)
OTHER = ("Other", 1.7)

# (name, 30-day wV threshold in USD, rebate rate), lowest first.
TIERS = (
    ("None", 0.0, 0.0),
    ("Bronze", 2_000.0, 0.03),
    ("Silver", 20_000.0, 0.08),
    ("Gold", 200_000.0, 0.18),
    ("Platinum", 1_000_000.0, 0.32),
    ("Diamond", 4_000_000.0, 0.44),
    ("Obsidian", 10_000_000.0, 0.50),
)


def category_of(tag_slugs: Iterable[str]) -> tuple[str, float]:
    """The program category and weight of a market, from its Gamma tag slugs."""
    tags = {str(slug).lower() for slug in tag_slugs if slug}
    for name, weight, slugs in CATEGORY_WEIGHTS:
        if tags & slugs:
            return name, weight
    return OTHER


def tier_for(wv_30d: float) -> Dict[str, Any]:
    """The tier that a 30-day weighted volume reaches, and the next tier."""
    index = max(i for i, (_, threshold, _) in enumerate(TIERS) if wv_30d >= threshold)
    name, _, rate = TIERS[index]
    nxt = TIERS[index + 1] if index + 1 < len(TIERS) else None
    return {
        "tier": index,
        "name": name,
        "rate": rate,
        "nextName": nxt[0] if nxt else None,
        "nextThreshold": nxt[1] if nxt else None,
    }


def rate_for_name(name: Optional[str]) -> Optional[float]:
    """The rebate rate of a tier name, as the tier table gives it."""
    for tier_name, _, rate in TIERS:
        if name and tier_name.lower() == str(name).lower():
            return rate
    return None


def market_terms(market: Dict[str, Any]) -> Dict[str, Any]:
    """Category, weight and taker fee rate of one Gamma market row."""
    category, weight = category_of(tag.get("slug") for tag in market.get("tags") or [] if isinstance(tag, dict))
    schedule = market.get("feeSchedule") or {}
    try:
        fee_rate = float(schedule.get("rate") or 0)
    except (TypeError, ValueError):
        fee_rate = 0.0
    return {"category": category, "weight": weight, "feeRate": fee_rate}


def weighted_volume(trades: List[Dict[str, Any]], terms: Dict[str, Dict[str, Any]], now_s: int) -> Dict[str, Any]:
    """wV of a wallet's taker trades (Data API rows), with the tier and the split by category and day.

    ``terms`` maps a condition id to ``market_terms``. A trade whose market is not in ``terms`` is
    counted as unknown and earns no wV.
    """
    total = 0.0
    trade_size = 0.0
    counted = free = unknown = 0
    by_category: Dict[str, Dict[str, float]] = defaultdict(lambda: {"wv": 0.0, "tradeSize": 0.0, "trades": 0})
    by_day: Dict[str, float] = defaultdict(float)
    for trade in trades:
        try:
            shares = float(trade.get("size") or 0)
            price = float(trade.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if shares <= 0 or not 0 < price < 1:
            continue
        market = terms.get(str(trade.get("conditionId") or "").lower())
        if market is None:
            unknown += 1
            continue
        if market["feeRate"] <= 0 or market["weight"] <= 0:
            free += 1
            continue
        size_usd = shares * price
        wv = size_usd * (1 - price) * market["weight"]
        total += wv
        trade_size += size_usd
        counted += 1
        cat = by_category[market["category"]]
        cat["wv"] += wv
        cat["tradeSize"] += size_usd
        cat["trades"] += 1
        day = datetime.fromtimestamp(int(trade.get("timestamp") or 0), tz=timezone.utc).strftime("%Y-%m-%d")
        by_day[day] += wv
    weights = {name: weight for name, weight, _ in CATEGORY_WEIGHTS} | {OTHER[0]: OTHER[1]}
    return {
        "windowDays": WINDOW_DAYS,
        "since": (now_s - WINDOW_DAYS * 86400) * 1000,
        "wv": round(total, 2),
        "tradeSize": round(trade_size, 2),
        "tier": tier_for(total),
        "trades": {"counted": counted, "free": free, "unknown": unknown, "total": len(trades)},
        "categories": sorted(
            (
                {"category": name, "weight": weights[name], "wv": round(v["wv"], 2),
                 "tradeSize": round(v["tradeSize"], 2), "trades": int(v["trades"])}
                for name, v in by_category.items()
            ),
            key=lambda row: -row["wv"],
        ),
        "days": [{"date": day, "wv": round(wv, 2)} for day, wv in sorted(by_day.items())],
    }


def dedupe_trades(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop rows that two time-paged reads both returned."""
    seen = set()
    out = []
    for row in rows:
        key = (row.get("transactionHash"), row.get("asset"), row.get("side"), row.get("size"),
               row.get("price"), row.get("timestamp"))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def take_terms(markets: Iterable[Dict[str, Any]], into: Optional[Dict[str, Dict[str, Any]]] = None):
    """Map condition id -> market_terms for Gamma market rows."""
    into = {} if into is None else into
    for market in markets or []:
        cid = str(market.get("conditionId") or "").lower()
        if cid:
            into[cid] = market_terms(market)
    return into
