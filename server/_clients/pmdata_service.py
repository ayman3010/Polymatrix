"""PMData L2 quotes and books for crypto minute-market replay.

Replay reads local per-market parquet at
``server/backtesting/data/pmdata/polymarket/l2/{coin}/{timeframe}/{YYYY-MM-DD}/{slug}.parquet``.
There is no remote fallback.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[1] / "backtesting" / "data"
CRYPTO_MINUTE_SLUG = re.compile(r"^(btc|eth|sol|xrp)-updown-(5|15)m-(\d+)$")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HISTORY_COINS = ("btc", "eth", "sol", "xrp")
_HISTORY_FRAMES = ("5m", "15m")
PRE_MARKET_SECONDS = 120
POST_MARKET_SECONDS = 60
MAX_QUOTE_POINTS = 4000
MAX_TWAP_POINTS = 2000
QUOTE_CACHE_SECONDS = 900
UNCOVERED = "No historical quotes for this market (PMData L2 from 14 Aug 2026)"
CHAINLINK_PAIRS = {"btc": "BTCUSD", "eth": "ETHUSD", "sol": "SOLUSD"}
CHAINLINK_TWAP_PAIRS = CHAINLINK_PAIRS

QueryMarket = Callable[..., list[dict[str, Any]]]


def default_data_root() -> Path:
    return DATA_DIR / "pmdata"


def _market_day_path(slug: str, kind: str, *, root: Optional[Path] = None) -> Optional[Path]:
    try:
        parsed = parse_crypto_minute_slug(slug)
    except ValueError:
        return None
    day = datetime.fromtimestamp(parsed["start_s"], tz=timezone.utc).strftime("%Y-%m-%d")
    return (
        (root or default_data_root())
        / "polymarket"
        / kind
        / parsed["symbol"]
        / f"{parsed['minutes']}m"
        / day
        / f"{parsed['slug']}.parquet"
    )


def market_parquet_path(slug: str, *, root: Optional[Path] = None) -> Optional[Path]:
    return _market_day_path(slug, "l2", root=root)


def market_trades_parquet_path(slug: str, *, root: Optional[Path] = None) -> Optional[Path]:
    return _market_day_path(slug, "trades", root=root)


def recorder_data_root(root: Optional[Path] = None) -> Path:
    """Our box recorder converted to the PMData layout (scripts/recorder_to_pmdata.py), next to the PMData root."""
    return (root or default_data_root()).parent / "recorder_pmdata"


def market_data_source(slug: str, *, root: Optional[Path] = None) -> Optional[str]:
    """'pmdata' when PMData has the market's L2 file, else 'recorder' when the recorder fallback has it, else None."""
    path = market_parquet_path(slug, root=root)
    if path is None:
        return None
    if path.is_file():
        return "pmdata"
    fallback = market_parquet_path(slug, root=recorder_data_root(root))
    return "recorder" if fallback is not None and fallback.is_file() else None


def local_market_file(slug: str, kind: str, *, root: Optional[Path] = None) -> Optional[Path]:
    """The market's l2 or trades file from the source of its L2 file, so book and tape never mix sources."""
    source = market_data_source(slug, root=root)
    if source is None:
        return None
    path = _market_day_path(slug, kind, root=root if source == "pmdata" else recorder_data_root(root))
    return path if path is not None and path.is_file() else None


def local_market_parquet(slug: str, *, root: Optional[Path] = None) -> Optional[Path]:
    return local_market_file(slug, "l2", root=root)


def is_crypto_minute_slug(slug: str) -> bool:
    return bool(CRYPTO_MINUTE_SLUG.fullmatch((slug or "").strip().lower()))


def parse_crypto_minute_slug(slug: str) -> dict[str, Any]:
    match = CRYPTO_MINUTE_SLUG.fullmatch((slug or "").strip().lower())
    if not match:
        raise ValueError("Only BTC/ETH/SOL/XRP 5m and 15m up/down markets are supported")
    start_s = int(match[3])
    minutes = int(match[2])
    return {
        "slug": match.group(0),
        "symbol": match[1],
        "minutes": minutes,
        "start_s": start_s,
        "start_us": start_s * 1_000_000,
        "end_us": start_s * 1_000_000 + minutes * 60_000_000,
        "chart_start_us": start_s * 1_000_000 - PRE_MARKET_SECONDS * 1_000_000,
    }


