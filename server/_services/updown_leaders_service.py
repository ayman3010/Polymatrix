"""Up/Down leaders: wallets ranked on their crypto Up/Down results alone.

Polymarket's crypto leaderboard mixes every crypto market and says nothing about style
or consistency. This service scans the leaderboard's wallets in the background, pulls
only their Up/Down positions, and scores them over rolling windows.

/closed-positions only lists tokens that were sold or redeemed. Losing tokens pay
nothing, so wallets rarely redeem them and they never show up there, while /positions
keeps them. Every figure here adds the resolved tokens still held (winners and losers);
without them a bot that never redeems would read as a near-perfect win rate.

PnL is net of taker fees. Held tokens already carry their entry fee, but closed rows are
gross of it, so a fee is estimated for them (see ``apply_taker_fees``). Maker rebates and
rewards are paid separately and are not counted in those figures.

Each wallet also gets a 30-day daily record from Polymarket's own PnL series (see
``build_daily_record``): every market it trades, after fees and with rebates and rewards,
and not limited to the newest 2,000 positions.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from _clients.polymarket_api_service import PolymarketAPIService
from _services.trader_service import TraderService, _market_end_ms, _market_series, _series_kind
from _services.trader_snapshot import normalize_timestamp_ms

logger = logging.getLogger(__name__)

DAY_MS = 86_400_000
TITLE_FILTER = "Up or Down"
UPDOWN_KINDS = {"5m", "15m", "1h", "4h", "daily"}
WINDOWS = {"1d": 1, "7d": 7, "30d": 30}
FRAMES: Dict[str, Optional[set]] = {
    "all": None,
    "5m": {"5m"},
    "15m": {"15m"},
    "hourly": {"1h", "4h", "daily"},
}
SORTS = ("pnl", "pnlPerDay", "roi", "winRate", "markets", "consistency", "record")
LEADERBOARD_PERIODS = ("DAY", "WEEK", "MONTH", "ALL")
LEADERBOARD_PAGE = 50
CANDIDATES_PER_PERIOD = 100
PAGE_SIZE = 50
# 2,000 newest closed rows per wallet; hyperactive bots then cover only part of a window,
# which every stats block reports through coveredDays / partial.
MAX_CLOSED_PAGES = 40
# Unredeemed tokens are fetched newest market first and only back to the scanned window, so a bot
# sitting on tens of thousands of old losers costs a few pages. The cap bounds the worst case.
HELD_PAGE_SIZE = 500
MAX_HELD_PAGES = 40
HELD_DATE_SLACK_MS = 2 * 86_400_000  # a position's endDate has day resolution
SCAN_WORKERS = 5
DAILY_DAYS = 30
DAILY_ATTEMPTS = 2
PROFILE_FRESH_SECONDS = 20 * 60
EMPTY_PROFILE_FRESH_SECONDS = 6 * 3600
SCAN_STALE_SECONDS = 30 * 60
SCAN_RETRY_SECONDS = 60
# Taker fee per share at price p is TAKER_FEE_RATE * p * (1 - p); makers pay none.
TAKER_FEE_RATE = 0.07
RESOLVED_LOSER_PRICE = 0.01
RESOLVED_WINNER_PRICE = 0.99
LATE_PRICE = 0.90
BLOCKS = 4
PARTIAL_TOLERANCE_MS = 3_600_000
LEADERS_LIMIT_MAX = 200
# Bump when a profile's contents change meaning; older rows are ignored and rescanned.
PROFILE_VERSION = 2


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _identity(position: Dict[str, Any]) -> Tuple[str, str]:
    token = position.get("asset") or position.get("outcomeIndex")
    return str(position.get("conditionId") or "").lower(), str(token if token is not None else "")


def _end_ms(position: Dict[str, Any]) -> int:
    """When the market ends: exact from the slug, else the row's own date fields."""
    return (
        _market_end_ms(position.get("slug"))
        or normalize_timestamp_ms(position.get("endDate"))
        or normalize_timestamp_ms(position.get("timestamp"))
    )


