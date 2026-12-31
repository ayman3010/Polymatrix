"""Business logic services for trader data and position calculations."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Dict, Any, Optional, cast
import json
import requests
import math
import re
import statistics
import threading
import time
from zoneinfo import ZoneInfo
from _clients.pmdata_service import (
    archive_covers_slug,
    market_data_source,
    align_trades_to_market,
    attach_quotes,
    downsample_quotes,
    invert_book,
    is_crypto_minute_slug,
    pad_quotes_to_window,
    parse_crypto_minute_slug,
    pmdata_service,
    replay_query_matches,
    PRE_MARKET_SECONDS,
    POST_MARKET_SECONDS,
    to_epoch_ms,
)
from _clients.market_assets import outcome_asset_ids
from _clients.polymarket_api_service import PolymarketAPIService
from _clients.polygonscan_service import polygonscan_service
from _services.trader_snapshot import snapshot_store, normalize_timestamp_ms
from _services import taker_rebate

_cache_lock = threading.Lock()
_ttl_cache: Dict[str, Any] = {}
_CACHE_TTL_SECONDS = 300
# SQL LIKE forms of pmdata_service.CRYPTO_MINUTE_SLUG, for the replay market search.
CRYPTO_MINUTE_SLUG_LIKE = [f"{coin}-updown-{tf}m-%" for coin in ("btc", "eth", "sol", "xrp") for tf in (5, 15)]


_inflight: Dict[str, Future] = {}

PNL_CHART_RANGES = {
    "1h": ("6h", "1h"),
    "2h": ("6h", "1h"),
    "6h": ("6h", "1h"),
    "12h": ("12h", "1h"),
    "day": ("1d", "1h"),
    "week": ("1w", "1h"),
    "month": ("1m", "1h"),
    "year": ("all", "1d"),
    "all": ("all", "1d"),
}
_DAY_MS = 86_400_000


def daily_pnl_changes(points: List[Dict[str, Any]]) -> Dict[int, float]:
    """Convert a cumulative mark-to-market series into UTC-day PnL changes."""
    last_by_day: Dict[int, float] = {}
    for point in points:
        try:
            ts = int(point.get("ts") or 0)
            pnl = float(point.get("pnl") or 0)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        last_by_day[(ts // _DAY_MS) * _DAY_MS] = pnl
    previous = 0.0
    changes: Dict[int, float] = {}
    for day in sorted(last_by_day):
        level = last_by_day[day]
        changes[day] = level - previous
        previous = level
    return changes


def pnl_metric(all_time: Optional[Dict[str, Any]], metric: str) -> Optional[float]:
    value = (all_time or {}).get(metric)
    return float(value) if isinstance(value, (int, float)) else None


def pnl_metric_points(raw: List[Any], metric: str, all_time: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """One metric of Polymarket's v2 user-pnl points as [{ts, pnl}].

    With ``all_time`` (user-stats), the series ends at that figure: it is the
    profile headline and fresher than the series, whose newest hourly buckets
    repeat the last computed value.
    """
    points = []
    for point in raw:
        if not isinstance(point, dict):
            continue
        value = pnl_metric(point, metric)
        ts = normalize_timestamp_ms(point.get("timestamp"))
        if value is not None and ts > 0:
            points.append({"ts": ts, "pnl": value})
    latest = pnl_metric(all_time, metric)
    latest_ts = normalize_timestamp_ms((all_time or {}).get("timestamp"))
    if latest is not None and latest_ts > 0:
        points = [p for p in points if p["ts"] < latest_ts] + [{"ts": latest_ts, "pnl": latest}]
    return points


def overlay_daily_pnl(days: List[Dict[str, Any]], changes: Dict[int, float]) -> List[Dict[str, Any]]:
    """Replace closed-token PnL with official daily changes, filling empty days."""
    by_day = {int(row["t"]): dict(row, pnl=0.0) for row in days}
    for day, pnl in changes.items():
        row = by_day.get(day)
        if row is None:
            by_day[day] = {"t": day, "positions": 0, "markets": 0, "volume": 0.0, "pnl": pnl}
        else:
            row["pnl"] = pnl
    return [by_day[day] for day in sorted(by_day)]

LEADERBOARD_LIMIT_MAX = 50
LEADERBOARD_OFFSET_MAX = 1000
# Volume floors stop tiny wallets with noisy turnover ratios from being tagged.
PERIOD_BOT_VOLUME_FLOOR = {
    "DAY": 50_000.0,
    "WEEK": 150_000.0,
    "MONTH": 400_000.0,
    "ALL": 800_000.0,
}
# Below ~50x (margin > 2% of volume) active human sports/politics traders dominate.
BOT_TURNOVER_MIN = 50.0
# Activity is counted in unique trade-minutes so split fills and one-off bursts (a whale
# sweeping for 20 minutes) don't look like sustained automated flow.
BOT_TRADE_SAMPLE = 500
BOT_MIN_TRADE_MINUTES = 100
BOT_TRADE_MINUTES_PER_DAY = 300.0
_BOT_NAME_TOKENS = {"bot", "bots", "botbot", "autobot", "robot", "mm", "marketmaker"}
_BOT_NAME_SPLIT = re.compile(r"[^a-z]+")
_CAMEL_BOUNDARY = re.compile(r"([a-z])([A-Z])")
_CLOSED_POSITION_FIELDS = (
    "conditionId", "asset", "outcome", "outcomeIndex", "title", "icon", "slug",
    "eventSlug", "realizedPnl", "avgPrice", "curPrice", "totalBought", "size",
    "timestamp", "endDate", "id",
)
TRADE_STYLE_SAMPLE = 400
TRADE_STYLE_MIN_FILLS = 12
TRADE_STYLE_MAJORITY = 0.60
FINGERPRINT_TRADE_SAMPLE = 5000
# /closed-positions clamps offsets here: later offsets repeat the same page.
CLOSED_OFFSET_CAP = 100_000
# Pages are 50 rows; stepping 45 overlaps 5 rows so positions that close while
# concurrent pages are in flight (shifting older rows deeper) are not skipped.
CLOSED_PAGE_STRIDE = 45
# Enough requests in flight to keep the global ~14 req/s pacer busy at
# ~0.5s latency; 16 concurrent requests start returning 429s upstream.
CLOSED_PAGE_WORKERS = 8
# Provisional stats during a cold sync: first after this many rows, then at
# least every PARTIAL_MAX_GAP_SECONDS while paging continues.
PARTIAL_FIRST_ROWS = 500
PARTIAL_MAX_GAP_SECONDS = 20
# Rebates/rewards are separate USDC payouts, never part of position PnL.
INCOME_ACTIVITY_TYPES = ("MAKER_REBATE", "TAKER_REBATE", "REWARD")
PNL_BREAKDOWN_DAYS = 90
_UPDOWN_SLUG = re.compile(r"^([a-z0-9]+)-updown-(5|15)m-(\d+)$")
_ASSET_ORDER = ("btc", "eth", "sol", "xrp", "bnb", "doge", "hype")
# Crypto markets use two slug styles: tickers ('btc-updown-5m-<start>', also 15m
# and 4h) and coin names ('bitcoin-up-or-down-september-30-2026-7pm-et' hourly,
# 'bitcoin-up-or-down-on-september-30-2026' daily, plus price strikes such as
# 'bitcoin-above-90k-on-…' and 'will-the-price-of-bitcoin-be-between-…').
_TICKER_MARKET = re.compile(r"^([a-z0-9]+)-updown-((\d+)([mh]))-(\d+)$")
_NAMED_MARKET = re.compile(r"^(?:will-the-price-of-)?([a-z]+)-(up-or-down-on-|up-or-down-|above-|below-|be-between-)")
_HOURLY_SUFFIX = re.compile(r"-\d{1,2}(?:am|pm)-et$")
_COIN_TICKERS = {"bitcoin": "btc", "ethereum": "eth", "solana": "sol", "xrp": "xrp",
                 "bnb": "bnb", "dogecoin": "doge", "hyperliquid": "hype"}
_KIND_ORDER = ("5m", "15m", "1h", "4h", "daily", "strike")
_HOURLY_MARKET = re.compile(r"-up-or-down-([a-z]+)-(\d{1,2})-(\d{4})-(\d{1,2})(am|pm)-et$")
_MONTHS = {name: i for i, name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"), start=1)}
_ET = ZoneInfo("America/New_York")
_ENTRY_BUCKETS = (
    ("beforeOpen", "Before open"),
    ("first15s", "0–15s"),
    ("firstMinute", "15–60s"),
    ("toMid", "1m to mid"),
    ("late", "Late window"),
    ("afterClose", "After close"),
)
_PRICE_BUCKETS = (
    (0.10, "0–10¢"), (0.20, "10–20¢"), (0.30, "20–30¢"), (0.40, "30–40¢"),
    (0.50, "40–50¢"), (0.60, "50–60¢"), (0.70, "60–70¢"), (0.80, "70–80¢"),
    (0.90, "80–90¢"), (1.01, "90–100¢"),
)


def _trade_notional(trade: Dict[str, Any]) -> float:
    try:
        usdc = float(trade.get("usdcSize") or 0)
    except (TypeError, ValueError):
        usdc = 0.0
    if usdc > 0:
        return usdc
    try:
        return float(trade.get("size") or 0) * float(trade.get("price") or 0)
    except (TypeError, ValueError):
        return 0.0


def _compact_closed_position(position: Dict[str, Any]) -> Dict[str, Any]:
    return {key: position[key] for key in _CLOSED_POSITION_FIELDS if key in position and position[key] is not None}


def _sample_cumulative_pnls(points: List[Dict[str, Any]], max_points: int = 500) -> List[Dict[str, Any]]:
    """Keep endpoints and bucket extrema so huge wallets do not ship 10k+ chart points."""
    if len(points) <= max_points:
        return points
    if max_points < 4:
        raise ValueError("Chart sampling requires at least four points")
    buckets = (max_points - 2) // 2
    sampled = [points[0]]
    span = len(points) - 2
    for bucket in range(buckets):
        start = 1 + bucket * span // buckets
        end = 1 + (bucket + 1) * span // buckets
        low = high = start
        for index in range(start + 1, end):
            pnl = float(points[index].get("pnl", 0) or 0)
            if pnl < float(points[low].get("pnl", 0) or 0):
                low = index
            if pnl > float(points[high].get("pnl", 0) or 0):
                high = index
        sampled.append(points[min(low, high)])
        if low != high:
            sampled.append(points[max(low, high)])
    sampled.append(points[-1])
    return sampled


def _client_stats(stats: Dict[str, Any]) -> Dict[str, Any]:
    """Shrink saved stats for /stats. Market PnLs ship as [closedAtMs, pnl] pairs:
    the page only needs those two numbers, and the per-market objects were >4 MB
    on a 35k-market wallet."""
    stats = dict(stats)
    stats["marketPnls"] = [[p["closedAt"], p["realizedPnl"]] for p in stats.get("marketPnls") or []]
    stats["cumulativePnls"] = _sample_cumulative_pnls(stats.get("cumulativePnls") or [])
    return stats


def _cache_get(key: str) -> Optional[Any]:
    with _cache_lock:
        entry = _ttl_cache.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if time.monotonic() > expires_at:
            del _ttl_cache[key]
            return None
        return value


def _cache_set(key: str, value: Any) -> None:
    with _cache_lock:
        now = time.monotonic()
        for expired in [k for k, (_, expiry) in _ttl_cache.items() if expiry <= now]:
            del _ttl_cache[expired]
        # Bound memory even when many different wallets are visited.
        if len(_ttl_cache) >= 512:
            del _ttl_cache[next(iter(_ttl_cache))]
        _ttl_cache[key] = (value, now + _CACHE_TTL_SECONDS)


def _parse_updown_slug(slug: str) -> Optional[Dict[str, Any]]:
    """Any '<asset>-updown-<5|15>m-<start>' market (BTC, ETH, SOL, XRP, BNB, ...)."""
    match = _UPDOWN_SLUG.fullmatch((slug or "").strip().lower())
    if not match:
        return None
    return {"asset": match[1], "minutes": int(match[2]), "start_s": int(match[3])}


def _market_series(slug: str) -> str:
    """'<ticker>-<kind>' for crypto markets (kind 5m, 15m, 1h, 4h, daily or strike), else 'other'."""
    slug = (slug or "").strip().lower()
    match = _TICKER_MARKET.fullmatch(slug)
    if match:
        return f"{match[1]}-{match[2]}"
    match = _NAMED_MARKET.match(slug)
    ticker = _COIN_TICKERS.get(match[1]) if match else None
    if ticker is None:
        return "other"
    if match[2] == "up-or-down-on-":
        return f"{ticker}-daily"
    if match[2] == "up-or-down-":
        return f"{ticker}-1h" if _HOURLY_SUFFIX.search(slug) else "other"
    return f"{ticker}-strike"


def _market_end_ms(slug: str) -> int:
    """When an up/down market ends, read from its slug; 0 when the slug does not say."""
    slug = (slug or "").strip().lower()
    match = _TICKER_MARKET.fullmatch(slug)
    if match:
        return (int(match[5]) + int(match[3]) * (60 if match[4] == "m" else 3600)) * 1000
    match = _HOURLY_MARKET.search(slug)
    if match and match[1] in _MONTHS:
        hour = int(match[4]) % 12 + (12 if match[5] == "pm" else 0)
        try:
            start = datetime(int(match[3]), _MONTHS[match[1]], int(match[2]), hour, tzinfo=_ET)
        except ValueError:
            return 0
        return int((start + timedelta(hours=1)).timestamp() * 1000)
    return 0


def _series_label(series: str) -> str:
    if series == "other":
        return "Other"
    asset, _, frame = series.partition("-")
    return f"{asset.upper()} {frame}"


def _series_asset(series: str) -> str:
    return "Other" if series == "other" else series.partition("-")[0].upper()


def _series_kind(series: str) -> str:
    return "Other" if series == "other" else series.partition("-")[2]


def _series_sort_key(series: str):
    if series == "other":
        return (99, 99, "")
    asset, _, frame = series.partition("-")
    rank = _ASSET_ORDER.index(asset) if asset in _ASSET_ORDER else len(_ASSET_ORDER)
    kind = _KIND_ORDER.index(frame) if frame in _KIND_ORDER else len(_KIND_ORDER)
    return (kind, rank, asset)


def _price_bucket(price: float) -> str:
    for edge, label in _PRICE_BUCKETS:
        if price < edge:
            return label
    return _PRICE_BUCKETS[-1][1]


def _entry_bucket(delta_s: int, duration_s: int) -> str:
    if delta_s < 0:
        return "beforeOpen"
    if delta_s <= 15:
        return "first15s"
    if delta_s <= 60:
        return "firstMinute"
    if duration_s > 0 and delta_s <= duration_s * 0.5:
        return "toMid"
    if duration_s > 0 and delta_s <= duration_s:
        return "late"
    return "afterClose"


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2


def _percentile(values: List[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return float(ordered[index])


def _as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_bot_like_name(name: str) -> bool:
    words = _CAMEL_BOUNDARY.sub(r"\1 \2", str(name or "")).lower()
    return any(token in _BOT_NAME_TOKENS for token in _BOT_NAME_SPLIT.split(words))


def _is_potential_bot(vol: float, pnl: float, user_name: str, period: str) -> bool:
    """Heuristic for automated flow: lots of notional vs little net PnL, or a bot-like name.

    The public leaderboard does not expose trade counts, so turnover (volume / |PnL|)
    stands in for an abnormal number of round-trips.
    """
    if _is_bot_like_name(user_name):
        return True
    floor = PERIOD_BOT_VOLUME_FLOOR.get(period, PERIOD_BOT_VOLUME_FLOOR["DAY"])
    return vol >= floor and vol / max(abs(pnl), 1.0) >= BOT_TURNOVER_MIN


def _trade_minutes_per_day(fills: List[Dict[str, Any]]) -> float:
    minutes = {int(to_epoch_ms(fill.get("timestamp")) // 60_000) for fill in fills if isinstance(fill, dict)}
    minutes.discard(0)
    if len(minutes) < BOT_MIN_TRADE_MINUTES:
        return 0.0
    return len(minutes) / ((max(minutes) - min(minutes) + 1) / 1440)



_SIZE_BUCKETS = ((10, "<$10"), (50, "$10–50"), (200, "$50–200"), (1000, "$200–1k"), (float("inf"), "$1k+"))
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# One row for markets whose legs can't be scored on their own (see compute_performance).
_SPLIT_LABEL = "Merged/sold"


def _held_to_resolution(pnl: float, bought: float, price: float, cur_price: float) -> bool:
    """True when a leg's PnL is exactly its resolution payout less its cost: no sells or merges."""
    if 0.01 < cur_price < 0.99:
        return False
    expected = bought * ((1.0 if cur_price >= 0.99 else 0.0) - price)
    return abs(pnl - expected) <= max(0.05, 0.005 * bought * price)