# One directory listing per (coin, timeframe, day) in place of one stat() per
# market. A wallet with thousands of minute markets otherwise does thousands of
# stat() calls on the archive drive for one search, which takes over a minute
# when the archive is on an external disk.
COVERAGE_INDEX_SECONDS = 300
_coverage_lock = threading.Lock()
_coverage_index: dict[Path, tuple[float, frozenset[str]]] = {}


def _covered_slugs_in_dir(day_dir: Path) -> frozenset[str]:
    now = time.monotonic()
    with _coverage_lock:
        entry = _coverage_index.get(day_dir)
        if entry is not None and entry[0] > now:
            return entry[1]
    try:
        slugs = frozenset(p.stem for p in day_dir.iterdir() if p.suffix == ".parquet")
    except OSError:
        slugs = frozenset()
    with _coverage_lock:
        if len(_coverage_index) >= 4096:
            _coverage_index.clear()
        _coverage_index[day_dir] = (now + COVERAGE_INDEX_SECONDS, slugs)
    return slugs


def archive_covers_slug(slug: str, *, root: Optional[Path] = None) -> bool:
    path = market_parquet_path(slug, root=root)
    if path is None:
        return False
    if path.stem in _covered_slugs_in_dir(path.parent):
        return True
    fallback = market_parquet_path(slug, root=recorder_data_root(root))
    return fallback is not None and fallback.stem in _covered_slugs_in_dir(fallback.parent)


def replay_query_matches(
    query: str,
    title: Optional[str],
    slug: Optional[str],
    event_slug: Optional[str] = None,
) -> bool:
    """Substring match on title/slug, same as the positions table."""
    needle = (query or "").strip().lower()
    if not needle:
        return False
    fields = [
        (title or "").strip().lower(),
        (slug or "").strip().lower(),
        (event_slug or "").strip().lower(),
    ]
    return any(
        needle in field or needle in field.replace("-", " ")
        for field in fields
        if field
    )