def _leg(position: Dict[str, Any], pnl: float, fee: float = 0.0, fee_est: float = 0.0) -> Optional[Dict[str, Any]]:
    kind = _series_kind(_market_series(str(position.get("slug") or "")))
    market = str(position.get("conditionId") or "")
    if kind not in UPDOWN_KINDS or not market:
        return None
    price = _num(position.get("avgPrice"))
    bought = _num(position.get("totalBought")) or _num(position.get("size"))
    token = position.get("asset") or position.get("outcomeIndex")
    return {
        "market": market,
        "token": str(token if token is not None else ""),
        "pnl": pnl,
        "fee": fee,          # already deducted from pnl
        "feeEst": fee_est,   # what a taker would have paid; deducted by apply_taker_fees
        "price": price,
        "cost": price * bought,
        "end": _end_ms(position),
        "kind": kind,
    }


def collect_legs(
    closed: List[Dict[str, Any]], opened: List[Dict[str, Any]], now_ms: int
) -> List[Dict[str, Any]]:
    """One leg per Up/Down token with a settled result: closed rows plus resolved holdings."""
    seen = set()
    legs = []
    for position in closed:
        key = _identity(position)
        if key in seen:  # overlapping pages repeat rows when positions close mid-scan
            continue
        seen.add(key)
        price, bought = _num(position.get("avgPrice")), _num(position.get("totalBought"))
        leg = _leg(position, _num(position.get("realizedPnl")), fee_est=bought * TAKER_FEE_RATE * price * (1 - price))
        if leg:
            legs.append(leg)
    for position in opened:
        key = _identity(position)
        end = _end_ms(position)
        price = _num(position.get("curPrice"))
        if key in seen or not 0 < end < now_ms:
            continue
        if RESOLVED_LOSER_PRICE < price < RESOLVED_WINNER_PRICE:  # not settled yet
            continue
        seen.add(key)
        # For a held token cashPnl is the mark-to-market part and realizedPnl what earlier
        # sells or merges banked; the two together are the token's whole result.
        # The row's realizedPnl is minus its entry fee, so the total is already net of fees.
        leg = _leg(
            position,
            _num(position.get("cashPnl")) + _num(position.get("realizedPnl")),
            fee=_num(position.get("entryFeesUsdc")),
        )
        if leg:
            legs.append(leg)
    return legs


def apply_taker_fees(legs: List[Dict[str, Any]], taker_share: Optional[float]) -> None:
    """Charge closed legs the taker fee they probably paid; closed rows are reported gross of fees.

    Only a taker pays, so the estimate is scaled by the wallet's share of taker fills
    (all of it when that is unknown, which errs toward understating profit).
    """
    share = 1.0 if taker_share is None else min(max(taker_share, 0.0), 1.0)
    for leg in legs:
        if leg.get("feeEst"):
            leg["fee"] = leg["feeEst"] * share
            leg["pnl"] -= leg["fee"]
            leg["feeEst"] = 0.0


def build_stats(legs: List[Dict[str, Any]], covered_days: float, partial: bool) -> Optional[Dict[str, Any]]:
    """Per-market results of a wallet's legs: an Up/Down pair counts as one market."""
    markets: Dict[str, Dict[str, Any]] = {}
    for leg in legs:
        market = markets.setdefault(leg["market"], {"pnl": 0.0, "end": 0, "tokens": set()})
        market["pnl"] += leg["pnl"]
        market["end"] = max(market["end"], leg["end"])
        market["tokens"].add(leg["token"])
    count = len(markets)
    if not count:
        return None
    ordered = sorted(markets.values(), key=lambda m: m["end"])
    pnls = [m["pnl"] for m in ordered]
    total = sum(pnls)
    cost = sum(leg["cost"] for leg in legs)
    wins = [x for x in pnls if x > 0]
    gross_win, gross_loss = sum(wins), -sum(x for x in pnls if x < 0)
    mean = total / count
    std = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (count - 1)) if count > 1 else 0.0

    peak = equity = drawdown = 0.0
    for x in pnls:
        equity += x
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

    # Chronological blocks of equal market count: how many of them were profitable.
    blocks = positive = None
    if count >= BLOCKS * 2:
        size = count // BLOCKS
        blocks = [
            round(sum(pnls[i * size:(i + 1) * size if i < BLOCKS - 1 else count]), 2)
            for i in range(BLOCKS)
        ]
        positive = sum(1 for b in blocks if b > 0)

    return {
        "pnl": round(total, 2),
        "pnlPerDay": round(total / covered_days, 2) if covered_days > 0 else None,
        "fees": round(sum(leg.get("fee", 0.0) for leg in legs), 2),
        "cost": round(cost, 2),
        "roi": round(total / cost, 4) if cost > 0 else None,
        "markets": count,
        "marketsPerDay": round(count / covered_days, 1) if covered_days > 0 else None,
        "winRate": round(len(wins) / count, 4),
        "profitFactor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "pnlPerMarket": round(mean, 2),
        # mean / standard error of per-market PnL: high only when profit is steady, not one lucky bet.
        "tStat": round(mean / (std / math.sqrt(count)), 2) if std > 0 else None,
        "avgEntry": round(sum(leg["price"] * leg["cost"] for leg in legs) / cost, 4) if cost > 0 else None,
        "lateShare": round(sum(leg["cost"] for leg in legs if leg["price"] >= LATE_PRICE) / cost, 4) if cost > 0 else None,
        "bothSides": round(sum(1 for m in ordered if len(m["tokens"]) > 1) / count, 4),
        "bestWin": round(max(pnls), 2),
        "worstLoss": round(min(pnls), 2),
        "maxDrawdown": round(drawdown, 2),
        "blocks": blocks,
        "positiveBlocks": positive,
        "coveredDays": round(covered_days, 2),
        "partial": partial,
    }