def _side_label(outcome: str) -> str:
    if outcome in {"up", "yes"}:
        return "Up / Yes"
    if outcome in {"down", "no"}:
        return "Down / No"
    return "Other outcome"


def _size_bucket(cost: float) -> str:
    for edge, label in _SIZE_BUCKETS:
        if cost < edge:
            return label
    return _SIZE_BUCKETS[-1][1]


def _group_rows(rows: List[Dict[str, Any]], order: List[str]) -> List[Dict[str, Any]]:
    """rows carry key/pnl/cost; returns per-key trades, win rate, pnl and ROI."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(row["key"], []).append(row)
    keys = [k for k in order if k in groups] + [k for k in groups if k not in order]
    out = []
    for key in keys:
        items = groups[key]
        pnl = sum(i["pnl"] for i in items)
        cost = sum(i["cost"] for i in items)
        out.append({
            "label": key,
            "trades": len(items),
            "volume": round(cost, 2),
            "winRate": round(sum(1 for i in items if i["pnl"] > 0) / len(items), 4),
            "pnl": round(pnl, 2),
            "roi": round(pnl / cost, 4) if cost > 0 else None,
        })
    return out


def compute_performance(closed: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Outcome-side analytics from closed legs: where PnL comes from, and how it is risked."""
    legs = []
    markets: Dict[str, Dict[str, Any]] = {}
    for position in closed:
        pnl = _as_float(position.get("realizedPnl"))
        price = _as_float(position.get("avgPrice"))
        bought = _as_float(position.get("totalBought"))
        stamp = normalize_timestamp_ms(position.get("timestamp"))
        key = str(position.get("conditionId") or position.get("slug") or position.get("id") or "")
        legs.append({"market": key, "token": str(position.get("asset") or position.get("outcome") or ""),
                     "pnl": pnl, "price": price, "cost": bought * price, "ts": stamp,
                     "outcome": str(position.get("outcome") or "").strip().casefold(),
                     "series": _market_series(str(position.get("slug") or "")),
                     "held": _held_to_resolution(pnl, bought, price, _as_float(position.get("curPrice")))})
    if not legs:
        return {"sample": {"legs": 0, "markets": 0}}
    markets = {}
    for l in legs:
        m = markets.setdefault(l["market"], {"pnl": 0.0, "cost": 0.0, "ts": 0, "series": l["series"],
                                             "tokens": set(), "held": True})
        m["pnl"] += l["pnl"]
        m["cost"] += l["cost"]
        m["ts"] = max(m["ts"], l["ts"])
        m["tokens"].add(l["token"])
        m["held"] = m["held"] and l["held"]

    ordered = sorted(markets.values(), key=lambda m: m["ts"])
    pnls = [m["pnl"] for m in ordered]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    total = sum(pnls)
    total_cost = sum(m["cost"] for m in ordered)

    peak = equity = max_dd = 0.0
    for x in pnls:
        equity += x
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    longest_win = longest_loss = run = 0
    prev = 0
    for x in pnls:
        sign = 1 if x > 0 else -1 if x < 0 else 0
        run = run + 1 if sign and sign == prev else (1 if sign else 0)
        prev = sign
        if sign > 0:
            longest_win = max(longest_win, run)
        elif sign < 0:
            longest_loss = max(longest_loss, run)
    current = {"type": "win" if prev > 0 else "loss" if prev < 0 else "none", "length": run}

    # Concentration of winnings, not of net profit: a low-margin wallet's wins and
    # losses nearly cancel, so any top slice of markets is many times its net profit.
    win_ranked = sorted(wins, reverse=True)
    top_wins = sum(win_ranked[:max(1, len(win_ranked) // 10)])
    mean = total / len(pnls)
    variance = sum((x - mean) ** 2 for x in pnls) / len(pnls)
    std = variance ** 0.5

    # Sizing discipline: does stake change after a loss (tilt / martingale)?
    after_loss: List[float] = []
    after_win: List[float] = []
    for previous, current_m in zip(ordered, ordered[1:]):
        if previous["pnl"] < 0:
            after_loss.append(current_m["cost"])
        elif previous["pnl"] > 0:
            after_win.append(current_m["cost"])
    avg_stake = total_cost / len(ordered)

    def _avg(values: List[float]) -> Optional[float]:
        return round(sum(values) / len(values), 2) if values else None

    # A leg's PnL is its own when its market was one-sided or every leg was held to
    # resolution. When both sides were merged (or sold) early, Polymarket splits the
    # pair's PnL between the legs arbitrarily, so those markets get one row instead.
    split = {key for key, m in markets.items() if len(m["tokens"]) > 1 and not m["held"]}
    own_legs = [l for l in legs if l["market"] not in split]
    split_rows = [{"key": _SPLIT_LABEL, "pnl": markets[k]["pnl"], "cost": markets[k]["cost"]} for k in split]
    price_rows = [{"key": _price_bucket(l["price"]), "pnl": l["pnl"], "cost": l["cost"]} for l in own_legs] + split_rows
    side_rows = [{"key": _side_label(l["outcome"]), "pnl": l["pnl"], "cost": l["cost"]} for l in own_legs] + split_rows
    # Asset, series, timeframe, stake and close time describe the market, so these
    # rows count markets: an Up/Down pair is one trade.
    size_rows = [{"key": _size_bucket(m["cost"]), "pnl": m["pnl"], "cost": m["cost"]} for m in ordered]
    series_rows = [{"key": _series_label(m["series"]), "pnl": m["pnl"], "cost": m["cost"]} for m in ordered]
    asset_rows = [{"key": _series_asset(m["series"]), "pnl": m["pnl"], "cost": m["cost"]} for m in ordered]
    frame_rows = [{"key": _series_kind(m["series"]), "pnl": m["pnl"], "cost": m["cost"]} for m in ordered]
    series_order = [_series_label(k) for k in sorted({m["series"] for m in ordered}, key=_series_sort_key)]
    dated = [m for m in ordered if m["ts"] > 0]
    hour_rows = [{"key": f"{datetime.fromtimestamp(m['ts'] / 1000, timezone.utc).hour:02d}", "pnl": m["pnl"], "cost": m["cost"]} for m in dated]
    day_rows = [{"key": _WEEKDAYS[datetime.fromtimestamp(m["ts"] / 1000, timezone.utc).weekday()], "pnl": m["pnl"], "cost": m["cost"]} for m in dated]

    stamps = [m["ts"] for m in dated]
    span_days = (max(stamps) - min(stamps)) / _DAY_MS if stamps else 0
    return {
        "sample": {"legs": len(legs), "markets": len(ordered), "spanDays": round(span_days, 1)},
        "summary": {
            "totalPnl": round(total, 2),
            "roi": round(total / total_cost, 4) if total_cost > 0 else None,
            "profitFactor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
            "payoffRatio": round((gross_win / len(wins)) / (gross_loss / len(losses)), 3) if wins and losses else None,
            "expectancy": round(mean, 2),
            "medianPnl": round(_median(pnls) or 0, 2),
            "avgStake": round(avg_stake, 2),
            "marketsPerDay": round(len(ordered) / span_days, 1) if span_days >= 1 else None,
            "pnlPerMarketStd": round(std, 2),
            "sharpeLike": round(mean / std, 3) if std > 0 else None,
        },
        "risk": {
            "maxDrawdown": round(max_dd, 2),
            "drawdownVsProfit": round(max_dd / total, 3) if total > 0 else None,
            "longestWinStreak": longest_win,
            "longestLossStreak": longest_loss,
            "currentStreak": current,
            "topWinShare": round(top_wins / gross_win, 3) if gross_win > 0 else None,
            "worstLoss": round(min(pnls), 2),
            "bestWin": round(max(pnls), 2),
        },
        "sizing": {
            "afterLoss": _avg(after_loss),
            "afterWin": _avg(after_win),
            "afterLossRatio": round((sum(after_loss) / len(after_loss)) / (sum(after_win) / len(after_win)), 3)
            if after_loss and after_win and sum(after_win) > 0 else None,
        },
        "byPrice": _group_rows(price_rows, [label for _, label in _PRICE_BUCKETS] + [_SPLIT_LABEL]),
        "bySize": _group_rows(size_rows, [label for _, label in _SIZE_BUCKETS]),
        "bySeries": _group_rows(series_rows, series_order),
        "byAsset": _group_rows(asset_rows, [a.upper() for a in _ASSET_ORDER] + ["Other"]),
        "byTimeframe": _group_rows(frame_rows, [*_KIND_ORDER, "Other"]),
        "bySide": _group_rows(side_rows, ["Up / Yes", "Down / No", "Other outcome", _SPLIT_LABEL]),
        "byHour": _group_rows(hour_rows, [f"{h:02d}" for h in range(24)]),
        "byWeekday": _group_rows(day_rows, list(_WEEKDAYS)),
    }


# Market category and fee rate by condition id, for the taker rebate wV (they do not change).
_taker_rebate_terms: Dict[str, Dict[str, Any]] = {}


def _cached_load(key, loader):
    """Share the result (or error) of one in-flight fetch across callers."""
    with _cache_lock:
        entry = _ttl_cache.get(key)
        if entry and entry[1] > time.monotonic():
            return entry[0]
        future = _inflight.get(key)
        owner = future is None
        if owner:
            future = _inflight[key] = Future()
    if not owner:
        return future.result()
    try:
        result = loader()
        _cache_set(key, result)
        future.set_result(result)
        return result
    except BaseException as error:
        future.set_exception(error)
        raise
    finally:
        with _cache_lock:
            _inflight.pop(key, None)


class TraderService:
    """Service for handling trader-related business logic."""

    def __init__(self, polymarket_api: Optional[PolymarketAPIService] = None):
        self.polymarket = polymarket_api or PolymarketAPIService()

    _normalize_timestamp_ms = staticmethod(normalize_timestamp_ms)

    @staticmethod
    def _position_identity(position: Dict[str, Any]) -> Optional[tuple[str, str, str]]:
        """Return a stable identity for one outcome position.

        The Data API represents a position by condition and outcome token. The
        asset is the strongest identifier; outcomeIndex is a fallback for
        older responses that omitted the asset field.
        """
        condition_id = str(position.get("conditionId") or "").lower()
        asset = str(position.get("asset") or "")
        if condition_id and asset:
            return "asset", condition_id, asset

        outcome_index = position.get("outcomeIndex")
        if condition_id and outcome_index is not None:
            return "outcome", condition_id, str(outcome_index)
        return None

    def _is_resolved_loser(self, position: Dict[str, Any], now_ms: int) -> bool:
        return ((position.get("curPrice") or 0) < 0.01
                and 0 < self._normalize_timestamp_ms(position.get("endDate")) < now_ms)

    def resolved_open_losers(
        self, open_positions: List[Dict[str, Any]], closed_positions: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Resolved losing tokens that /positions still lists, shaped like closed rows.

        Losers pay nothing on redeem, so wallets often never redeem them and
        /closed-positions never sees them. Every closed-history view must add
        these or it only counts the winners.
        """
        now_ms = int(datetime.now().timestamp() * 1000)
        closing_positions = [{
                "conditionId": p.get("conditionId"),
                "asset": p.get("asset"),
                "outcomeIndex": p.get("outcomeIndex"),
                "outcome": p.get("outcome"),
                "title": p.get("title", "Unknown Market"),
                "icon": p.get("icon"),
                "slug": p.get("slug"),
                "curPrice": p.get("curPrice"),
                # For a resolved position retained by /positions, cashPnl is
                # the mark-to-market component and realizedPnl contains prior
                # reductions. Together they represent the position's total PnL.
                "realizedPnl": (p.get("cashPnl", 0) or 0) + (p.get("realizedPnl", 0) or 0),
                # /positions only has the end date; the slug gives the exact end, so
                # these losers don't all land at midnight in time-based views.
                "timestamp": _market_end_ms(p.get("slug")) or p.get("endDate"),
                # size is only what is still held; merges and sells reduce it.
                "totalBought": p.get("totalBought") or p.get("size", 0),
                "avgPrice": p.get("avgPrice", 0),

        } for p in open_positions if self._is_resolved_loser(p, now_ms)]

        # The current-positions endpoint may retain redeemable positions after
        # resolution while the closed-positions endpoint already includes them.
        # Keep the synthetic fallback only when that exact token is not already
        # present in the closed response.
        closed_position_keys = {
            identity
            for p in closed_positions
            if (identity := self._position_identity(p)) is not None
        }
        return [
            p for p in closing_positions
            if self._position_identity(p) not in closed_position_keys
        ]

    def open_positions_pnl(
        self, open_positions: List[Dict[str, Any]], closed_positions: List[Dict[str, Any]]
    ) -> float:
        """PnL of positions still held (marked plus any partial realization).

        Excludes resolved losers and tokens already in the closed history, which
        the closed views count, so closed + this = trading PnL.
        """
        now_ms = int(datetime.now().timestamp() * 1000)
        closed_keys = {key for p in closed_positions if (key := self._position_identity(p)) is not None}
        return sum(
            _as_float(p.get("cashPnl")) + _as_float(p.get("realizedPnl"))
            for p in open_positions
            if not self._is_resolved_loser(p, now_ms) and self._position_identity(p) not in closed_keys
        )

    def calculate_trader_stats(
        self, open_positions: List[Dict[str, Any]], closed_positions: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Aggregate performance metrics from open and closed Polymarket positions."""
        # Total current market value of all open positions
        total_value = sum(p.get("currentValue", 0) for p in open_positions)
        closing_positions = self.resolved_open_losers(open_positions, closed_positions)

        # Protect the aggregate even when callers provide raw API pages rather
        # than the paginated client helper. The endpoint is one row per token;
        # counting a repeated row would inflate realized PnL.
        unique_closed_positions = []
        seen_closed_positions = set()
        for position in closed_positions:
            identity = self._position_identity(position)
            if identity is not None and identity in seen_closed_positions:
                continue
            if identity is not None:
                seen_closed_positions.add(identity)
            unique_closed_positions.append(position)
        closed_positions = unique_closed_positions

        # Market buckets are sorted once below; input ordering is irrelevant.
        merged_closed_positions = [*closed_positions, *closing_positions]

        market_pnls: Dict[str, Dict[str, Any]] = {}
        position_closes: List[tuple[int, float]] = []
        avg_price = 0.0
        weighted_avg_price = 0.0
        total_bought = 0.0
        priced_position_count = 0

        for p in merged_closed_positions:
            pnl = float(p.get("realizedPnl", 0) or 0)
            condition_id = p.get("conditionId")
            closed_at = (
                p.get("timestamp")
                or p.get("closedAt")
                or p.get("endDate")
                or p.get("updatedAt")
                or p.get("createdAt")
            )
            normalized_closed_at = self._normalize_timestamp_ms(closed_at)

            avg_price_value = float(p.get("avgPrice", 0) or 0)
            total_bought_value = float(p.get("totalBought", 0) or 0)

            avg_price += avg_price_value
            weighted_avg_price += avg_price_value * total_bought_value
            total_bought += total_bought_value
            priced_position_count += 1
            position_closes.append((normalized_closed_at, pnl))

            if condition_id:
                if condition_id not in market_pnls:
                    market_pnls[condition_id] = {
                        "conditionId": condition_id,
                        "title": p.get("title", "Unknown Market"),
                        "icon": p.get("icon"),
                        "slug": p.get("slug"),
                        "realizedPnl": 0.0,
                        "cost": 0.0,
                        "closedAt": normalized_closed_at,
                    }

                market_pnls[condition_id]["realizedPnl"] += pnl
                market_pnls[condition_id]["cost"] += avg_price_value * total_bought_value
                market_pnls[condition_id]["closedAt"] = max(
                    market_pnls[condition_id]["closedAt"],
                    normalized_closed_at,
                )

        wins_count = 0
        losses_count = 0
        wins_sum = 0.0
        losses_sum = 0.0
        biggest_win = 0.0
        biggest_loss = 0.0
        market_pnl_list = []

        # Prediction stats stay market-level. The fallback chart is token-level so
        # a YES close in January and a NO close in March are two steps, not one
        # lump on the later date.
        for market_data in sorted(market_pnls.values(), key=lambda item: item["closedAt"]):
            raw_market_pnl = float(market_data["realizedPnl"])
            market_pnl = round(raw_market_pnl, 2)
            market_pnl_list.append({
                "conditionId": market_data["conditionId"],
                "title": market_data["title"],
                "icon": market_data["icon"],
                "slug": market_data["slug"],
                "realizedPnl": market_pnl,
                "closedAt": market_data["closedAt"],
            })

            if raw_market_pnl > 0:
                wins_count += 1
                wins_sum += raw_market_pnl
                if raw_market_pnl > biggest_win:
                    biggest_win = raw_market_pnl
            elif raw_market_pnl < 0:
                losses_count += 1
                losses_sum += raw_market_pnl
                if raw_market_pnl < biggest_loss:
                    biggest_loss = raw_market_pnl

        cumulative_pnls = []
        running_pnl = 0.0
        for closed_at, pnl in sorted(position_closes, key=lambda item: item[0]):
            running_pnl += pnl
            rounded = round(running_pnl, 2)
            if cumulative_pnls and cumulative_pnls[-1]["date"] == closed_at:
                cumulative_pnls[-1]["pnl"] = rounded
            else:
                cumulative_pnls.append({
                    "pnl": rounded,
                    "date": closed_at,
                })

        # Same test as the bots: one return per settled market (PnL per $ spent
        # in it), t = mean / (sd / sqrt(N)), null hypothesis of zero edge.
        market_returns = [m["realizedPnl"] / m["cost"] for m in market_pnls.values() if m["cost"] > 0]
        t_stat = None
        if len(market_returns) >= 2:
            sd = statistics.stdev(market_returns)
            if sd > 0:
                t_stat = statistics.fmean(market_returns) / (sd / math.sqrt(len(market_returns)))

        avg_win = wins_sum / wins_count if wins_count else 0
        avg_loss = losses_sum / losses_count if losses_count else 0

        prediction_keys = set()
        for position in [*open_positions, *closed_positions]:
            prediction_keys.add(
                position.get("conditionId")
                or position.get("asset")
                or f"position:{id(position)}"
            )
        total_predictions = len(prediction_keys)

        avg_entry_price_per_market = (
            avg_price / priced_position_count if priced_position_count else 0
        )
        weighted_avg_entry_price = weighted_avg_price / total_bought if total_bought else 0

        total_decided = wins_count + losses_count
        win_rate = (wins_count / total_decided * 100) if total_decided else 0
        return {
            "positionsValue": total_value,
            "biggestWin": biggest_win,
            "avgWin": avg_win,
            "avgLoss": avg_loss,
            "totalPredictions": total_predictions,
            "winRate": win_rate,
            "realizedPnl": wins_sum + losses_sum,
            "cumulativePnls": cumulative_pnls,
            "marketPnls": market_pnl_list,
            "tStat": round(t_stat, 2) if t_stat is not None else None,
            "tStatMarkets": len(market_returns),
            "returnPerDollar": round(statistics.fmean(market_returns), 4) if market_returns else None,
            "avgEntryPrice": avg_entry_price_per_market,
            "weightedAvgEntryPrice": weighted_avg_entry_price,
        }

    @staticmethod
    def _extract_wallet_address(
        trader_identifier: str,
        user_info: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        """Resolve a wallet address from trader metadata when the route used a username."""
        if trader_identifier and trader_identifier.startswith("0x"):
            return trader_identifier

        if not user_info:
            return None

        for field in ("proxyWallet", "walletAddress", "wallet", "address"):
            value = user_info.get(field)
            if isinstance(value, str) and value.startswith("0x"):
                return value

        return None

    def calculate_orderbook_pnl(self, position: dict) -> dict:
        """Calculate PnL based on current orderbook depth."""
        orderbook = self.polymarket.get_order_book(position["asset"])
        return self._calculate_orderbook_pnl_from_data(position, orderbook)

    def _calculate_orderbook_pnl_from_data(self, position: dict, orderbook: dict) -> dict:
        """Calculate PnL from pre-fetched orderbook data."""
        bids = sorted(orderbook.get("bids", []), key=lambda x: Decimal(x["price"]), reverse=True)

        shares_to_sell = Decimal(str(position.get("size", 0)))
        entry_price = Decimal(str(position.get("avgPrice", 0)))
        total_value = Decimal("0")
        total_filled = Decimal("0")

        for bid in bids:
            if shares_to_sell <= 0:
                break
            bid_price = Decimal(bid["price"])
            bid_size = Decimal(bid["size"])
            traded_size = min(bid_size, shares_to_sell)
            total_value += bid_price * traded_size
            total_filled += traded_size
            shares_to_sell -= traded_size

        position_size = Decimal(str(position.get("size", 0)))
        mark_price = Decimal(str(position.get("curPrice") or entry_price))
        # Mark any depth that cannot be immediately sold at the current price;
        # this avoids treating a partial fill as if the whole position filled.
        liquidation_value = total_value + (shares_to_sell * mark_price)
        avg_exit_price = liquidation_value / position_size if position_size > 0 else entry_price
        exit_pnl = liquidation_value - (entry_price * position_size)

        return {
            "avg_exit_price": float(avg_exit_price),
            "entry_price": float(entry_price),
            "exit_pnl": float(exit_pnl),
        }

    def transform_position(
        self, 
        pos: Dict[str, Any], 
        trader_id: str, 
        is_closed: bool = False,
        orderbook_data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Transform raw position data into API response format.
        
        Args:
            pos: Position data dictionary
            trader_id: Trader wallet address
            is_closed: Whether this is a closed position
            orderbook_data: Pre-fetched orderbook data (optional, for active positions)
        """
        avg_price_cents = float(pos.get("avgPrice", 0)) * 100
        cur_price_cents = float(pos.get("curPrice", 0)) * 100

        if is_closed:
            size = float(pos.get("totalBought", 0))
            profit_loss = float(pos.get("realizedPnl", 0))
            initial_cost = size * float(pos.get("avgPrice", 0))
            profit_loss_percent = (profit_loss / initial_cost * 100) if initial_cost > 0 else 0.0
            # `value` is the USD stake. Cost plus PnL is the payout, not the bet.
            value = initial_cost
            status = "closed"
            exit_price_cents = cur_price_cents
        else:
            # For active positions, try to use orderbook data if available
            size = float(pos.get("size", 0))
            market_closed = pos.get("closed", False) or pos.get("marketClosed", False)
            
            if orderbook_data and not market_closed:
                try:
                    orderbook_pnl = self._calculate_orderbook_pnl_from_data(pos, orderbook_data)
                    exit_price = orderbook_pnl["avg_exit_price"]
                    entry_price = orderbook_pnl["entry_price"]
                    profit_loss = orderbook_pnl["exit_pnl"]
                    profit_loss_percent = ((exit_price - entry_price) / entry_price) * 100 if entry_price > 0 else 0.0
                    value = size * exit_price
                    exit_price_cents = exit_price * 100
                except Exception as e:
                    # Fallback to position data if orderbook calculation fails
                    profit_loss = float(pos.get("cashPnl", 0))
                    profit_loss_percent = float(pos.get("percentPnl", 0))
                    value = float(pos.get("currentValue", 0))
                    exit_price_cents = cur_price_cents
            else:
                # Use position data directly (faster, no API call needed)
                profit_loss = float(pos.get("cashPnl", 0))
                profit_loss_percent = float(pos.get("percentPnl", 0))
                value = float(pos.get("currentValue", 0))
                exit_price_cents = cur_price_cents

            status = "closed" if market_closed else "active"

        slug = pos.get("slug", "")
        if slug:
            market_url = f"https://polymarket.com/market/{slug}"
        else:
            market_url = "https://polymarket.com"

        outcome = pos.get("outcome", "Yes")
        condition_id = pos.get("conditionId", "")
        closed_at = (
            pos.get("timestamp")
            or pos.get("closedAt")
            or pos.get("endDate")
            or pos.get("updatedAt")
            or pos.get("createdAt")
        )

        return {
            "id": pos.get("id") or f"{trader_id}_{condition_id}_{pos.get('asset') or pos.get('outcomeIndex', outcome)}",
            "traderId": trader_id,
            "market": pos.get("title", "Unknown Market"),
            "slug": pos.get("slug") or None,
            "eventSlug": pos.get("eventSlug") or None,
            "thumbnail": pos.get("icon"),
            "conditionId": condition_id,
            "outcome": outcome,
            "shares": round(size, 2),
            "avgPrice": round(avg_price_cents, 2),
            "currentPrice": round(cur_price_cents, 2),
            "exitPrice": round(exit_price_cents, 2),
            "value": round(value, 2),
            "profitLoss": round(profit_loss, 2),
            "profitLossPercent": round(profit_loss_percent, 2),
            "status": status,
            "marketUrl": market_url,
            "closedAt": closed_at if status == "closed" else None,
        }

    def _fetch_open_positions(self, wallet_address: str) -> List[Dict[str, Any]]:
        return _cached_load(f"open_positions:{wallet_address.lower()}",
                            lambda: self.polymarket.get_all_positions(wallet_address, size_threshold=0))

    def _warm_open_positions(self, wallet_address: str) -> None:
        """Fetch open positions on a daemon thread; one fetch per wallet at a time."""
        key = f"open_positions:{wallet_address.lower()}"
        with _cache_lock:
            if key in _inflight:
                return
        def run():
            try:
                self._fetch_open_positions(wallet_address)
            except Exception as error:
                print(f"open positions warm-up failed for {wallet_address}: {error}", flush=True)
        threading.Thread(target=run, name=f"open-positions-{wallet_address[:8]}", daemon=True).start()

    def _fetch_closed_page(self, wallet, offset, direction="DESC"):
        def fetch():
            return self.polymarket.get_closed_positions(
                wallet, limit=50, offset=offset,
                sort_by="TIMESTAMP", sort_direction=direction, raise_on_error=True,
            )
        # Only share the first page with the cold closed-positions table. Caching
        # every offset for a 10k-row wallet evicts the 512-slot TTL cache and
        # forces a failed backfill to replay hundreds of API calls.
        if offset == 0 and direction == "DESC":
            return _cached_load(f"closed_page:{wallet.lower()}:0", fetch)
        return fetch()

    def _closed_pages(self, wallet, offset):
        """Yield (offset, page) newest-first, keeping several requests in flight.

        Pages are consumed in order, so callers can stop at any page; requests
        already sent are discarded. The global pacer still bounds the rate.
        """
        with ThreadPoolExecutor(CLOSED_PAGE_WORKERS, thread_name_prefix="closed-page") as pool:
            pending: deque = deque()
            try:
                while True:
                    while len(pending) < CLOSED_PAGE_WORKERS and offset <= CLOSED_OFFSET_CAP:
                        pending.append((offset, pool.submit(self._fetch_closed_page, wallet, offset)))
                        offset += CLOSED_PAGE_STRIDE
                    if not pending:
                        return
                    at, future = pending.popleft()
                    yield at, future.result()
            finally:
                for _, future in pending:
                    future.cancel()

    def _previous_closed(self, wallet, old, full):
        """Saved closed rows to reconcile against. Full reload is only for first backfill."""
        if not old:
            return []
        previous = snapshot_store.all_closed(wallet)
        if previous:
            return previous
        return old.get("closed") or []

    def _sync_history(self, wallet, old, full, progress, publish=None):
        previous = self._previous_closed(wallet, old, full)
        # Re-read a seven-day overlap to reconcile edited/reopened recent tokens.
        cutoff = max((self._normalize_timestamp_ms(p.get("timestamp")) for p in previous), default=0) - 7 * 86400000
        rows, seen, offset = [], set(), 0
        capped = False
        # A cold sync of a large wallet pages for minutes. Publish provisional
        # stats from the newest rows as they arrive, so the page has numbers in
        # seconds; each publish needs ~1.5x the rows of the last one.
        next_publish, last_publish = PARTIAL_FIRST_ROWS, time.monotonic()
        if not old and publish:
            self._warm_open_positions(wallet)
        if not old:
            for position in snapshot_store.all_closed(wallet):
                key = self._position_identity(position)
                if key is None or key in seen:
                    continue
                rows.append(position)
                seen.add(key)
            if rows:
                offset = snapshot_store.resume_offset(wallet)
                if offset < len(rows):
                    offset = len(rows)
                # A resume past the cap has nothing left to page newest-first,
                # but the oldest rows still need the backfill.
                capped = offset + CLOSED_PAGE_STRIDE > CLOSED_OFFSET_CAP
        for offset, page in self._closed_pages(wallet, offset):
            if not page:
                break
            added = 0
            new_rows = []
            for position in page:
                key = self._position_identity(position)
                if key is None:
                    raise ValueError("Closed position has no stable identity")
                if key not in seen:
                    compact = _compact_closed_position(position)
                    rows.append(compact)
                    new_rows.append(compact)
                    seen.add(key)
                    added += 1
            if not old and new_rows:
                snapshot_store.upsert_closed(wallet, new_rows)
            progress(offset + len(page))
            if not old and publish and (len(rows) >= next_publish or
                                        (rows and time.monotonic() - last_publish >= PARTIAL_MAX_GAP_SECONDS)):
                # Never wait on open positions here: a slow fetch would stall paging.
                opened = _cache_get(f"open_positions:{wallet.lower()}") or []
                publish(_client_stats(self.calculate_trader_stats(opened, rows)))
                next_publish, last_publish = int(len(rows) * 1.5), time.monotonic()
            if not added and not rows:
                raise ValueError("Closed-position pagination did not advance")
            # A page of only known rows is not the end of history: positions
            # closed since a resumed sync started push older rows to deeper
            # offsets, so a resume can land on rows it already has. Keep paging
            # until upstream returns an empty page or the offset cap.
            # Descending timestamp order is requested above. Only stop after a
            # complete page older than the overlap; equal timestamps stay included.
            if previous and all(0 < self._normalize_timestamp_ms(p.get("timestamp")) < cutoff for p in page):
                break
            if offset + CLOSED_PAGE_STRIDE > CLOSED_OFFSET_CAP:
                capped = True
                break
        # Replace the overlap, including deletions; keep only older untouched rows.
        if previous:
            rows.extend(p for p in previous
                        if self._normalize_timestamp_ms(p.get("timestamp")) < cutoff
                        and self._position_identity(p) not in seen)
        history = ((old or {}).get("stats") or {}).get("history")
        # Snapshots saved before the oldest-first backfill existed still need one.
        if capped or (history is None and len(previous) >= CLOSED_OFFSET_CAP):
            history = self._backfill_oldest(wallet, rows, progress)
        progress(len(rows))
        opened = self._fetch_open_positions(wallet)
        stats = self.calculate_trader_stats(opened, rows)
        stats["history"] = history or {"capped": False, "gap": None}
        return {"closed": rows, "stats": stats}

    def _backfill_oldest(self, wallet, rows, progress):
        """Newest-first paging stops at the offset cap; reach the oldest rows from the other end.

        Appends to ``rows`` in place. Returns the unreachable time range when
        both directions hit the cap before meeting.
        """
        newer = {self._position_identity(p) for p in rows}
        known = set(newer)
        newer_start = min((ts for p in rows if (ts := self._normalize_timestamp_ms(p.get("timestamp"))) > 0), default=0)
        added_ts, offset = [], 0
        while offset <= CLOSED_OFFSET_CAP:
            page = self._fetch_closed_page(wallet, offset, "ASC")
            if not page:
                return {"capped": True, "gap": None}
            met = False
            for position in page:
                key = self._position_identity(position)
                if key is None:
                    raise ValueError("Closed position has no stable identity")
                if key in newer:
                    met = True
                if key in known:
                    continue
                known.add(key)
                rows.append(_compact_closed_position(position))
                added_ts.append(self._normalize_timestamp_ms(position.get("timestamp")))
            progress(len(rows))
            if met:
                return {"capped": True, "gap": None}
            offset += len(page)
        return {"capped": True, "gap": {"from": max(added_ts, default=0), "to": newer_start}}

    def _ensure_snapshot(self, wallet):
        wallet = wallet.lower()
        snapshot_store.start(wallet, lambda old, full, progress, publish:
                             self._sync_history(wallet, old, full, progress, publish))
        return wallet

    def get_trader_stats_snapshot(self, wallet, version=None):
        wallet = self._ensure_snapshot(wallet)
        state = snapshot_store.status(wallet)
        state["pending"] = state["updatedAt"] is None
        if state["updatedAt"] is not None and str(state["updatedAt"]) != version:
            snapshot = snapshot_store.read(wallet)
            state["updatedAt"] = snapshot["updatedAt"]
            state["stats"] = _client_stats(snapshot["data"]["stats"])
        elif state["pending"]:
            partial = snapshot_store.read_partial(wallet)
            if partial:
                state["stats"] = partial
                state["partial"] = True
        return state

    def _user_pnl_points(self, wallet: str, interval: str, fidelity: str) -> List[Dict[str, Any]]:
        return _cached_load(
            f"user_pnl:{wallet}:{interval}:{fidelity}",
            lambda: self.polymarket.get_user_pnl(wallet, interval=interval, fidelity=fidelity),
        )

    def _all_time_pnl(self, wallet: str) -> Optional[Dict[str, Any]]:
        """Polymarket's all-time PnL breakdown (user-stats), or None if unavailable."""
        try:
            stats = _cached_load(f"user_stats:{wallet}", lambda: self.polymarket.get_user_stats(wallet))
        except Exception:
            return None
        all_time = (stats or {}).get("all_time_pnl")
        return all_time if isinstance(all_time, dict) else None

    def get_trader_pnl_chart(self, wallet: str, range_key: str = "all") -> Dict[str, Any]:
        """Return Polymarket's profile PnL series and headline for a wallet.

        Both are ``trade_pnl`` (before fees) from the v2 API polymarket.com
        uses, so the chart and headline match the profile page. ``totalPnl``
        is independent of the selected window.
        """
        wallet = wallet.lower()
        mapping = PNL_CHART_RANGES.get(range_key)
        if mapping is None:
            raise ValueError("Invalid PnL range")
        interval, fidelity = mapping
        all_time = self._all_time_pnl(wallet)
        points = pnl_metric_points(self._user_pnl_points(wallet, interval, fidelity), "trade_pnl", all_time)
        total_pnl = pnl_metric(all_time, "trade_pnl")
        if total_pnl is None:
            series = points if (interval, fidelity) == ("all", "1d") else pnl_metric_points(
                self._user_pnl_points(wallet, "all", "1d"), "trade_pnl")
            total_pnl = series[-1]["pnl"] if series else None
        return {"points": points, "totalPnl": total_pnl}

    def get_trader_activity_chart(self, wallet: str) -> Dict[str, Any]:
        """Daily activity counts plus official mark-to-market PnL from user-pnl."""
        wallet = self._ensure_snapshot(wallet.lower())
        state = snapshot_store.status(wallet)
        days = snapshot_store.activity_histogram(wallet)
        hours = snapshot_store.activity_weekday_hours(wallet)
        if days is None:
            return {
                "pending": True,
                "refreshing": bool(state.get("refreshing")),
                "days": [],
                "weekdayHours": [],
                "peak": None,
                "totalPositions": 0,
                "activeDays": 0,
            }
        try:
            official = daily_pnl_changes(self.get_trader_pnl_chart(wallet, "all").get("points") or [])
        except Exception:
            official = {}
        if official:
            days = overlay_daily_pnl(days, official)
        peak = max(days, key=lambda row: row["positions"]) if days else None
        return {
            "pending": state["updatedAt"] is None,
            "refreshing": bool(state.get("refreshing")),
            "days": days,
            "weekdayHours": hours or [],
            "peak": peak,
            "totalPositions": sum(row["positions"] for row in days),
            "activeDays": sum(1 for row in days if row["positions"] > 0),
        }

    def _fetch_closed_positions(self, wallet_address: str) -> List[Dict[str, Any]]:
        snapshot = snapshot_store.read(wallet_address.lower())
        if snapshot:
            self._ensure_snapshot(wallet_address)
            return snapshot_store.all_closed(wallet_address.lower()) or snapshot["data"].get("closed") or []
        return _cached_load(f"closed_positions:{wallet_address.lower()}",
                            lambda: self._sync_history(wallet_address, None, True, lambda count: None)["closed"])

    def _fetch_user_activity(self, wallet_address: str) -> List[Dict[str, Any]]:
        return _cached_load(f"user_activity:{wallet_address.lower()}",
                            lambda: self.polymarket.get_user_activity(wallet_address))

    def get_public_profile(self, address: str) -> Optional[Dict[str, Any]]:
        """Name and profile image from Polymarket's public profile."""
        address = (address or "").strip()
        if not address.lower().startswith("0x"):
            return None
        key = f"public_profile:{address.lower()}"
        cached = _cache_get(key)
        if isinstance(cached, dict):
            return cached

        raw = self.polymarket.get_public_profile(address)
        if not isinstance(raw, dict):
            return None

        def text(value: Any) -> Optional[str]:
            if not isinstance(value, str):
                return None
            value = value.strip()
            return value or None

        show_name = raw.get("displayUsernamePublic") is not False
        profile = {
            "walletAddress": text(raw.get("proxyWallet")) or address,
            "name": text(raw.get("name")) if show_name else None,
            "username": text(raw.get("pseudonym")),
            "avatar": text(raw.get("profileImage")),
        }
        _cache_set(key, profile)
        return profile

    def resolve_wallet(self, identifier: str) -> Optional[str]:
        """Wallet for a route id: a 0x address as is, or a Polymarket user name through the Gamma profile search.

        The data-api accepts only wallets; a name sent there returns 400.
        """
        identifier = (identifier or "").strip().lstrip("@")
        if identifier.lower().startswith("0x"):
            return identifier
        if not identifier:
            return None
        key = f"name_wallet:{identifier.lower()}"
        cached = _cache_get(key)
        if isinstance(cached, str):
            return cached or None
        try:
            result = self.polymarket.public_search(
                identifier, limit_per_type=20, search_tags=False, search_profiles=True, events_status="active")
        except Exception:
            return None  # Do not cache a failed search.
        wallet = ""
        wanted = identifier.lower()
        for profile in (result or {}).get("profiles") or []:
            names = {str(profile.get(field) or "").lower() for field in ("name", "pseudonym")}
            proxy = profile.get("proxyWallet")
            if wanted in names and isinstance(proxy, str) and proxy.startswith("0x"):
                wallet = proxy
                break
        _cache_set(key, wallet)
        return wallet or None

    def get_trader_profile(self, identifier):
        wallet = self.resolve_wallet(identifier)
        activity = self._fetch_user_activity(wallet) if wallet else []
        info = activity[0] if activity else {}
        wallet = self._extract_wallet_address(wallet or identifier, info)
        public = self.get_public_profile(wallet) if wallet else None
        public = public or {}
        return {"id": identifier, "walletAddress": public.get("walletAddress") or wallet,
                "name": public.get("name") or info.get("name") or identifier,
                "username": public.get("username") or info.get("pseudonym") or "",
                "avatar": public.get("avatar") or info.get("profileImage"),
                "tradeStyle": self._trade_style(wallet) if wallet else None}

    def _trade_style(self, wallet: str) -> Optional[Dict[str, Any]]:
        wallet = wallet.lower()
        cached = _cache_get(f"trade_style:{wallet}")
        if cached is not None:
            return cached
        style = self._compute_trade_style(wallet)
        if style is not None:
            _cache_set(f"trade_style:{wallet}", style)
        return style

    def _compute_trade_style(self, wallet: str) -> Optional[Dict[str, Any]]:
        """Label recent flow as mostly taker, mostly maker, or mixed.

        Public trade rows have no trader_side field. takerOnly=true is the taker
        subset of takerOnly=false, so unmatched fills in the sample are makers.
        """
        try:
            fills = self.polymarket.get_trades(
                user=wallet,
                taker_only=False,
                limit=TRADE_STYLE_SAMPLE,
                max_results=TRADE_STYLE_SAMPLE,
            )
        except Exception:
            return None
        if not isinstance(fills, list) or len(fills) < TRADE_STYLE_MIN_FILLS:
            return None
        times = []
        for trade in fills:
            ts = int(to_epoch_ms(trade.get("timestamp")) // 1000)
            if ts > 0:
                times.append(ts)
        try:
            taker_kwargs: Dict[str, Any] = {
                "user": wallet,
                "taker_only": True,
                "limit": TRADE_STYLE_SAMPLE,
                "max_results": min(1000, TRADE_STYLE_SAMPLE * 2),
            }
            if times:
                taker_kwargs["start"] = min(times)
                taker_kwargs["end"] = max(times)
            taker_fills = self.polymarket.get_trades(**taker_kwargs)
            if not isinstance(taker_fills, list):
                return None
            taker_keys = {self._replay_trade_key(row) for row in taker_fills}
        except Exception:
            return None
        taker_notional = maker_notional = 0.0
        taker_count = maker_count = 0
        for trade in fills:
            notional = _trade_notional(trade)
            if self._replay_trade_key(trade) in taker_keys:
                taker_notional += notional
                taker_count += 1
            else:
                maker_notional += notional
                maker_count += 1
        total = taker_notional + maker_notional
        if total > 0:
            taker_share = taker_notional / total
        else:
            decided = taker_count + maker_count
            if decided <= 0:
                return None
            taker_share = taker_count / decided
        if taker_share >= TRADE_STYLE_MAJORITY:
            role = "taker"
        elif taker_share <= 1 - TRADE_STYLE_MAJORITY:
            role = "maker"
        else:
            role = "mixed"
        return {
            "role": role,
            "takerShare": round(taker_share, 4),
            "sampleSize": len(fills),
            "takerFills": taker_count,
            "makerFills": maker_count,
        }

    def get_trader_performance(self, wallet: str) -> Dict[str, Any]:
        """Closed-history performance analytics for the Stats tab."""
        wallet = self._ensure_snapshot(wallet)
        def load():
            closed = snapshot_store.all_closed(wallet) or []
            opened = self._fetch_open_positions(wallet)
            result = compute_performance([*closed, *self.resolved_open_losers(opened, closed)])
            result["sample"]["openPnl"] = round(self.open_positions_pnl(opened, closed), 2)
            snapshot = snapshot_store.read(wallet)
            history = ((snapshot or {}).get("data", {}).get("stats") or {}).get("history")
            result["sample"]["history"] = history
            result["sample"]["asOf"] = int(snapshot["updatedAt"] * 1000) if snapshot else None
            return result
        return _cached_load(f"performance:{wallet}", load)

    def _fetch_income_activity(self, wallet: str) -> List[Dict[str, Any]]:
        """Every rebate/reward payout, paged by timestamp to avoid the 10k offset cap."""
        rows: List[Dict[str, Any]] = []
        seen = set()
        end = None
        while True:
            page = self.polymarket.get_user_activity(
                wallet, limit=500, activity_types=list(INCOME_ACTIVITY_TYPES),
                end=end, sort_direction="DESC", raise_on_error=True,
            )
            added = 0
            for row in page or []:
                key = (row.get("transactionHash"), row.get("type"), row.get("timestamp"), row.get("usdcSize"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(row)
                added += 1
            if len(page or []) < 500 or not added:
                return rows
            # Same-second rows are re-read and deduplicated above.
            end = min(int(row.get("timestamp") or 0) for row in page)

    def get_trader_taker_rebate(self, wallet: str) -> Dict[str, Any]:
        """30-day taker rebate weighted volume (wV) and tier, from the wallet's taker trades."""
        wallet = wallet.lower()
        return _cached_load(f"taker_rebate:{wallet}", lambda: self._compute_taker_rebate(wallet))

    def _taker_trades(self, wallet: str, start: int, end: int) -> List[Dict[str, Any]]:
        """Taker trades in [start, end]; a window that reaches the Data API offset cap is split in two."""
        for attempt in range(5):
            try:
                page = self.polymarket.get_trades(user=wallet, taker_only=True, start=start, end=end) or []
                break
            except requests.HTTPError as error:
                # The Data API rate-limits bursts (429); wait and read the window again.
                if getattr(error.response, "status_code", None) != 429 or attempt == 4:
                    raise
                time.sleep(2 ** attempt)
        if len(page) < 10_000 or end - start < 60:
            return page
        middle = (start + end) // 2
        return self._taker_trades(wallet, start, middle) + self._taker_trades(wallet, middle, end)

    def _compute_taker_rebate(self, wallet: str) -> Dict[str, Any]:
        now_s = int(time.time())
        since = now_s - taker_rebate.WINDOW_DAYS * 86400
        # One read per day, in parallel; same-second rows on two windows are deduplicated below.
        windows = [(start, min(start + 86400, now_s)) for start in range(since, now_s, 86400)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(lambda w: self._taker_trades(wallet, *w), windows))
        trades = [row for page in pages for row in page]
        trades = taker_rebate.dedupe_trades(trades)
        condition_ids = sorted({str(row.get("conditionId") or "").lower() for row in trades} - {""})
        terms: Dict[str, Dict[str, Any]] = {}
        missing = [cid for cid in condition_ids if cid not in _taker_rebate_terms]
        batches = [missing[i:i + 50] for i in range(0, len(missing), 50)]

        def load(batch_closed):
            batch, closed = batch_closed
            return self.polymarket.get_markets_by_condition_ids(batch, closed=closed)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for rows in pool.map(load, [(b, c) for b in batches for c in (True, False)]):
                taker_rebate.take_terms(rows, _taker_rebate_terms)
        for cid in condition_ids:
            if cid in _taker_rebate_terms:
                terms[cid] = _taker_rebate_terms[cid]
        result = taker_rebate.weighted_volume(trades, terms, now_s)
        # Polymarket's own figures, to check the build: weightedVolume and the taker tier.
        profile = self.polymarket.get_public_profile(wallet) or {}
        official_wv = profile.get("weightedVolume")
        result["polymarket"] = {
            "wv": None if official_wv is None else round(float(official_wv), 2),
            "tier": profile.get("takerTier"),
            "tierName": profile.get("takerTierName"),
            "rate": taker_rebate.rate_for_name(profile.get("takerTierName")),
        }
        return result

    def get_net_trading_pnl(self, wallets: List[str]) -> Dict[str, Optional[float]]:
        """All-time trading PnL after fees (position_pnl) for each wallet; None if unavailable."""
        wallets = [w.lower() for w in dict.fromkeys(wallets) if w][:100]

        def one(wallet: str) -> Optional[float]:
            value = pnl_metric(self._all_time_pnl(wallet), "position_pnl")
            return None if value is None else round(value, 2)

        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(zip(wallets, pool.map(one, wallets)))

    def get_trader_pnl_breakdown(self, wallet: str) -> Dict[str, Any]:
        """Polymarket's PnL before fees, the fees, and PnL after fees, plus rebate/reward income."""
        wallet = wallet.lower()
        all_time = self._all_time_pnl(wallet)
        if all_time is None:
            raise ValueError("Polymarket PnL breakdown unavailable")
        income = _cached_load(f"income_activity:{wallet}", lambda: self._fetch_income_activity(wallet))
        position_points = pnl_metric_points(self._user_pnl_points(wallet, "all", "1d"), "position_pnl", all_time)
        return self._pnl_breakdown(income, all_time, position_points)

    def _pnl_breakdown(self, income, all_time, position_points) -> Dict[str, Any]:
        # The PnL figures are Polymarket's own, so before fees + fees = after fees
        # exactly. Income is summed from the payout activity instead: user-stats'
        # rebate totals can fall short of the payouts a wallet actually received.
        now_ms = int(time.time() * 1000)
        day_of = lambda ts_ms: datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        daily: Dict[str, Dict[str, float]] = {}

        def bucket(ts_ms: int) -> Dict[str, float]:
            return daily.setdefault(day_of(ts_ms), {"trading": 0.0, "makerRebate": 0.0, "takerRebate": 0.0, "reward": 0.0})

        totals = {"makerRebate": 0.0, "takerRebate": 0.0, "reward": 0.0}
        field = {"MAKER_REBATE": "makerRebate", "TAKER_REBATE": "takerRebate", "REWARD": "reward"}
        first_income = None
        for row in income:
            key = field.get(str(row.get("type") or "").upper())
            ts = self._normalize_timestamp_ms(row.get("timestamp"))
            if key is None or ts <= 0:
                continue
            amount = _as_float(row.get("usdcSize"))
            totals[key] += amount
            bucket(ts)[key] += amount
            first_income = ts if first_income is None else min(first_income, ts)
        # Daily change in after-fee PnL (open positions marked), so the bars sum to the trading tile.
        for day_ms, change in daily_pnl_changes(position_points).items():
            bucket(day_ms)["trading"] += change

        rounded = lambda value: None if value is None else round(value, 2)
        trading = pnl_metric(all_time, "position_pnl")
        # ``fees_paid`` is what position_pnl is computed with: trade_pnl + fees_paid = position_pnl.
        # ``fees`` is the gross charge, fees_paid − fees_refunded, so it would not reconcile.
        refunded = pnl_metric(all_time, "fees_refunded")
        fees = pnl_metric(all_time, "fees_paid")
        if fees is None:
            gross = pnl_metric(all_time, "fees")
            fees = None if gross is None else gross + (refunded or 0.0)
        income_total = sum(totals.values())
        total = None if trading is None else trading + income_total
        cutoff = day_of(now_ms - (PNL_BREAKDOWN_DAYS - 1) * _DAY_MS)
        days = [{"date": d, **{k: round(v, 2) for k, v in row.items()}}
                for d, row in sorted(daily.items()) if d >= cutoff]
        return {
            "asOf": normalize_timestamp_ms(all_time.get("timestamp")) or None,
            "polymarket": rounded(pnl_metric(all_time, "trade_pnl")),
            "fees": None if fees is None else round(-fees, 2),
            "feesRefunded": round(refunded, 2) if refunded else None,
            "trading": {
                "realized": rounded(pnl_metric(all_time, "realized_pnl")),
                "unrealized": rounded(pnl_metric(all_time, "unrealized_pnl")),
                "total": rounded(trading),
            },
            "income": {**{k: round(v, 2) for k, v in totals.items()}, "total": round(income_total, 2),
                       "payouts": len(income), "since": first_income},
            "total": rounded(total),
            "incomeShare": (income_total / total) if total and total > 0 else None,
            "days": days,
            "windowDays": PNL_BREAKDOWN_DAYS,
        }

    def get_trader_fingerprint(self, wallet: str) -> Dict[str, Any]:
        """Public fill/position fingerprint for the Stats tab."""
        wallet = self._ensure_snapshot(wallet)
        return _cached_load(f"fingerprint:{wallet}", lambda: self._compute_fingerprint(wallet))

    def _compute_fingerprint(self, wallet: str) -> Dict[str, Any]:
        closed = snapshot_store.all_closed(wallet) or []
        try:
            fills = self.polymarket.get_trades(
                user=wallet,
                taker_only=False,
                limit=min(1000, FINGERPRINT_TRADE_SAMPLE),
                max_results=FINGERPRINT_TRADE_SAMPLE,
            )
        except Exception:
            fills = []
        if not isinstance(fills, list):
            fills = []

        series_closed: Dict[str, int] = {}
        series_markets: Dict[str, set] = {}
        by_market: Dict[str, List[Dict[str, Any]]] = {}
        up = down = 0
        set_costs: List[float] = []
        for position in closed:
            slug = str(position.get("slug") or position.get("conditionId") or "")
            series = _market_series(str(position.get("slug") or ""))
            series_closed[series] = series_closed.get(series, 0) + 1
            if slug:
                series_markets.setdefault(series, set()).add(slug)
                by_market.setdefault(slug, []).append(position)
            side = str(position.get("outcome") or "").strip().casefold()
            if side in {"up", "yes"}:
                up += 1
            elif side in {"down", "no"}:
                down += 1
        two_sided = one_sided = 0
        for legs in by_market.values():
            names = {str(p.get("outcome") or "").strip().casefold() for p in legs}
            two = {"up", "down"} <= names or {"yes", "no"} <= names
            if two:
                two_sided += 1
                prices = []
                for p in legs:
                    if str(p.get("outcome") or "").strip().casefold() in {"up", "down", "yes", "no"}:
                        prices.append(_as_float(p.get("avgPrice")))
                if len(prices) >= 2:
                    set_costs.append(prices[0] + prices[1])
            elif any(names):
                one_sided += 1

        series_fills: Dict[str, int] = {}
        fill_markets: Dict[str, int] = {}
        buy = sell = 0
        entry_seconds: List[float] = []
        entry_counts = {key: 0 for key, _ in _ENTRY_BUCKETS}
        price_counts = {label: 0 for _, label in _PRICE_BUCKETS}
        hours = [0] * 24
        for trade in fills:
            slug = str(trade.get("slug") or "")
            series = _market_series(slug)
            series_fills[series] = series_fills.get(series, 0) + 1
            fill_markets[slug or str(trade.get("conditionId") or "")] = (
                fill_markets.get(slug or str(trade.get("conditionId") or ""), 0) + 1
            )
            side = str(trade.get("side") or "").upper()
            if side == "SELL":
                sell += 1
            else:
                buy += 1
            price = _as_float(trade.get("price"))
            price_counts[_price_bucket(price)] += 1
            stamp = int(to_epoch_ms(trade.get("timestamp")) // 1000)
            if stamp > 0:
                hours[datetime.fromtimestamp(stamp, timezone.utc).hour] += 1
            parsed = _parse_updown_slug(slug)
            if parsed is None:
                continue
            duration = parsed["minutes"] * 60
            delta = stamp - parsed["start_s"]
            entry_seconds.append(float(delta))
            entry_counts[_entry_bucket(delta, duration)] += 1

        per_market = [float(count) for slug, count in fill_markets.items() if slug]
        keys = sorted(set(series_closed) | set(series_fills), key=_series_sort_key)
        series = [
            {
                "id": key,
                "label": _series_label(key),
                "closedLegs": series_closed.get(key, 0),
                "fills": series_fills.get(key, 0),
                "markets": len(series_markets.get(key, set())),
            }
            for key in keys
        ]
        flow_total = buy + sell
        return {
            "sample": {
                "closedLegs": len(closed),
                "fills": len(fills),
                "truncated": len(fills) >= FINGERPRINT_TRADE_SAMPLE,
            },
            "series": series,
            "sides": {"up": up, "down": down},
            "inventory": {
                "twoSidedMarkets": two_sided,
                "oneSidedMarkets": one_sided,
                "avgSetCost": round(sum(set_costs) / len(set_costs), 4) if set_costs else None,
            },
            "flow": {
                "buys": buy,
                "sells": sell,
                "buyShare": round(buy / flow_total, 4) if flow_total else None,
            },
            "entry": {
                "medianSeconds": round(_median(entry_seconds), 1) if entry_seconds else None,
                "meanSeconds": round(sum(entry_seconds) / len(entry_seconds), 1) if entry_seconds else None,
                "fills": len(entry_seconds),
                "buckets": [
                    {"id": key, "label": label, "fills": entry_counts[key]}
                    for key, label in _ENTRY_BUCKETS
                    if entry_counts[key]
                ],
            },
            "fillsPerMarket": {
                "markets": len(per_market),
                "median": round(_median(per_market), 2) if per_market else None,
                "mean": round(sum(per_market) / len(per_market), 2) if per_market else None,
                "p90": round(_percentile(per_market, 0.9), 2) if per_market else None,
                "max": int(max(per_market)) if per_market else None,
            },
            "fillPrices": [
                {"label": label, "fills": price_counts[label]}
                for _, label in _PRICE_BUCKETS
                if price_counts[label]
            ],
            "hoursUtc": hours,
        }

    def get_leaderboard(
        self,
        time_period: str = "DAY",
        order_by: str = "PNL",
        category: str = "OVERALL",
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        period = str(time_period or "DAY").upper()
        order = str(order_by or "PNL").upper()
        cat = str(category or "OVERALL").upper()
        if period not in PolymarketAPIService.LEADERBOARD_PERIODS:
            raise ValueError("Invalid leaderboard period")
        if order not in PolymarketAPIService.LEADERBOARD_ORDER_BY:
            raise ValueError("Invalid leaderboard order")
        if cat not in PolymarketAPIService.LEADERBOARD_CATEGORIES:
            raise ValueError("Invalid leaderboard category")
        if not isinstance(limit, int) or not 1 <= limit <= LEADERBOARD_LIMIT_MAX:
            raise ValueError("Invalid leaderboard limit")
        if not isinstance(offset, int) or not 0 <= offset <= LEADERBOARD_OFFSET_MAX:
            raise ValueError("Invalid leaderboard offset")

        raw = _cached_load(
            f"leaderboard:{cat}:{period}:{order}:{limit}:{offset}",
            lambda: self.polymarket.get_leaderboard(
                time_period=period,
                order_by=order,
                category=cat,
                limit=limit,
                offset=offset,
            ),
        )
        traders = [self._transform_leaderboard_entry(entry) for entry in raw if isinstance(entry, dict)]
        for trader in traders:
            trader["potentialBot"] = _is_potential_bot(
                trader["vol"], trader["pnl"], trader["userName"], period
            )
        unflagged = [trader for trader in traders if trader["wallet"] and not trader["potentialBot"]]
        if unflagged:
            with ThreadPoolExecutor(max_workers=10) as executor:
                flags = executor.map(self._is_high_frequency, [trader["wallet"] for trader in unflagged])
                for trader, flag in zip(unflagged, flags):
                    trader["potentialBot"] = flag
        next_offset = offset + len(traders)
        return {
            "period": period,
            "orderBy": order,
            "category": cat,
            "traders": traders,
            "hasMore": len(traders) >= limit and next_offset < LEADERBOARD_OFFSET_MAX,
        }

    def _is_high_frequency(self, wallet: str) -> bool:
        try:
            rate = _cached_load(
                f"trade-rate:{wallet}",
                lambda: _trade_minutes_per_day(self.polymarket.get_trades(
                    user=wallet,
                    taker_only=False,
                    limit=BOT_TRADE_SAMPLE,
                    max_results=BOT_TRADE_SAMPLE,
                    timeout=10,
                )),
            )
        except Exception:
            return False
        return rate >= BOT_TRADE_MINUTES_PER_DAY

    @staticmethod
    def _transform_leaderboard_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        wallet = str(entry.get("proxyWallet") or entry.get("wallet") or "")
        user_name = str(entry.get("userName") or "").strip()
        if wallet and user_name.lower().startswith(wallet.lower()):
            user_name = ""
        elif user_name.startswith("0x") and len(user_name) >= 42:
            user_name = ""
        try:
            rank = int(entry.get("rank"))
        except (TypeError, ValueError):
            rank = None
        return {
            "rank": rank,
            "wallet": wallet,
            "userName": user_name,
            "pnl": _as_float(entry.get("pnl")),
            "vol": _as_float(entry.get("vol")),
            "profileImage": entry.get("profileImage") or None,
            "xUsername": str(entry.get("xUsername") or "").strip() or None,
            "verifiedBadge": bool(entry.get("verifiedBadge")),
        }

    def get_closed_positions_page(self, wallet, offset=0, limit=50, search="", pnl="all", sort="date", direction="desc"):
        wallet = self._ensure_snapshot(wallet)
        page = snapshot_store.closed_page(wallet, offset, limit, search, pnl, sort, direction)
        if page is None:
            # Default first pages can be shown during the backfill. Global filters
            # wait for the complete snapshot instead of filtering a partial history.
            if search or pnl != "all" or sort != "date" or direction != "desc":
                return {"positions": [], "pending": True, "total": None, "hasMore": False}
            raw = self._fetch_closed_page(wallet, offset)
            return {"positions": [self.transform_position(p, wallet, is_closed=True) for p in raw],
                    "pending": False, "total": None, "hasMore": len(raw) == 50}
        return {"positions": [self.transform_position(p, wallet, is_closed=True) for p in page["rows"]],
                "pending": False, "total": page["total"], "hasMore": page["hasMore"]}

    def get_trader_data(self, wallet_address: str) -> Optional[Dict[str, Any]]:
        """Fetch and process trader data."""
        route_id = wallet_address
        wallet_address = self.resolve_wallet(wallet_address)
        if not wallet_address:
            return None
        try:
            with ThreadPoolExecutor(max_workers=3) as executor:
                future_open = executor.submit(self._fetch_open_positions, wallet_address)
                future_closed = executor.submit(self._fetch_closed_positions, wallet_address)
                future_activity = executor.submit(self._fetch_user_activity, wallet_address)
                open_positions = future_open.result()
                closed_positions = future_closed.result()
                activity = future_activity.result()

            if not open_positions and not closed_positions:
                return None

            stats = self.calculate_trader_stats(open_positions, closed_positions)

            activity_list = cast(List[Dict[str, Any]], activity)
            user_info: Dict[str, Any] = {}
            if activity_list and isinstance(activity_list, list) and len(activity_list) > 0:
                user_info = activity_list[0]

            resolved_wallet_address = self._extract_wallet_address(wallet_address, user_info)

            return {
                "id": route_id,
                "walletAddress": resolved_wallet_address,
                "name": user_info.get("name"),
                "username": user_info.get("pseudonym"),
                "avatar": user_info.get("profileImage"),
                "positionsValue": round(stats["positionsValue"], 2),
                "biggestWin": round(stats["biggestWin"], 2),
                "totalPredictions": stats["totalPredictions"],
                "winRate": round(stats["winRate"], 2),
                "realizedPnl": round(stats["realizedPnl"], 2),
                "cumulativePnls": stats["cumulativePnls"],
                "marketPnls": stats["marketPnls"],
                "avgEntryPrice": round(stats["avgEntryPrice"], 4),
                "weightedAvgEntryPrice": round(stats["weightedAvgEntryPrice"], 4),
            }
        except Exception as e:
            return None

    def get_trader_positions(self, trader_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch and transform trader positions based on status.
        
        Optimized to batch fetch orderbooks for active positions.
        """
        try:
            if status == "closed":
                positions = self._fetch_closed_positions(trader_id)
                transformed = [self.transform_position(pos, trader_id, is_closed=True) for pos in positions]
            elif status == "active":
                positions = self._fetch_open_positions(trader_id)
                transformed = self._transform_active_positions_batch(positions, trader_id)
            else:
                # Fetch both types
                active_positions = self._fetch_open_positions(trader_id)
                closed_positions = self._fetch_closed_positions(trader_id)
                
                # Transform active positions with batch orderbook fetching
                transformed = self._transform_active_positions_batch(active_positions, trader_id)
                # Transform closed positions (no orderbook needed)
                transformed += [self.transform_position(pos, trader_id, is_closed=True) for pos in closed_positions]

            return transformed
        except Exception as e:
            raise

    def _transform_active_positions_batch(
        self, 
        positions: List[Dict[str, Any]], 
        trader_id: str
    ) -> List[Dict[str, Any]]:
        """Transform active positions with batch orderbook fetching for better performance.
        
        This method optimizes performance by:
        1. Using position data directly (fastest, no API calls)
        2. Only fetching orderbooks in batch if needed (single API call for all positions)
        3. Gracefully falling back to position data if orderbook fetch fails
        """
        if not positions:
            return []
        
        # Filter out closed markets (they don't need orderbook data)
        active_markets = [p for p in positions if not (p.get("closed", False) or p.get("marketClosed", False))]
        closed_markets = [p for p in positions if p.get("closed", False) or p.get("marketClosed", False)]
        
        # Transform closed markets immediately (no orderbook needed)
        transformed = [
            self.transform_position(pos, trader_id, is_closed=False) 
            for pos in closed_markets
        ]
        
        if not active_markets:
            return transformed
        
        # For active positions, we can use position data directly (curPrice, cashPnl, currentValue)
        # which is already available and much faster than fetching orderbooks.
        # Only fetch orderbooks if we really need precise exit prices based on orderbook depth.
        # For now, use position data directly for best performance.
        
        # Extract unique asset IDs for batch fetching (if we decide to use orderbooks)
        asset_ids = []
        asset_to_positions = {}
        for pos in active_markets:
            asset_id = pos.get("asset")
            if asset_id and asset_id not in asset_to_positions:
                asset_ids.append(asset_id)
                asset_to_positions[asset_id] = []
            if asset_id:
                asset_to_positions[asset_id].append(pos)
        
        # Try batch fetching orderbooks, but don't fail if it doesn't work
        orderbooks_map = {}
        if asset_ids:
            try:
                # Batch fetch all orderbooks in one API call
                batch_response = self.polymarket.get_multiple_order_books(asset_ids)
                
                # Parse response - handle different possible formats
                if isinstance(batch_response, dict):
                    # Response might be: {token_id: orderbook_data} or {token_id: {...}}
                    for asset_id in asset_ids:
                        # Try different key formats
                        orderbook = (
                            batch_response.get(asset_id) or 
                            batch_response.get(str(asset_id)) or
                            batch_response.get(f"token_{asset_id}")
                        )
                        if orderbook and isinstance(orderbook, dict):
                            # Ensure it has bids/asks structure
                            if "bids" in orderbook or "asks" in orderbook:
                                orderbooks_map[asset_id] = orderbook
                elif isinstance(batch_response, list):
                    # Response might be a list of orderbooks in the same order as asset_ids
                    for i, asset_id in enumerate(asset_ids):
                        if i < len(batch_response):
                            orderbook = batch_response[i]
                            if isinstance(orderbook, dict) and ("bids" in orderbook or "asks" in orderbook):
                                orderbooks_map[asset_id] = orderbook
            except Exception as e:
                # Silently fall back to position data - this is expected and fine
                pass
        
        # Transform positions - use orderbook data if available, otherwise use position data
        for pos in active_markets:
            asset_id = pos.get("asset")
            orderbook_data = orderbooks_map.get(asset_id) if asset_id else None
            transformed.append(
                self.transform_position(pos, trader_id, is_closed=False, orderbook_data=orderbook_data)
            )
        
        return transformed

    def get_trader_realized_pnl(self, trader_id: str, limit: int = 10) -> Dict[str, Any]:
        """Get realized PNL summary for a trader.
        
        Returns:
            Dictionary with total realized PNL and top positions.
        """
        try:
            # Get top gainers and losers
            top_positions = self.polymarket.get_top_realized_pnl_positions(
                trader_id, limit=limit, sort_direction="DESC"
            )
            
            # Calculate total realized PNL from all closed positions
            all_closed = self._fetch_closed_positions(trader_id)
            total_realized_pnl = sum(float(p.get("realizedPnl", 0)) for p in all_closed)
            
            # Transform top positions for display
            transformed_positions = []
            for pos in top_positions:
                realized_pnl = float(pos.get("realizedPnl", 0))
                transformed_positions.append({
                    "id": pos.get("conditionId", ""),
                    "title": pos.get("title", "Unknown Market"),
                    "icon": pos.get("icon"),
                    "realizedPnl": round(realized_pnl, 2),
                    "outcome": pos.get("outcome", "Yes"),
                    "avgPrice": round(float(pos.get("avgPrice", 0)) * 100, 2),
                    "totalBought": round(float(pos.get("totalBought", 0)), 2),
                })
            
            return {
                "totalRealizedPnl": round(total_realized_pnl, 2),
                "topPositions": transformed_positions,
                "totalClosedPositions": len(all_closed),
            }
        except Exception as e:
            print(f"Error getting realized PNL for {trader_id}: {e}")
            return {
                "totalRealizedPnl": 0,
                "topPositions": [],
                "totalClosedPositions": 0,
            }

    def get_trader_activity(
        self, 
        trader_id: str, 
        limit: int = 100,
        offset: int = 0,
        activity_types: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Get and transform trader activity data.
        
        Args:
            trader_id: Trader wallet address
            limit: Maximum number of activities to return
            offset: Pagination offset
            activity_types: Optional list of activity types to filter by
        
        Returns:
            List of transformed activity objects
        """
        try:
            activities = self.polymarket.get_user_activity(
                trader_id,
                limit=limit,
                offset=offset,
                activity_types=activity_types,
            )
            
            transformed = []
            for activity in activities:
                activity_type = activity.get("type", "TRADE")
                side = activity.get("side", "")
                size = float(activity.get("size", 0))
                usdc_size = float(activity.get("usdcSize", 0))
                price = float(activity.get("price", 0))
                timestamp = activity.get("timestamp", 0)
                
                # Build market URL from slug
                slug = activity.get("slug", "")
                market_url = f"https://polymarket.com/market/{slug}" if slug else "https://polymarket.com"
                
                # Format timestamp to readable date
                from datetime import datetime
                date_str = ""
                if timestamp:
                    try:
                        dt = datetime.fromtimestamp(timestamp / 1000)  # Convert from milliseconds
                        date_str = dt.strftime("%Y-%m-%d %H:%M:%S")
                    except (ValueError, OSError):
                        date_str = str(timestamp)
                
                transformed.append({
                    "id": activity.get("transactionHash", ""),
                    "type": activity_type,
                    "side": side,
                    "market": activity.get("title", "Unknown Market"),
                    "slug": slug,
                    "thumbnail": activity.get("icon"),
                    "outcome": activity.get("outcome", ""),
                    "size": str(round(size, 4)),
                    "usdcSize": str(round(usdc_size, 2)),
                    "price": str(round(price * 100, 2)) if price else "0.00",  # Convert to cents
                    "timestamp": timestamp,
                    "date": date_str,
                    "transactionHash": activity.get("transactionHash", ""),
                    "conditionId": activity.get("conditionId", ""),
                    "marketUrl": market_url,
                })
            
            return transformed
        except Exception as e:
            print(f"Error getting activity for {trader_id}: {e}")
            import traceback
            traceback.print_exc()
            return []

    def get_trader_trades(self, trader_id: str) -> List[Dict[str, Any]]:
        """Fetch all publicly available trades for a user's wallet."""
        try:
            all_trades: List[Dict[str, Any]] = []
            seen_hashes = set()
            end: Optional[int] = None

            # The Data API rejects offsets above 10,000. When a window fills
            # that budget, continue from the oldest returned timestamp.
            for _ in range(100):
                batch = self.polymarket.get_trades(
                    user=trader_id,
                    taker_only=False,
                    limit=1000,
                    start=1,
                    end=end,
                )
                if not batch:
                    break

                for trade in batch:
                    trade_key = trade.get("transactionHash") or (
                        trade.get("timestamp"),
                        trade.get("asset"),
                        trade.get("size"),
                        trade.get("price"),
                        trade.get("side"),
                    )
                    if trade_key not in seen_hashes:
                        seen_hashes.add(trade_key)
                        all_trades.append(trade)

                timestamps = [
                    int(trade["timestamp"])
                    for trade in batch
                    if trade.get("timestamp") is not None
                ]
                if len(batch) < 11000 or not timestamps:
                    break
                oldest_seconds = min(timestamps)
                next_end = oldest_seconds // 1000 - 1 if oldest_seconds > 10_000_000_000 else oldest_seconds - 1
                if end is not None and next_end >= end:
                    break
                end = next_end

            return all_trades
        except Exception as e:
            print(f"Error getting trades for {trader_id}: {e}")
            import traceback
            traceback.print_exc()
            return []

    def search_replay_markets(self, wallet: str, query: str, limit: int = 500) -> Dict[str, Any]:
        """Crypto minute markets this wallet traded, matching slug or title."""
        needle = (query or "").strip()
        wallet = self._ensure_snapshot(wallet)
        limit = max(1, min(int(limit or 500), 500))
        # The same search repeats on every keystroke and every tab open.
        snapshot_version = str(snapshot_store.status(wallet).get("updatedAt"))
        cache_key = f"replay_markets:v3:{wallet}:{snapshot_version}:{needle.lower()}:{limit}"
        found: Dict[str, Dict[str, Any]] = {}
        matched_uncovered = False

        def consider(slug, title, condition_id, pnl=0.0, status="closed", event_slug=""):
            nonlocal matched_uncovered
            slug = (slug or "").strip()
            if not is_crypto_minute_slug(slug):
                return
            if needle and not self._replay_query_matches(needle, title, slug, event_slug):
                return
            if not archive_covers_slug(slug):
                matched_uncovered = True
                return
            current = found.get(slug)
            if current is None:
                found[slug] = {
                    "slug": slug.lower(),
                    "title": title or slug,
                    "conditionId": condition_id,
                    "pnl": float(pnl or 0),
                    "status": status,
                }
                return
            current["pnl"] = float(current.get("pnl") or 0) + float(pnl or 0)
            if status == "open":
                current["status"] = "open"

        # A bot wallet keeps thousands of unredeemed dust losers, and paging
        # them all through /positions takes minutes. Serve the snapshot at
        # once with whatever open positions are already cached; warm the rest
        # in the background so the next search includes them.
        open_positions = _cache_get(f"open_positions:{wallet.lower()}")
        if open_positions is None:
            self._warm_open_positions(wallet)
        cache_key = f"{cache_key}:{'open' if open_positions is not None else 'snap'}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return cast(Dict[str, Any], cached)
        try:
            for pos in open_positions or []:
                consider(
                    pos.get("slug"),
                    pos.get("title"),
                    pos.get("conditionId"),
                    pos.get("cashPnl") or pos.get("realizedPnl") or 0,
                    "open",
                    pos.get("eventSlug") or "",
                )
        except Exception:
            pass

        # One query for every matching market: OFFSET paging re-ran the
        # group-by per page (64 pages, 55 s on a 30k-market wallet) and
        # scanned them all whenever few windows were on disk.
        rows = snapshot_store.search_markets(
            wallet, needle, limit=None, slug_like=CRYPTO_MINUTE_SLUG_LIKE,
        )
        for row in rows:
            consider(
                row.get("slug"),
                row.get("title"),
                row.get("conditionId"),
                row.get("pnl") or 0,
                "closed",
                row.get("eventSlug") or "",
            )
            if len(found) >= limit:
                break

        markets = sorted(found.values(), key=self._replay_market_sort_key)[:limit]
        result = {"markets": markets}
        if not markets and matched_uncovered:
            result["message"] = (
                "Matching markets were traded, but PMData L2 from 14 Aug 2026 "
                "is not on disk for those windows."
            )
        _cache_set(cache_key, result)
        return result

    def get_market_replay(self, wallet: str, slug: str) -> Dict[str, Any]:
        parsed = parse_crypto_minute_slug(slug)
        wallet = self._ensure_snapshot(wallet)
        market = self._replay_market_from_gamma(parsed["slug"])
        positions = self._replay_positions(wallet, market)
        if not positions:
            raise LookupError("No open or closed positions in this market")
        quotes = pmdata_service.quotes_for_market(market)
        if not quotes:
            raise LookupError("No historical quotes for this market")
        trades = self._replay_trades(wallet, market, parsed)
        try:
            tape = pmdata_service.tape_for_market(market)
        except Exception:
            tape = []
        align_trades_to_market(trades, quotes, tape)
        keep = set()
        for trade in trades:
            nearest = min(quotes, key=lambda row: abs(row["t"] - int(trade["t"])))
            keep.add(nearest["t"])
        quotes = downsample_quotes(quotes, keep_ts=keep or None)
        start_ms = parsed["start_s"] * 1000
        end_ms = start_ms + parsed["minutes"] * 60_000
        chart_start_ms = start_ms - PRE_MARKET_SECONDS * 1000
        chart_end_ms = end_ms + POST_MARKET_SECONDS * 1000
        quotes = pad_quotes_to_window(quotes, chart_start_ms, chart_end_ms)
        attach_quotes(trades, quotes)
        try:
            twap = pad_quotes_to_window(
                pmdata_service.twap60_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            twap = []
        try:
            spot = pad_quotes_to_window(
                pmdata_service.spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            spot = []
        try:
            binance = pad_quotes_to_window(
                pmdata_service.binance_spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            binance = []
        try:
            coinbase = pad_quotes_to_window(
                pmdata_service.coinbase_spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            coinbase = []
        return {
            "market": {
                "slug": market["slug"],
                "title": market["title"],
                "conditionId": market["condition_id"],
                "upToken": market["up_token"],
                "downToken": market["down_token"],
                "startMs": start_ms,
                "endMs": end_ms,
                "chartStartMs": chart_start_ms,
                "chartEndMs": chart_end_ms,
                "openPrice": market.get("open_price"),
                "closePrice": market.get("close_price"),
            },
            "quotes": quotes,
            "twap": twap,
            "spot": spot,
            "binance": binance,
            "coinbase": coinbase,
            "trades": trades,
            "pnl": self._replay_pnl(positions, market),
            "source": "Recorder" if market_data_source(parsed["slug"]) == "recorder" else "PMData",
        }

    def get_fills_market_replay(self, slug: str, fills: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Replay chart for local fills (paper or live bot orders), not wallet trades."""
        parsed = parse_crypto_minute_slug(slug)
        market = self._replay_market_from_gamma(parsed["slug"])
        quotes = pmdata_service.quotes_for_market(market)
        if not quotes:
            raise LookupError("No historical quotes for this market")
        trades = self._fills_to_replay_trades(fills, market)
        if not trades:
            raise LookupError("No fills in this market")
        start_ms = parsed["start_s"] * 1000
        end_ms = start_ms + parsed["minutes"] * 60_000
        keep = set()
        for trade in trades:
            nearest = min(quotes, key=lambda row: abs(row["t"] - int(trade["t"])))
            keep.add(nearest["t"])
        quotes = downsample_quotes(quotes, keep_ts=keep or None)
        chart_start_ms = start_ms - PRE_MARKET_SECONDS * 1000
        chart_end_ms = end_ms + POST_MARKET_SECONDS * 1000
        quotes = pad_quotes_to_window(quotes, chart_start_ms, chart_end_ms)
        attach_quotes(trades, quotes)
        try:
            twap = pad_quotes_to_window(
                pmdata_service.twap60_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            twap = []
        try:
            spot = pad_quotes_to_window(
                pmdata_service.spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            spot = []
        try:
            binance = pad_quotes_to_window(
                pmdata_service.binance_spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            binance = []
        try:
            coinbase = pad_quotes_to_window(
                pmdata_service.coinbase_spot_for_market(market), chart_start_ms, chart_end_ms
            )
        except Exception:
            coinbase = []
        return {
            "market": {
                "slug": market["slug"],
                "title": market["title"],
                "conditionId": market["condition_id"],
                "upToken": market["up_token"],
                "downToken": market["down_token"],
                "startMs": start_ms,
                "endMs": end_ms,
                "chartStartMs": chart_start_ms,
                "chartEndMs": chart_end_ms,
                "openPrice": market.get("open_price"),
                "closePrice": market.get("close_price"),
            },
            "quotes": quotes,
            "twap": twap,
            "spot": spot,
            "binance": binance,
            "coinbase": coinbase,
            "trades": trades,
            "pnl": self._fills_replay_pnl(fills, market),
            "source": "Recorder" if market_data_source(parsed["slug"]) == "recorder" else "PMData",
        }

    def get_fills_market_replay_book(
        self, slug: str, ts_ms: int, outcome: str = "up"
    ) -> Dict[str, Any]:
        parsed = parse_crypto_minute_slug(slug)
        market = self._replay_market_from_gamma(parsed["slug"])
        book = pmdata_service.closest_book(market, int(ts_ms))
        side = (outcome or "up").strip().lower()
        if side in {"down", "no"}:
            bids, asks = invert_book(book["bids"], book["asks"])
            book = {**book, "bids": bids, "asks": asks, "outcome": "down"}
        else:
            book = {**book, "outcome": "up"}
        return book

    def _fills_to_replay_trades(
        self, fills: List[Dict[str, Any]], market: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        trades: List[Dict[str, Any]] = []
        for fill in fills:
            if str(fill.get("status") or "").lower() != "filled":
                continue
            size = float(fill.get("taking_amount") or 0)
            usdc = float(fill.get("making_amount") or 0)
            fill_price = float(fill.get("triggered_price") or 0)
            if 0 < fill_price < 1:
                # The cost includes the taker fee (paper, and live since the fee is booked); the recorded fill
                # price is the fee-free average. Older live rows recorded making / taking there.
                price = fill_price
            elif size > 0 and usdc > 0:
                price = usdc / size
            else:
                price = float(fill.get("triggered_price") or 0)
            if price <= 0:
                continue
            trades.append({
                "id": str(fill.get("id") or ""),
                "t": to_epoch_ms(
                    fill.get("triggered_at")
                    or fill.get("updated_at")
                    or fill.get("created_at")
                ),
                "side": str(fill.get("side") or "BUY").upper(),
                "price": price,
                "size": size if size > 0 else (usdc / price if price else 0),
                "usdcSize": usdc if usdc > 0 else size * price,
                "outcome": self._replay_side(
                    fill.get("outcome"), fill.get("token_id"), market
                ),
                "asset": str(fill.get("token_id") or ""),
                "transactionHash": str(fill.get("order_id") or ""),
                "liquidity": fill.get("liquidity") or "taker",
                "fillTimeSource": fill.get("fill_time_source") or (
                    "booking" if fill.get("liquidity") == "maker" else None
                ),
            })
        trades.sort(key=lambda row: row["t"])
        return trades

    def _fills_replay_pnl(
        self, fills: List[Dict[str, Any]], market: Dict[str, Any]
    ) -> Dict[str, float]:
        up = 0.0
        down = 0.0
        for fill in fills:
            if fill.get("pnl") is None:
                continue
            amount = float(fill["pnl"])
            side = self._replay_side(fill.get("outcome"), fill.get("token_id"), market)
            if side == "down":
                down += amount
            else:
                up += amount
        return {"up": round(up, 4), "down": round(down, 4), "total": round(up + down, 4)}

    def get_market_replay_book(self, wallet: str, slug: str, ts_ms: int, outcome: str = "up") -> Dict[str, Any]:
        parsed = parse_crypto_minute_slug(slug)
        wallet = self._ensure_snapshot(wallet)
        market = self._replay_market_from_gamma(parsed["slug"])
        if not self._replay_positions(wallet, market):
            raise LookupError("No open or closed positions in this market")
        book = pmdata_service.closest_book(market, int(ts_ms))
        side = (outcome or "up").strip().lower()
        if side in {"down", "no"}:
            bids, asks = invert_book(book["bids"], book["asks"])
            book = {**book, "bids": bids, "asks": asks, "outcome": "down"}
        else:
            book = {**book, "outcome": "up"}
        return book

    def _replay_market_from_gamma(self, slug: str) -> Dict[str, Any]:
        parsed = parse_crypto_minute_slug(slug)
        raw = self.polymarket.get_market_by_slug(slug)
        tokens = outcome_asset_ids(raw)
        outcomes = raw.get("outcomes") or []
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        tokens = [str(token) for token in tokens]
        if len(tokens) < 2:
            raise LookupError("Market is missing outcome tokens")
        up_token, down_token = tokens[0], tokens[1]
        for token, outcome in zip(tokens, outcomes):
            name = str(outcome).strip().casefold()
            if name in {"up", "yes"}:
                up_token = str(token)
            elif name in {"down", "no"}:
                down_token = str(token)
        market = {
            "slug": parsed["slug"],
            "title": raw.get("question") or raw.get("title") or parsed["slug"],
            "condition_id": str(raw.get("conditionId") or "").lower(),
            "up_token": up_token,
            "down_token": down_token,
            "start_us": parsed["start_us"],
            "end_us": parsed["end_us"],
        }
        open_price, close_price = self._replay_settlement_prices(market, raw)
        return {**market, "open_price": open_price, "close_price": close_price}

    def _replay_settlement_prices(self, market: Dict[str, Any], raw: Any = None):
        local_open, local_close = pmdata_service.settlement_prices_for_market(market)
        gamma_open, gamma_close = self._event_settlement_prices(raw)
        if gamma_open is None or gamma_close is None:
            event_open, event_close = self._replay_event_settlement_prices(market["slug"])
            gamma_open = gamma_open if gamma_open is not None else event_open
            gamma_close = gamma_close if gamma_close is not None else event_close
        return (
            local_open if local_open is not None else gamma_open,
            local_close if local_close is not None else gamma_close,
        )

    def _replay_event_settlement_prices(self, slug: str):
        try:
            event = self.polymarket.get_event_by_slug(slug)
        except Exception:
            return None, None
        return self._event_settlement_prices(event)

    @staticmethod
    def _event_settlement_prices(raw: Any):
        event = raw[0] if isinstance(raw, list) and raw else raw
        if not isinstance(event, dict):
            return None, None
        candidates = [event]
        nested = event.get("events")
        if isinstance(nested, list):
            candidates.extend(item for item in nested if isinstance(item, dict))

        def money(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            if number != number or number <= 0:
                return None
            return number

        def from_meta(meta):
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (TypeError, json.JSONDecodeError, ValueError):
                    return None, None
            if not isinstance(meta, dict):
                return None, None
            return money(meta.get("priceToBeat")), money(meta.get("finalPrice"))

        for item in candidates:
            open_price, close_price = from_meta(item.get("eventMetadata"))
            if open_price is not None or close_price is not None:
                return open_price, close_price
        return None, None

    def _replay_positions(self, wallet: str, market: Dict[str, Any]) -> List[Dict[str, Any]]:
        slug = market["slug"]
        rows = []
        for pos in self._fetch_open_positions(wallet):
            if (pos.get("slug") or "").strip().lower() != slug:
                continue
            rows.append({
                "status": "open",
                "outcome": pos.get("outcome"),
                "asset": pos.get("asset"),
                "pnl": float(pos.get("cashPnl") or pos.get("realizedPnl") or 0),
                "value": float(pos.get("currentValue") or 0),
                "size": float(pos.get("size") or 0),
            })
        for row in snapshot_store.positions_for_slug(wallet, slug):
            pos = row["payload"]
            rows.append({
                "status": "closed",
                "outcome": pos.get("outcome"),
                "asset": pos.get("asset"),
                "pnl": float(row["pnl"] or 0),
                "value": 0.0,
                "size": float(pos.get("totalBought") or pos.get("size") or 0),
            })
        return rows

    def _replay_pnl(self, positions: List[Dict[str, Any]], market: Dict[str, Any]) -> Dict[str, Any]:
        up = down = 0.0
        for pos in positions:
            side = self._replay_side(pos.get("outcome"), pos.get("asset"), market)
            if side == "down":
                down += pos["pnl"]
            else:
                up += pos["pnl"]
        return {"up": round(up, 4), "down": round(down, 4), "total": round(up + down, 4)}

    def _replay_trades(self, wallet: str, market: Dict[str, Any], parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
        start = max(parsed["start_s"] - PRE_MARKET_SECONDS - 30, 1)
        end = parsed["start_s"] + parsed["minutes"] * 60 + 30
        raw = self.polymarket.get_trades(
            user=wallet,
            markets=[market["condition_id"]],
            taker_only=False,
            start=start,
            end=end,
            limit=1000,
        )
        taker_keys = None
        try:
            taker_raw = self.polymarket.get_trades(
                user=wallet,
                markets=[market["condition_id"]],
                taker_only=True,
                start=start,
                end=end,
                limit=1000,
            )
            taker_keys = {self._replay_trade_key(row) for row in taker_raw}
        except Exception:
            taker_keys = None
        trades = []
        seen = set()
        for trade in raw:
            asset = str(trade.get("asset") or "")
            key = self._replay_trade_key(trade)
            if key in seen:
                continue
            seen.add(key)
            if taker_keys is None:
                liquidity = None
            elif key in taker_keys:
                liquidity = "taker"
            else:
                liquidity = "maker"
            trades.append({
                "t": to_epoch_ms(trade.get("timestamp")),
                "side": str(trade.get("side") or ""),
                "price": float(trade.get("price") or 0),
                "size": float(trade.get("size") or 0),
                "usdcSize": float(trade.get("usdcSize") or 0),
                "outcome": self._replay_side(trade.get("outcome"), asset, market),
                "asset": asset,
                "transactionHash": trade.get("transactionHash") or "",
                "liquidity": liquidity,
            })
        trades.sort(key=lambda row: row["t"])
        return trades

    @staticmethod
    def _replay_trade_key(trade: Dict[str, Any]) -> tuple:
        return (
            str(trade.get("transactionHash") or trade.get("transaction_hash") or ""),
            str(trade.get("asset") or trade.get("token_id") or ""),
            str(trade.get("side") or "").upper(),
            round(float(trade.get("price") or 0), 8),
            round(float(trade.get("size") or 0), 8),
            int(to_epoch_ms(trade.get("timestamp"))),
        )

    @staticmethod
    def _replay_side(outcome, asset, market) -> str:
        name = str(outcome or "").strip().casefold()
        if name in {"down", "no"}:
            return "down"
        if name in {"up", "yes"}:
            return "up"
        if market:
            if str(asset) == str(market.get("down_token")):
                return "down"
            if str(asset) == str(market.get("up_token")):
                return "up"
        return "up"

    @staticmethod
    def _replay_market_sort_key(row: Dict[str, Any]):
        slug = str(row.get("slug") or "")
        try:
            return (-parse_crypto_minute_slug(slug)["start_s"], slug)
        except ValueError:
            return (0, (row.get("title") or "").lower(), slug)

    @staticmethod
    def _replay_query_matches(
        query: str,
        title: Optional[str],
        slug: Optional[str],
        event_slug: Optional[str] = None,
    ) -> bool:
        return replay_query_matches(query, title, slug, event_slug)

    def get_trader_transactions(
        self,
        wallet_address: str,
        *,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Get recent Polygon USDC transfers for a wallet."""
        if not wallet_address or not wallet_address.startswith("0x"):
            return {
                "transactions": [],
                "summary": {
                    "totalDeposited": 0,
                    "totalWithdrawn": 0,
                    "netFlow": 0,
                    "hasMore": False,
                },
            }

        cache_key = f"trader_transactions:v8:{wallet_address.lower()}:{limit}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return cast(Dict[str, Any], cached)

        result = polygonscan_service.get_usdc_transfers(wallet_address, limit=limit)
        if result.get("error") is None:
            _cache_set(cache_key, result)
        return result