def to_epoch_ms(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp() * 1000)
    if isinstance(value, (int, float)):
        numeric = int(value)
        return numeric if numeric > 10_000_000_000 else numeric * 1000
    return 0


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _e18_usd(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text or text.lower() == "none":
        return None
    try:
        return float(Decimal(text) / Decimal(10**18))
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def chainlink_feed_paths(
    symbol: str,
    start_s: int,
    end_s: int,
    feed: str,
    *,
    root: Optional[Path] = None,
) -> list[Path]:
    pair = CHAINLINK_PAIRS.get((symbol or "").strip().lower())
    if not pair or feed not in {"spot", "twap60"}:
        return []
    start_day = datetime.fromtimestamp(start_s, tz=timezone.utc).date()
    end_day = datetime.fromtimestamp(max(end_s, start_s), tz=timezone.utc).date()
    base = (root or default_data_root()) / "chainlink" / feed / pair
    # A day PMData lacks falls back to the box Chainlink RTDS log (scripts/rtds_to_pmdata_chainlink.py).
    fallback = recorder_data_root(root) / "chainlink" / feed / pair
    paths: list[Path] = []
    current = start_day
    while current <= end_day:
        name = f"{current.strftime('%Y-%m-%d')}.parquet"
        for path in (base / name, fallback / name):
            if path.is_file():
                paths.append(path)
                break
        current += timedelta(days=1)
    return paths


def chainlink_twap60_paths(
    symbol: str,
    start_s: int,
    end_s: int,
    *,
    root: Optional[Path] = None,
) -> list[Path]:
    return chainlink_feed_paths(symbol, start_s, end_s, "twap60", root=root)


def _levels_from_arrays(prices: Any, sizes: Any) -> list[dict[str, float]]:
    if prices is None or sizes is None:
        return []
    levels = []
    for price, size in zip(list(prices), list(sizes)):
        price_f, size_f = _as_float(price), _as_float(size)
        if price_f is None or size_f is None or size_f <= 0 or not 0 < price_f < 1:
            continue
        levels.append({"price": price_f, "size": size_f})
    return levels


def _levels(raw: Any) -> list[dict[str, float]]:
    levels = []
    if raw is None:
        return levels
    if isinstance(raw, str):
        import json
        raw = json.loads(raw)
    for item in raw or []:
        if isinstance(item, dict):
            price, size = item.get("price"), item.get("size")
        else:
            price, size = item[0], item[1]
        price_f, size_f = _as_float(price), _as_float(size)
        if price_f is None or size_f is None or size_f <= 0 or not 0 < price_f < 1:
            continue
        levels.append({"price": price_f, "size": size_f})
    return levels


def quote_from_row(row: dict[str, Any]) -> Optional[dict[str, Any]]:
    bid = _as_float(row.get("best_bid"))
    ask = _as_float(row.get("best_ask"))
    if bid == 0:
        bid = None
    if ask == 0:
        ask = None
    bids = _levels_from_arrays(row.get("bid_prices"), row.get("bid_sizes")) or _levels(row.get("bids"))
    asks = _levels_from_arrays(row.get("ask_prices"), row.get("ask_sizes")) or _levels(row.get("asks"))
    if bid is None and bids:
        bid = max(level["price"] for level in bids)
    if ask is None and asks:
        ask = min(level["price"] for level in asks)
    if bid is None and ask is None:
        return None
    if bid is not None and ask is not None:
        mid = (bid + ask) / 2
        spread = ask - bid
    elif bid is not None:
        mid, spread = bid, None
    else:
        mid, spread = ask, None
    return {
        "t": to_epoch_ms(row.get("timestamp") or row.get("local_timestamp")),
        "bestBid": bid,
        "bestAsk": ask,
        "mid": mid,
        "spread": spread,
    }


def invert_book(bids: list[dict[str, float]], asks: list[dict[str, float]]):
    down_asks = [{"price": 1 - level["price"], "size": level["size"]} for level in bids]
    down_bids = [{"price": 1 - level["price"], "size": level["size"]} for level in asks]
    down_bids.sort(key=lambda row: row["price"], reverse=True)
    down_asks.sort(key=lambda row: row["price"])
    return down_bids, down_asks


_ALIGN_TICK = 0.006
# Data API stamps are coarse and can lag the tape by tens of seconds, but a
# multi-minute lookback will snap onto an earlier coincidental BBO touch.
_ALIGN_LOOKBACK_MS = 60_000
_ALIGN_LOOKAHEAD_MS = 5_000


def _outcome_key(value: Any) -> str:
    name = str(value or "").strip().lower()
    return "down" if name in {"down", "no"} else "up"


def _displayed_bid_ask(quote: dict[str, Any], outcome: str) -> tuple[Optional[float], Optional[float]]:
    bid = quote.get("bestBid")
    ask = quote.get("bestAsk")
    if outcome != "down":
        return bid, ask
    return (None if ask is None else 1 - ask, None if bid is None else 1 - bid)


def _quote_price_error(quote: dict[str, Any], outcome: str, price: float) -> float:
    bid, ask = _displayed_bid_ask(quote, outcome)
    errors = [abs(level - price) for level in (bid, ask) if level is not None]
    return min(errors) if errors else 1.0


def _nearest_by_time(rows: list[dict[str, Any]], target: int) -> Optional[dict[str, Any]]:
    if not rows:
        return None
    return min(rows, key=lambda row: abs(int(row["t"]) - target))


def align_trades_to_market(
    trades: list[dict[str, Any]],
    quotes: list[dict[str, Any]],
    tape: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Move Data API fills onto the PMData time when that price actually traded.

    User fills only have whole-second timestamps and can lag the tape by tens of
    seconds. The chart uses millisecond L2/tape times, so a 64¢ fill stamped at
    23:13:04 would sit on a 90¢ book. Snap backward to the last matching print
    or BBO, and keep the API clock as reportedT.
    """
    tape = tape or []
    for trade in trades:
        reported = int(trade["t"])
        trade.setdefault("reportedT", reported)
        aligned = _align_one_fill(trade, quotes, tape)
        if aligned is None or aligned == reported:
            trade["alignedDeltaMs"] = 0
            continue
        trade["t"] = aligned
        trade["alignedDeltaMs"] = reported - aligned
    trades.sort(key=lambda row: (int(row["t"]), str(row.get("outcome") or ""), float(row.get("size") or 0)))
    return trades


def _align_one_fill(trade: dict[str, Any], quotes: list[dict[str, Any]], tape: list[dict[str, Any]]) -> Optional[int]:
    reported = int(trade["reportedT"] if trade.get("reportedT") is not None else trade["t"])
    price = _as_float(trade.get("price"))
    if price is None:
        return None
    outcome = _outcome_key(trade.get("outcome"))
    start, end = reported - _ALIGN_LOOKBACK_MS, reported + _ALIGN_LOOKAHEAD_MS
    size = _as_float(trade.get("size")) or 0.0

    prints = [
        row for row in tape
        if start <= int(row["t"]) <= end
        and _outcome_key(row.get("outcome")) == outcome
        and abs(float(row.get("price") or 0) - price) <= _ALIGN_TICK
    ]
    if prints:
        sized = [
            row for row in prints
            if size > 0 and abs(float(row.get("size") or 0) - size) <= max(0.5, size * 0.02)
        ]
        chosen = _nearest_by_time(sized, reported) if sized else None
        if chosen is None:
            earlier = [row for row in prints if int(row["t"]) <= reported]
            chosen = max(earlier, key=lambda row: int(row["t"])) if earlier else _nearest_by_time(prints, reported)
        if chosen is not None:
            return int(chosen["t"])

    window = [row for row in quotes if start <= int(row["t"]) <= end]
    if not window:
        return None
    here = _nearest_by_time(quotes, reported)
    here_err = _quote_price_error(here, outcome, price) if here else 1.0
    if here_err <= _ALIGN_TICK:
        return None
    matches = [row for row in window if _quote_price_error(row, outcome, price) <= _ALIGN_TICK]
    if matches:
        earlier = [row for row in matches if int(row["t"]) <= reported]
        chosen = max(earlier, key=lambda row: int(row["t"])) if earlier else _nearest_by_time(matches, reported)
        return int(chosen["t"]) if chosen else None
    best = min(window, key=lambda row: (_quote_price_error(row, outcome, price), -int(row["t"])))
    if _quote_price_error(best, outcome, price) < here_err - 0.02:
        return int(best["t"])
    return None


def attach_quotes(trades: list[dict[str, Any]], quotes: list[dict[str, Any]], max_delta_ms: int = 5_000):
    if not quotes:
        for trade in trades:
            trade.update({"bestBid": None, "bestAsk": None, "mid": None, "spread": None, "quoteDeltaMs": None})
        return trades
    times = [row["t"] for row in quotes]
    for trade in trades:
        target = int(trade["t"])
        lo, hi = 0, len(times) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if times[mid] < target:
                lo = mid + 1
            else:
                hi = mid
        idx = lo
        if idx > 0 and abs(times[idx - 1] - target) <= abs(times[idx] - target):
            idx -= 1
        quote = quotes[idx]
        delta = abs(quote["t"] - target)
        if delta > max_delta_ms:
            trade.update({"bestBid": None, "bestAsk": None, "mid": None, "spread": None, "quoteDeltaMs": delta})
            continue
        trade["bestBid"] = quote.get("bestBid")
        trade["bestAsk"] = quote.get("bestAsk")
        trade["mid"] = quote.get("mid")
        trade["spread"] = quote.get("spread")
        trade["quoteDeltaMs"] = delta
    return trades


SETTLEMENT_TOLERANCE_MS = 1000


def price_at(points: list[dict[str, Any]], target_ms: int, tolerance_ms: int = SETTLEMENT_TOLERANCE_MS) -> Optional[float]:
    best: Optional[float] = None
    best_delta = tolerance_ms + 1
    for row in points:
        price = row.get("price")
        stamp = row.get("t")
        if price is None or stamp is None:
            continue
        delta = abs(int(stamp) - int(target_ms))
        if delta < best_delta:
            best_delta = delta
            best = float(price)
    return best if best_delta <= tolerance_ms else None


def downsample_quotes(quotes: list[dict[str, Any]], limit: int = MAX_QUOTE_POINTS, keep_ts: Optional[set[int]] = None):
    if len(quotes) <= limit:
        return quotes
    keep = keep_ts or set()
    must = [row for row in quotes if row["t"] in keep]
    rest = [row for row in quotes if row["t"] not in keep]
    budget = max(limit - len(must), 0)
    if budget and rest:
        step = max(1, (len(rest) + budget - 1) // budget)
        rest = rest[::step]
    combined = {row["t"]: row for row in must + rest}
    return [combined[t] for t in sorted(combined)]


def pad_quotes_to_window(quotes: list[dict[str, Any]], start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    if not quotes:
        return quotes
    padded = [dict(row) for row in quotes]
    if padded[0]["t"] > start_ms:
        padded.insert(0, {**padded[0], "t": start_ms})
    if padded[-1]["t"] < end_ms:
        padded.append({**padded[-1], "t": end_ms})
    return padded


class PMDataService:
    def __init__(self, query_hour: Optional[QueryMarket] = None, data_root: Optional[Path] = None):
        self._query_hour = query_hour
        self._data_root = Path(data_root) if data_root is not None else default_data_root()
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._lock = threading.RLock()
        self._connection = None

    def quotes_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        slug = market["slug"]
        cache_key = f"{slug}:pre{PRE_MARKET_SECONDS}:post{POST_MARKET_SECONDS}"
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and now - cached[0] < QUOTE_CACHE_SECONDS:
                return cached[1]
        rows = self._scan(market, event_type="quotes")
        quotes = []
        for row in rows:
            quote = quote_from_row(row)
            if quote:
                quotes.append(quote)
        quotes.sort(key=lambda row: row["t"])
        deduped = []
        for row in quotes:
            if deduped and deduped[-1]["t"] == row["t"]:
                deduped[-1] = row
            else:
                deduped.append(row)
        with self._lock:
            self._cache[cache_key] = (now, deduped)
        return deduped

    def closest_book(self, market: dict[str, Any], ts_ms: int) -> dict[str, Any]:
        rows = self._scan(market, event_type="book")
        if not rows:
            raise LookupError("No order-book snapshots in PMData for this market")
        best = None
        best_delta = None
        for row in rows:
            stamp = to_epoch_ms(row.get("timestamp") or row.get("local_timestamp"))
            delta = abs(stamp - ts_ms)
            if best_delta is None or delta < best_delta:
                best = row
                best_delta = delta
        bids = _levels_from_arrays(best.get("bid_prices"), best.get("bid_sizes")) or _levels(best.get("bids"))
        asks = _levels_from_arrays(best.get("ask_prices"), best.get("ask_sizes")) or _levels(best.get("asks"))
        bids.sort(key=lambda row: row["price"], reverse=True)
        asks.sort(key=lambda row: row["price"])
        return {
            "t": to_epoch_ms(best.get("timestamp") or best.get("local_timestamp")),
            "deltaMs": best_delta,
            "bids": bids,
            "asks": asks,
        }

    def tape_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        path = local_market_file(market["slug"], "trades", root=self._data_root)
        if path is None:
            return []
        start_dt = datetime.fromtimestamp(
            (int(market["start_us"]) - PRE_MARKET_SECONDS * 1_000_000) / 1_000_000, timezone.utc
        )
        end_dt = datetime.fromtimestamp(
            (int(market["end_us"]) + POST_MARKET_SECONDS * 1_000_000) / 1_000_000, timezone.utc
        )
        rows = self._fetch_parquet(
            "SELECT timestamp, outcome, price, size, side FROM read_parquet(?) "
            "WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp",
            [str(path), start_dt.replace(tzinfo=None), end_dt.replace(tzinfo=None)],
        )
        tape = []
        for row in rows:
            stamp = to_epoch_ms(row.get("timestamp"))
            price = _as_float(row.get("price"))
            if not stamp or price is None:
                continue
            tape.append({
                "t": stamp,
                "outcome": _outcome_key(row.get("outcome")),
                "price": price,
                "size": _as_float(row.get("size")) or 0.0,
                "side": str(row.get("side") or ""),
            })
        return tape

    def twap60_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        points = self._chainlink_usd_for_market(market, "twap60")
        start_ms, end_ms = self._market_bounds_ms(market)
        keep = self._keep_settlement_and_tail(points, start_ms, end_ms)
        return downsample_quotes(points, limit=MAX_TWAP_POINTS, keep_ts=keep or None)

    def spot_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        points = self._chainlink_usd_for_market(market, "spot")
        start_ms, end_ms = self._market_bounds_ms(market)
        keep = self._keep_settlement_and_tail(points, start_ms, end_ms)
        return downsample_quotes(points, limit=MAX_TWAP_POINTS, keep_ts=keep or None)

    def binance_spot_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        """Binance spot price changes over the chart window. Empty when the recorder has no file."""
        slug = str(market.get("slug") or "")
        try:
            parsed = parse_crypto_minute_slug(slug)
        except ValueError:
            return []
        symbol = str(parsed["symbol"])
        start_s = int(market.get("start_us") or parsed["start_us"]) // 1_000_000
        end_s = int(market.get("end_us") or parsed["end_us"]) // 1_000_000
        chart_start_ms = (start_s - PRE_MARKET_SECONDS) * 1000
        chart_end_ms = (end_s + POST_MARKET_SECONDS) * 1000
        cache_key = f"binance:{symbol}:{chart_start_ms}:{chart_end_ms}"
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and now - cached[0] < QUOTE_CACHE_SECONDS:
                return cached[1]
        try:
            try:
                from backtesting.infra.binance import chart_spot
            except ImportError:
                from server.backtesting.infra.binance import chart_spot
            points = chart_spot(symbol, chart_start_ms, chart_end_ms)
        except Exception:
            points = []
        keep = self._keep_settlement_and_tail(points, start_s * 1000, end_s * 1000)
        points = downsample_quotes(points, limit=MAX_TWAP_POINTS, keep_ts=keep or None)
        with self._lock:
            self._cache[cache_key] = (now, points)
        return points

    def coinbase_spot_for_market(self, market: dict[str, Any]) -> list[dict[str, Any]]:
        """Coinbase spot price changes over the chart window, same clock and sampling as Binance. Empty without a file."""
        slug = str(market.get("slug") or "")
        try:
            parsed = parse_crypto_minute_slug(slug)
        except ValueError:
            return []
        symbol = str(parsed["symbol"])
        start_s = int(market.get("start_us") or parsed["start_us"]) // 1_000_000
        end_s = int(market.get("end_us") or parsed["end_us"]) // 1_000_000
        chart_start_ms = (start_s - PRE_MARKET_SECONDS) * 1000
        chart_end_ms = (end_s + POST_MARKET_SECONDS) * 1000
        cache_key = f"coinbase:{symbol}:{chart_start_ms}:{chart_end_ms}"
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and now - cached[0] < QUOTE_CACHE_SECONDS:
                return cached[1]
        try:
            try:
                from backtesting.infra.coinbase import chart_spot
            except ImportError:
                from server.backtesting.infra.coinbase import chart_spot
            points = chart_spot(symbol, chart_start_ms, chart_end_ms)
        except Exception:
            points = []
        keep = self._keep_settlement_and_tail(points, start_s * 1000, end_s * 1000)
        points = downsample_quotes(points, limit=MAX_TWAP_POINTS, keep_ts=keep or None)
        with self._lock:
            self._cache[cache_key] = (now, points)
        return points

    def _history_roots(self) -> tuple[Path, Path]:
        return self._data_root, recorder_data_root(self._data_root)

    def history_catalog(self) -> dict[str, Any]:
        """Coins, frames, and UTC days that have an L2 book on disk (PMData or the recorder fallback)."""
        series: list[dict[str, Any]] = []
        for coin in _HISTORY_COINS:
            for frame in _HISTORY_FRAMES:
                days: set[str] = set()
                for root in self._history_roots():
                    base = root / "polymarket" / "l2" / coin / frame
                    try:
                        days.update(p.name for p in base.iterdir() if p.is_dir() and _DAY_RE.fullmatch(p.name))
                    except OSError:
                        continue
                if days:
                    series.append({"coin": coin, "frame": frame, "days": sorted(days, reverse=True)})
        return {"series": series}

    def history_markets(self, coin: str, frame: str, day: str) -> list[str]:
        """Slugs in one day folder, newest window first."""
        coin = str(coin or "").lower()
        frame = str(frame or "").lower()
        day = str(day or "")
        if coin not in _HISTORY_COINS or frame not in _HISTORY_FRAMES or not _DAY_RE.fullmatch(day):
            raise ValueError("bad history query")
        slugs: set[str] = set()
        for root in self._history_roots():
            base = root / "polymarket" / "l2" / coin / frame / day
            try:
                slugs.update(p.stem for p in base.iterdir() if p.suffix == ".parquet" and is_crypto_minute_slug(p.stem))
            except OSError:
                continue
        return sorted(slugs, key=lambda slug: int(parse_crypto_minute_slug(slug)["start_s"]), reverse=True)

    def history_chart(self, slug: str) -> dict[str, Any]:
        """Replay-shaped book for one archived window. No fills, so P&L stays empty."""
        parsed = parse_crypto_minute_slug(slug)
        slug = str(parsed["slug"])
        source = market_data_source(slug, root=self._data_root)
        if source is None:
            raise LookupError(slug)
        market = {"slug": slug, "start_us": parsed["start_us"], "end_us": parsed["end_us"]}
        quotes = self.quotes_for_market(market)
        if not quotes:
            raise LookupError(slug)
        start_ms = int(parsed["start_us"]) // 1000
        end_ms = int(parsed["end_us"]) // 1000
        quotes = downsample_quotes(quotes, limit=MAX_QUOTE_POINTS)
        quotes = pad_quotes_to_window(
            quotes, start_ms - PRE_MARKET_SECONDS * 1000, end_ms + POST_MARKET_SECONDS * 1000,
        )

        def series(method) -> list[dict[str, Any]]:
            try:
                return method(market)
            except Exception:
                return []

        try:
            open_price, close_price = self.settlement_prices_for_market(market)
        except Exception:
            open_price, close_price = None, None
        return {
            "market": {
                "slug": slug, "title": slug, "conditionId": "", "startMs": start_ms, "endMs": end_ms,
                "openPrice": open_price, "closePrice": close_price, "windowSeconds": int(parsed["minutes"]) * 60,
                "upTokenId": "", "downTokenId": "", "closed": True,
            },
            "trades": [],
            "quotes": quotes,
            "spot": series(self.spot_for_market),
            "twap": series(self.twap60_for_market),
            "binance": series(self.binance_spot_for_market),
            "coinbase": series(self.coinbase_spot_for_market),
            "pnl": {"total": 0.0, "up": 0.0, "down": 0.0, "upShares": 0.0, "downShares": 0.0},
            "coverage": "full",
            "source": "Recorder" if source == "recorder" else "PMData",
        }

    def settlement_prices_for_market(self, market: dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
        start_ms, end_ms = self._market_bounds_ms(market)
        if start_ms is None or end_ms is None:
            return None, None
        points = self._chainlink_usd_for_market(market, "twap60")
        return price_at(points, start_ms), price_at(points, end_ms)

    def _market_bounds_ms(self, market: dict[str, Any]) -> tuple[Optional[int], Optional[int]]:
        slug = str(market.get("slug") or "")
        try:
            parsed = parse_crypto_minute_slug(slug)
        except ValueError:
            return None, None
        start_s = int(market.get("start_us") or parsed["start_us"]) // 1_000_000
        end_s = int(market.get("end_us") or parsed["end_us"]) // 1_000_000
        return start_s * 1000, end_s * 1000

    def _keep_settlement_and_tail(self, points, start_ms, end_ms):
        keep: set[int] = set()
        if not points:
            return keep
        for target in (start_ms, end_ms):
            if target is None:
                continue
            nearest = min(points, key=lambda row: abs(int(row["t"]) - target))
            if abs(int(nearest["t"]) - target) <= SETTLEMENT_TOLERANCE_MS:
                keep.add(int(nearest["t"]))
        if end_ms is None:
            return keep
        chart_end_ms = end_ms + POST_MARKET_SECONDS * 1000
        for row in points:
            stamp = int(row["t"])
            if end_ms <= stamp <= chart_end_ms:
                keep.add(stamp)
        return keep

    def _chainlink_usd_for_market(self, market: dict[str, Any], feed: str) -> list[dict[str, Any]]:
        slug = str(market.get("slug") or "")
        try:
            parsed = parse_crypto_minute_slug(slug)
        except ValueError:
            return []
        start_s = int(market.get("start_us") or parsed["start_us"]) // 1_000_000
        end_s = int(market.get("end_us") or parsed["end_us"]) // 1_000_000
        chart_start_s = start_s - PRE_MARKET_SECONDS
        chart_end_s = end_s + POST_MARKET_SECONDS
        paths = chainlink_feed_paths(parsed["symbol"], chart_start_s, chart_end_s, feed, root=self._data_root)
        if not paths:
            return []
        start_dt = datetime.fromtimestamp(chart_start_s, timezone.utc).replace(tzinfo=None)
        end_dt = datetime.fromtimestamp(chart_end_s, timezone.utc).replace(tzinfo=None)
        rows: list[dict[str, Any]] = []
        for path in paths:
            rows.extend(
                self._fetch_parquet(
                    "SELECT observationsTimestamp AS timestamp, price FROM read_parquet(?) "
                    "WHERE observationsTimestamp >= ? AND observationsTimestamp <= ? "
                    "ORDER BY observationsTimestamp",
                    [str(path), start_dt, end_dt],
                )
            )
        points = []
        for row in rows:
            stamp = to_epoch_ms(row.get("timestamp"))
            price = _e18_usd(row.get("price"))
            if not stamp or price is None:
                continue
            points.append({"t": stamp, "price": price})
        points.sort(key=lambda row: row["t"])
        deduped = []
        for row in points:
            if deduped and deduped[-1]["t"] == row["t"]:
                deduped[-1] = row
            else:
                deduped.append(row)
        return deduped

    def _scan(self, market: dict[str, Any], *, event_type: str) -> list[dict[str, Any]]:
        if self._query_hour is not None:
            try:
                return self._query_hour(market=market, event_type=event_type)
            except TypeError:
                return self._query_hour()
        path = local_market_parquet(market["slug"], root=self._data_root)
        if path is None:
            raise LookupError(UNCOVERED)
        if event_type == "book":
            kinds = ("book",)
        else:
            kinds = ("price_change", "book")
        start_dt = datetime.fromtimestamp(
            (int(market["start_us"]) - PRE_MARKET_SECONDS * 1_000_000) / 1_000_000, timezone.utc
        )
        end_dt = datetime.fromtimestamp(
            (int(market["end_us"]) + POST_MARKET_SECONDS * 1_000_000) / 1_000_000, timezone.utc
        )
        placeholders = ",".join(["?"] * len(kinds))
        sql = (
            "SELECT timestamp, local_timestamp, event_type, best_bid, best_ask, "
            "bid_prices, bid_sizes, ask_prices, ask_sizes "
            f"FROM read_parquet(?) WHERE event_type IN ({placeholders}) "
            "AND timestamp >= ? AND timestamp < ? ORDER BY timestamp"
        )
        return self._fetch_parquet(sql, [str(path), *kinds, start_dt.replace(tzinfo=None), end_dt.replace(tzinfo=None)])

    def _fetch_parquet(self, sql: str, parameters: list[Any]) -> list[dict[str, Any]]:
        con = self._duckdb()
        with self._lock:
            cursor = con.execute(sql, parameters)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def _duckdb(self):
        if self._connection is None:
            import duckdb
            self._connection = duckdb.connect()
        return self._connection


pmdata_service = PMDataService()