def style_of(stats: Dict[str, Any]) -> str:
    """Rough read of how a wallet trades, from entry prices and two-sidedness (heuristic)."""
    if stats["bothSides"] >= 0.6:
        return "two-sided"
    if (stats["lateShare"] or 0) >= 0.4:
        return "late-favorite"
    if stats["avgEntry"] is not None and stats["avgEntry"] <= 0.35:
        return "longshot"
    return "directional"


def windowed_stats(legs: List[Dict[str, Any]], now_ms: int, floor_ms: int) -> Dict[str, Dict[str, Optional[Dict[str, Any]]]]:
    """Stats per window and timeframe. ``floor_ms`` is the oldest time the fetched rows cover."""
    out: Dict[str, Dict[str, Optional[Dict[str, Any]]]] = {}
    for name, days in WINDOWS.items():
        wanted = now_ms - days * DAY_MS
        start = max(wanted, floor_ms)
        in_window = [leg for leg in legs if start <= leg["end"] <= now_ms]
        covered_days = (now_ms - start) / DAY_MS
        partial = start - wanted > PARTIAL_TOLERANCE_MS
        out[name] = {}
        for frame, kinds in FRAMES.items():
            subset = in_window if kinds is None else [leg for leg in in_window if leg["kind"] in kinds]
            stats = build_stats(subset, covered_days, partial)
            if stats:
                stats["style"] = style_of(stats)
            out[name][frame] = stats
    return out


def _delta(before: Dict[str, Any], after: Dict[str, Any], metric: str) -> Optional[float]:
    first, last = before.get(metric), after.get(metric)
    if isinstance(first, (int, float)) and isinstance(last, (int, float)):
        return float(last) - float(first)
    return None


def build_daily_record(points: List[Dict[str, Any]], days: int = DAILY_DAYS) -> Optional[Dict[str, Any]]:
    """A wallet's own daily PnL over its last ``days`` complete UTC days, from Polymarket's PnL series.

    Unlike the position-based windows this covers every market the wallet trades and is not
    capped at 2,000 rows. The series holds cumulative snapshots at 00:00 UTC plus one for "now":
    the gap between two midnight snapshots is that day's result, and the partial day since the
    last midnight is left out. ``pnl`` is after fees and includes maker rebates and rewards.
    """
    midnights = sorted(
        (int(point["timestamp"]), point) for point in points
        if isinstance(point, dict)
        and isinstance(point.get("timestamp"), (int, float))
        and int(point["timestamp"]) % 86_400 == 0
    )[-(days + 1):]
    if len(midnights) < 2:
        return None
    economic: List[float] = []
    after_fees: List[float] = []
    volume = trades = 0.0
    for (_, before), (_, after) in zip(midnights, midnights[1:]):
        day = _delta(before, after, "economic_pnl")
        net = _delta(before, after, "position_pnl")
        if day is None or net is None:
            return None  # a series missing either figure cannot be scored
        economic.append(day)
        after_fees.append(net)
        volume += _delta(before, after, "volume_usdc") or 0.0
        trades += _delta(before, after, "trade_count") or 0.0

    count = len(economic)
    total = sum(economic)
    mean = total / count
    std = math.sqrt(sum((x - mean) ** 2 for x in economic) / (count - 1)) if count > 1 else 0.0
    peak = equity = drawdown = 0.0
    for x in economic:
        equity += x
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "days": count,
        "pnl": round(total, 2),
        "pnlAfterFees": round(sum(after_fees), 2),
        "rebates": round(total - sum(after_fees), 2),
        "positiveDays": sum(1 for x in economic if x > 0),
        "bestDay": round(max(economic), 2),
        "worstDay": round(min(economic), 2),
        "maxDrawdown": round(drawdown, 2),
        # mean daily PnL over its standard error: high only when profit arrives most days
        "tStat": round(mean / (std / math.sqrt(count)), 2) if std > 0 else None,
        "volume": round(volume, 2),
        "trades": int(trades),
        "series": [round(x) for x in economic],
        "endMs": midnights[-1][0] * 1000,
    }


class LeaderStore:
    """Per-wallet profiles in a small SQLite file so a restart does not lose a scan."""

    def __init__(self, path: Optional[str] = None):
        self.path = str(
            path or os.getenv("UPDOWN_LEADERS_PATH")
            or Path(__file__).resolve().parents[1] / "var" / "updown-leaders.sqlite3"
        )
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if not self._ready:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path, timeout=30)) as db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS profiles ("
                        "wallet TEXT PRIMARY KEY, computed_at REAL NOT NULL, payload TEXT NOT NULL, "
                        "version INTEGER NOT NULL DEFAULT 0)"
                    )
                    try:
                        db.execute("ALTER TABLE profiles ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
                    except sqlite3.OperationalError:
                        pass  # column already there
                    db.commit()
                self._ready = True
        return sqlite3.connect(self.path, timeout=30)

    def get(self, wallet: str) -> Optional[Dict[str, Any]]:
        """The wallet's current-version profile, or None."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT payload FROM profiles WHERE wallet=? AND version=?", (wallet, PROFILE_VERSION)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def all(self) -> List[Dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT payload FROM profiles WHERE version=?", (PROFILE_VERSION,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def newest(self) -> Optional[float]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT max(computed_at) FROM profiles WHERE version=?", (PROFILE_VERSION,)
            ).fetchone()
        return row[0] if row and row[0] is not None else None

    def count_missing_daily(self) -> int:
        """Profiles with Up/Down data saved before the daily record existed (a failed fetch stores null)."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT count(*) FROM profiles WHERE version=? AND json_extract(payload, '$.hasData') = 1 "
                "AND json_type(payload, '$.daily') IS NULL",
                (PROFILE_VERSION,),
            ).fetchone()
        return int(row[0] or 0)

    def put(self, wallet: str, profile: Dict[str, Any]) -> None:
        with closing(self._connect()) as db:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO profiles (wallet, computed_at, payload, version) VALUES (?, ?, ?, ?)",
                    (wallet, profile["computedAt"], json.dumps(profile, separators=(",", ":")), PROFILE_VERSION),
                )


class UpDownLeadersService:
    def __init__(
        self,
        polymarket_api: PolymarketAPIService,
        trader_service: TraderService,
        store: Optional[LeaderStore] = None,
    ):
        self.polymarket = polymarket_api
        self.trader = trader_service
        self.store = store or LeaderStore()
        self._lock = threading.Lock()
        self._scan: Dict[str, Any] = {
            "running": False, "total": 0, "done": 0,
            "startedAt": None, "finishedAt": None, "error": None,
        }

    # ---------- scan ----------

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._scan)

    def start_scan(self, force: bool = False) -> bool:
        """Start a background scan when the data is stale. Returns True when one started."""
        with self._lock:
            if self._scan["running"]:
                return False
            finished = self._scan["finishedAt"]
            if finished and time.time() * 1000 - finished < SCAN_RETRY_SECONDS * 1000 and not force:
                return False
        newest = self.store.newest()
        stale = newest is None or time.time() - newest >= SCAN_STALE_SECONDS
        if not force and not stale and not self.store.count_missing_daily():
            return False
        with self._lock:
            if self._scan["running"]:
                return False
            self._scan.update(running=True, total=0, done=0, error=None, startedAt=int(time.time() * 1000))
        threading.Thread(target=self._run_scan, name="updown-leaders-scan", daemon=True).start()
        return True

    def _run_scan(self) -> None:
        error = None
        try:
            candidates = self._candidates()
            with self._lock:
                self._scan["total"] = len(candidates)
            with ThreadPoolExecutor(SCAN_WORKERS, thread_name_prefix="updown-wallet") as pool:
                list(pool.map(self._refresh_wallet, candidates))
        except Exception as exc:  # the scan thread must never die silently
            logger.exception("Up/Down leaders scan failed")
            error = str(exc) or exc.__class__.__name__
        finally:
            with self._lock:
                self._scan.update(running=False, error=error, finishedAt=int(time.time() * 1000))

    def _candidates(self) -> List[Dict[str, Any]]:
        """Crypto-leaderboard wallets across periods, best-ranked first."""
        found: Dict[str, Dict[str, Any]] = {}
        for period in LEADERBOARD_PERIODS:
            for offset in range(0, CANDIDATES_PER_PERIOD, LEADERBOARD_PAGE):
                try:
                    rows = self.polymarket.get_leaderboard(
                        time_period=period, order_by="PNL", category="CRYPTO",
                        limit=LEADERBOARD_PAGE, offset=offset,
                    )
                except Exception:
                    logger.warning("Up/Down leaders: %s leaderboard page %s failed", period, offset)
                    break
                for entry in rows:
                    trader = TraderService._transform_leaderboard_entry(entry)
                    if not trader["wallet"]:
                        continue
                    candidate = found.setdefault(trader["wallet"].lower(), {
                        "wallet": trader["wallet"].lower(),
                        "userName": trader["userName"],
                        "profileImage": trader["profileImage"],
                        "xUsername": trader["xUsername"],
                        "verifiedBadge": trader["verifiedBadge"],
                        "lb": {},
                    })
                    candidate["lb"][period] = {"rank": trader["rank"], "pnl": trader["pnl"], "vol": trader["vol"]}
                if len(rows) < LEADERBOARD_PAGE:
                    break
        return sorted(
            found.values(),
            key=lambda c: min((v["rank"] or 10_000) for v in c["lb"].values()),
        )

    def _refresh_wallet(self, candidate: Dict[str, Any]) -> None:
        wallet = candidate["wallet"]
        try:
            existing = self.store.get(wallet)
            if existing:
                fresh = PROFILE_FRESH_SECONDS if existing.get("hasData") else EMPTY_PROFILE_FRESH_SECONDS
                if time.time() - existing["computedAt"] < fresh:
                    if existing.get("hasData") and "daily" not in existing:
                        # Saved before the daily record existed: fetch just that, not the whole profile.
                        existing["daily"] = self._daily_record(wallet)
                        self.store.put(wallet, existing)
                    return
            self.store.put(wallet, self._build_profile(candidate))
        except Exception:
            logger.warning("Up/Down leaders: profile for %s failed", wallet, exc_info=True)
        finally:
            with self._lock:
                self._scan["done"] += 1

    def _daily_record(self, wallet: str) -> Optional[Dict[str, Any]]:
        """The wallet's 30-day daily PnL record, or None when it cannot be fetched or scored."""
        for attempt in range(DAILY_ATTEMPTS):
            try:
                return build_daily_record(self.polymarket.get_user_pnl(wallet, interval="all", fidelity="1d"))
            except Exception:
                if attempt + 1 == DAILY_ATTEMPTS:
                    logger.warning("Up/Down leaders: daily PnL for %s failed", wallet, exc_info=True)
                else:
                    time.sleep(0.5)
        return None

    def _fetch_closed(self, wallet: str, now_ms: int) -> Tuple[List[Dict[str, Any]], int]:
        """Newest-first closed Up/Down rows, and the oldest time they fully cover (0 = all history)."""
        horizon = now_ms - (max(WINDOWS.values()) + 1) * DAY_MS
        rows: List[Dict[str, Any]] = []
        for page_no in range(MAX_CLOSED_PAGES):
            page = self.polymarket.get_closed_positions(
                wallet, limit=PAGE_SIZE, offset=page_no * PAGE_SIZE,
                sort_by="TIMESTAMP", sort_direction="DESC", title=TITLE_FILTER, raise_on_error=True,
            )
            rows.extend(page)
            stamps = [s for s in (normalize_timestamp_ms(p.get("timestamp")) for p in page) if s > 0]
            if len(page) < PAGE_SIZE or (stamps and min(stamps) < horizon):
                return rows, 0
        stamps = [s for s in (normalize_timestamp_ms(p.get("timestamp")) for p in rows) if s > 0]
        return rows, min(stamps, default=0)

    def _fetch_held(self, wallet: str, needed_from_ms: int) -> Tuple[List[Dict[str, Any]], int]:
        """Held Up/Down tokens, newest market first, back to ``needed_from_ms``; plus the oldest time covered.

        The second value is 0 when the fetch reached ``needed_from_ms`` (nothing needed is missing) and
        otherwise the time the capped fetch stopped at, so the caller can shorten its windows to match.
        """
        rows: List[Dict[str, Any]] = []
        cutoff = needed_from_ms - HELD_DATE_SLACK_MS
        for page_no in range(MAX_HELD_PAGES):
            page = self.polymarket.get_positions(
                wallet, offset=page_no * HELD_PAGE_SIZE, limit=HELD_PAGE_SIZE, size_threshold=0,
                title=TITLE_FILTER, sort_by="RESOLVING", sort_direction="DESC",
            )
            rows.extend(page)
            ends = [e for e in (normalize_timestamp_ms(p.get("endDate")) for p in page) if e > 0]
            oldest = min(ends, default=0)
            if len(page) < HELD_PAGE_SIZE or (oldest and oldest < cutoff):
                return rows, 0
        return rows, oldest + HELD_DATE_SLACK_MS

    def _build_profile(self, candidate: Dict[str, Any]) -> Dict[str, Any]:
        wallet = candidate["wallet"]
        now_ms = int(time.time() * 1000)
        closed, floor_ms = self._fetch_closed(wallet, now_ms)
        needed_from = max(floor_ms, now_ms - (max(WINDOWS.values()) + 1) * DAY_MS)
        opened, held_floor = self._fetch_held(wallet, needed_from)
        floor_ms = max(floor_ms, held_floor)
        legs = collect_legs(closed, opened, now_ms)
        profile: Dict[str, Any] = {
            **{k: candidate[k] for k in ("wallet", "userName", "profileImage", "xUsername", "verifiedBadge", "lb")},
            "computedAt": time.time(),
            "hasData": bool(legs),
        }
        if not legs:
            return profile
        style = None
        try:
            style = self.trader._trade_style(wallet)
        except Exception:
            logger.debug("Up/Down leaders: trade style for %s failed", wallet, exc_info=True)
        apply_taker_fees(legs, style["takerShare"] if style else None)
        profile.update(
            role=style["role"] if style else None,
            takerShare=style["takerShare"] if style else None,
            lastActiveMs=max((leg["end"] for leg in legs if leg["end"] <= now_ms), default=0),
            stats=windowed_stats(legs, now_ms, floor_ms),
            daily=self._daily_record(wallet),
        )
        return profile

    # ---------- read ----------

    def get_leaders(
        self,
        *,
        window: str = "7d",
        frame: str = "all",
        min_markets: int = 1,
        min_per_day: float = 0.0,
        sort: str = "pnl",
        limit: int = 100,
        refresh: bool = False,
    ) -> Dict[str, Any]:
        if window not in WINDOWS:
            raise ValueError("Invalid window")
        if frame not in FRAMES:
            raise ValueError("Invalid timeframe")
        if sort not in SORTS:
            raise ValueError("Invalid sort")
        if not 0 <= min_markets <= 10_000 or not 1 <= limit <= LEADERS_LIMIT_MAX:
            raise ValueError("Invalid paging")
        if not 0 <= min_per_day <= 100_000:
            raise ValueError("Invalid pace")
        self.start_scan(force=refresh)

        leaders = []
        for profile in self.store.all():
            stats = ((profile.get("stats") or {}).get(window) or {}).get(frame)
            if not profile.get("hasData") or not stats or stats["markets"] < min_markets:
                continue
            if min_per_day and (stats["marketsPerDay"] or 0) < min_per_day:
                continue
            leaders.append({
                **{k: profile.get(k) for k in (
                    "wallet", "userName", "profileImage", "xUsername", "verifiedBadge",
                    "lb", "role", "takerShare", "lastActiveMs", "daily",
                )},
                "stats": stats,
            })
        leaders.sort(key=lambda row: _sort_value(row, sort), reverse=True)
        return {
            "window": window,
            "frame": frame,
            "scan": self.status(),
            "total": len(leaders),
            "leaders": leaders[:limit],
        }


def _sort_value(row: Dict[str, Any], sort: str) -> float:
    if sort == "record":
        value = (row.get("daily") or {}).get("tStat")
    else:
        value = row["stats"].get("tStat" if sort == "consistency" else sort)
    return float(value) if isinstance(value, (int, float)) else float("-inf")
