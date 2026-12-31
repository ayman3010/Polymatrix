"""Live P&L of the bots for the Bots page: the settled P&L plus the open fills marked at the market.

The app keeps its own feeds, so the mark does not depend on the trading workers: a CLOB market WebSocket for the
tokens of open fills (`book` and `price_change`, kept in an `OrderBookState`) and the RTDS Chainlink stream.

An open fill is a filled BUY with no PnL yet (paper, or live and not sold live), as for the stop loss:
- before its window ends: its shares walked down the bids, less the taker fee to sell them now
  (0.07 x p x (1 - p) per share), less its cost. A thin book prices the rest at the last bid reached. A book
  with asks and no bids (the losing side near the end) is worth 0, not the cost.
- after its window ends and before settlement, in this order:
  1. the market's resolution: the CLOB `market_resolved` message (about 145 s after the end) or Gamma
     (outcomePrices 1 / 0 once resolved), "resolved";
  2. the book quote, with a missing ask at 1 and a missing bid at 0: near the end the winner has bids at
     0.999 and no asks, and the loser has asks at 0.001 and no bids (Gamma's own outcomePrices rule), "book".
     If the book goes empty after the end, the last quote seen after the end stays;
  3. the provisional outcome from Chainlink (the first tick at or after the end against the first tick at or
     after the start, or the market's start price), 1 or 0 a share, "pending". The RTDS tick is not the
     resolution price (19:15 UTC 2026-10-25: 80502.33 against 80501.64), so a close call can be wrong.
- with no book or no price: at its cost (unmarked). Unknown is not lost.

When a fill settles, its PnL moves to the settled total; the change from its last mark is logged to
var/live_pnl/settle_jumps.jsonl (the mark's own error at settlement).
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

import websockets

from _core.database_service import database_service
from _services.future_orders_service import FutureOrdersService
from _workers.services.streams.order_book_state import OrderBookState

logger = logging.getLogger(__name__)

TAKER_FEE_RATE = 0.07
MARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
RTDS_WS_URL = "wss://ws-live-data.polymarket.com"
GAMMA_EVENT_URL = "https://gamma-api.polymarket.com/events/slug/{slug}"

# Open fills: filled BUYs with no PnL yet, paper or held live (no live SELL on the token): the stop loss rule.
OPEN_FILLS_SQL = f"""
    SELECT fo.id, fo.strat_id, fo.token_id, fo.market_slug, fo.outcome,
           fo.taking_amount, fo.making_amount, fo.expires_at
    FROM future_orders AS fo
    WHERE fo.status = 'filled'
      AND fo.pnl IS NULL
      AND fo.strat_id IS NOT NULL
      AND fo.taking_amount IS NOT NULL
      AND fo.making_amount IS NOT NULL
      AND (fo.order_id LIKE 'paper-%%' OR ({FutureOrdersService._LIVE_BUY_HELD_SQL}))
"""

_COINS = {"btc": "btc", "bitcoin": "btc", "eth": "eth", "ethereum": "eth", "sol": "sol", "solana": "sol",
          "xrp": "xrp", "doge": "doge", "dogecoin": "doge", "bnb": "bnb", "hype": "hype"}
_UPDOWN_START = re.compile(r"-updown-\d+[mhd]-(\d{9,11})$")


def mark_position(shares: float, cost: float, bids: Optional[Sequence[Tuple[float, float]]],
                  fee_rate: float = TAKER_FEE_RATE) -> Tuple[float, float, bool]:
    """(value after the exit fee, exit fee, marked) of `shares` sold now into `bids` (best first). The shares the
    book does not cover count at the last bid reached, so a dust bid on top cannot price the whole position.
    With no bids the position counts at its cost, unmarked."""
    levels = [(float(p), float(s)) for p, s in (bids or []) if float(s) > 0 and float(p) > 0]
    if not levels or shares <= 0:
        return float(cost), 0.0, False
    value, fee, remaining, price = 0.0, 0.0, float(shares), 0.0
    for price, size in levels:
        take = min(size, remaining)
        value += take * price
        fee += take * fee_rate * price * (1 - price)
        remaining -= take
        if remaining <= 1e-9:
            break
    if remaining > 1e-9:
        value += remaining * price
        fee += remaining * fee_rate * price * (1 - price)
    return value - fee, fee, True


def quote_value(shares: float, bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    """Value of `shares` at the quote mid, with a missing ask at 1 and a missing bid at 0. None with no quote."""
    if bid is None and ask is None:
        return None
    return float(shares) * ((bid if bid is not None else 0.0) + (ask if ask is not None else 1.0)) / 2


def resolution_prices(market: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """{outcome (lower case): 1.0 or 0.0} of a resolved Gamma market, else None."""
    if not (market.get("closed") or str(market.get("umaResolutionStatus") or "").lower() == "resolved"):
        return None
    try:
        outcomes = market.get("outcomes")
        prices = market.get("outcomePrices")
        outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
        prices = [float(p) for p in (json.loads(prices) if isinstance(prices, str) else prices)]
    except (TypeError, ValueError):
        return None
    if not outcomes or len(outcomes) != len(prices) or sorted(prices) != [0.0, 1.0]:
        return None
    return {str(o).strip().lower(): p for o, p in zip(outcomes, prices)}


def provisional_value(shares: float, outcome: Optional[str], open_price: Optional[float],
                      close_price: Optional[float]) -> Optional[float]:
    """Value of an Up/Down position after its window ends: Up wins when the close is at or above the open.
    None when a price or the outcome is unknown."""
    side = str(outcome or "").strip().lower()
    if side not in ("up", "down") or not open_price or not close_price:
        return None
    up_wins = close_price >= open_price
    return float(shares) if up_wins == (side == "up") else 0.0


def coin_of(slug: Optional[str]) -> Optional[str]:
    head = str(slug or "").split("-", 1)[0].lower()
    return _COINS.get(head)


def _ms(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp() * 1000.0
    except ValueError:
        return None


class LivePnlService:
    """One per app process, started on the first Bots page request. A daemon thread runs the feeds."""

    REFRESH_S = 5.0
    MARKET_PING_S = 10.0     # the market channel closes a connection that sends no text PING
    RTDS_PING_S = 5.0
    CHAINLINK_KEEP = 7200    # ticks per coin (about 2 h at 1 a second)
    CHAINLINK_GAP_MS = 60000  # a later first tick is not the price at that time
    EVENT_RETRY_S = 30.0
    RESOLVE_RETRY_S = 10.0   # after the end: Gamma shows the resolution about 80 s after it
    UNMARKED_ALERT_S = 600.0

    def __init__(self, db=database_service, jump_log: Optional[str] = None) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._books = OrderBookState()
        self._book_msg_at: Optional[float] = None
        self._market_connected = False
        self._chainlink: Dict[str, Deque[Tuple[float, float]]] = {}
        self._chainlink_at: Optional[float] = None
        self._events: Dict[str, Dict[str, Any]] = {}
        self._wanted: set = set()
        self._last_marks: Dict[str, Dict[str, Any]] = {}
        self._alerted: set = set()
        self._won: Dict[str, float] = {}                                   # token: 1 or 0, from market_resolved
        self._end_quotes: Dict[str, Tuple[Optional[float], Optional[float]]] = {}  # token: last quote after the end
        self._thread: Optional[threading.Thread] = None
        self._jump_log = jump_log or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "var", "live_pnl", "settle_jumps.jsonl")

    # --- public ------------------------------------------------------------------------------------------

    def ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="live-pnl", daemon=True)
            self._thread.start()

    def mark_fills(self, fills: Iterable[Dict[str, Any]], now_ms: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Mark each open fill now. Returns {fill id: {strat_id, value, cost, exit_fee, mid_value, state}};
        state is "book", "pending" (window over, outcome from Chainlink) or "unmarked" (at cost)."""
        now_ms = time.time() * 1000.0 if now_ms is None else now_ms
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for fill in fills:
                out[str(fill["id"])] = self._mark_locked(fill, now_ms)
        return out

    def feed_status(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "book_connected": self._market_connected,
                "book_age_s": None if self._book_msg_at is None else round(now - self._book_msg_at, 1),
                "chainlink_age_s": None if self._chainlink_at is None else round(now - self._chainlink_at, 1),
                "tokens": len(self._wanted),
            }

    # --- marks -------------------------------------------------------------------------------------------

    def _mark_locked(self, fill: Dict[str, Any], now_ms: float) -> Dict[str, Any]:
        shares, cost = float(fill["taking_amount"]), float(fill["making_amount"])
        slug = fill.get("market_slug")
        meta = self._events.get(str(slug)) or {}
        end_ms = meta.get("end_ms") or _ms(fill.get("expires_at"))
        mark = {"strat_id": str(fill["strat_id"]), "value": cost, "cost": cost, "exit_fee": 0.0,
                "mid_value": cost, "state": "unmarked", "end_ms": end_ms}
        token = str(fill.get("token_id"))
        book = self._books.books.get(token)
        if end_ms is not None and now_ms >= end_ms:
            resolved = meta.get("resolved") or {}
            side = str(fill.get("outcome") or "").strip().lower()
            won = self._won.get(token)
            if won is None and side in resolved:
                won = resolved[side]
            if won is not None:
                value = shares * won
                mark.update(value=value, mid_value=value, state="resolved")
                return mark
            quote = self._books.top(token) if book is not None else (None, None)
            if quote != (None, None):
                self._end_quotes[token] = quote
            else:
                # A new subscription can send a closed market's book empty: keep its last quote after the end.
                quote = self._end_quotes.get(token, (None, None))
            value = quote_value(shares, *quote)
            if value is not None:
                mark.update(value=value, mid_value=value, state="book")
                return mark
            coin = coin_of(slug)
            close_price = self._chainlink_at_or_after(coin, end_ms)
            start_ms = meta.get("start_ms")
            open_price = (self._chainlink_at_or_after(coin, start_ms) if start_ms else None) or meta.get("open")
            value = provisional_value(shares, fill.get("outcome"), open_price, close_price)
            if value is not None:
                mark.update(value=value, mid_value=value, state="pending")
            return mark
        if book is None:
            return mark
        bid, ask = self._books.top(token)
        value, fee, marked = mark_position(shares, cost, self._books.levels(token, "SELL"))
        if not marked:
            if ask is None:
                return mark                  # an empty book: no quote yet
            value, fee = 0.0, 0.0            # asks and no bids: nobody buys these shares now
        mark.update(value=value, exit_fee=fee, mid_value=quote_value(shares, bid, ask), state="book")
        return mark

    def _chainlink_at_or_after(self, coin: Optional[str], at_ms: Optional[float]) -> Optional[float]:
        """The first Chainlink price at or after `at_ms`, if it came within CHAINLINK_GAP_MS of that time."""
        ticks = self._chainlink.get(coin or "")
        if not ticks or at_ms is None or ticks[0][0] > at_ms + 1000:
            return None                      # the stream started after that time: no tick for it
        for ts, price in ticks:
            if ts >= at_ms:
                return price if ts - at_ms <= self.CHAINLINK_GAP_MS else None
        return None

    # --- feeds -------------------------------------------------------------------------------------------

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception:
            logger.exception("Live P&L feeds stopped")

    async def _main(self) -> None:
        await asyncio.gather(self._refresh_loop(), self._market_loop(), self._chainlink_loop())

    async def _refresh_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self._refresh)
            except Exception:
                logger.exception("Live P&L refresh failed")
            await asyncio.sleep(self.REFRESH_S)

    def _refresh(self) -> None:
        fills = self._db.execute_query(OPEN_FILLS_SQL, fetch_all=True) or []
        now_ms = time.time() * 1000.0
        for slug in {str(f["market_slug"]) for f in fills if f.get("market_slug")}:
            self._load_event(slug)
        marks = self.mark_fills(fills, now_ms)
        # After the end the book still quotes the winner near 1 until the market closes: keep it to resolution.
        wanted = {str(f["token_id"]) for f in fills if marks[str(f["id"])]["state"] != "resolved"}
        open_tokens = {str(f["token_id"]) for f in fills}
        with self._lock:
            self._wanted = wanted
            for kept in (self._won, self._end_quotes):
                for token in [t for t in kept if t not in open_tokens]:
                    kept.pop(token, None)
            for token in list(self._books.books):
                if token not in wanted:
                    self._books.books.pop(token, None)
        self._log_settled(marks, now_ms)
        for fill_id, mark in marks.items():
            if (mark["state"] == "unmarked" and mark.get("end_ms")
                    and now_ms - mark["end_ms"] > self.UNMARKED_ALERT_S * 1000 and fill_id not in self._alerted):
                self._alerted.add(fill_id)
                logger.warning("Live P&L: fill %s of bot %s is unmarked %.0f min after its window end",
                               fill_id, mark["strat_id"], (now_ms - mark["end_ms"]) / 60000)

    def _load_event(self, slug: str) -> None:
        meta = self._events.get(slug)
        now = time.monotonic()
        ended = bool(meta and meta.get("end_ms") and time.time() * 1000.0 >= meta["end_ms"])
        # Before the end, one start price is enough; after it, ask again until the market is resolved.
        if meta and (meta.get("resolved") or meta.get("retry_at", 0) > now or (meta.get("open") and not ended)):
            return
        import requests
        found = _UPDOWN_START.search(slug)
        start_ms = int(found.group(1)) * 1000.0 if found else None
        try:
            r = requests.get(GAMMA_EVENT_URL.format(slug=slug), timeout=10,
                             headers={"User-Agent": "polymarket-profiler/0.1"})
            r.raise_for_status()
            event = r.json() or {}
        except Exception as exc:
            logger.debug("Live P&L: no event for %s: %s", slug, exc)
            event = {}
        info = event.get("eventMetadata") or {}
        if isinstance(info, str):
            try:
                info = json.loads(info)
            except ValueError:
                info = {}
        try:
            open_price = float(info.get("priceToBeat")) or None
        except (TypeError, ValueError):
            open_price = None
        markets = event.get("markets") or [{}]
        start_ms = start_ms or _ms(markets[0].get("eventStartTime")) or _ms(event.get("startTime"))
        end_ms = _ms(event.get("endDate")) or (meta or {}).get("end_ms")
        ended = bool(end_ms and time.time() * 1000.0 >= end_ms)
        with self._lock:
            self._events[slug] = {"end_ms": end_ms, "start_ms": start_ms,
                                  "open": open_price or (meta or {}).get("open"),
                                  "resolved": resolution_prices(markets[0]),
                                  "retry_at": now + (self.RESOLVE_RETRY_S if ended else self.EVENT_RETRY_S)}

    def _log_settled(self, marks: Dict[str, Dict[str, Any]], now_ms: float) -> None:
        """Log `settled pnl - last mark` for the fills that left the open set since the last refresh."""
        gone = [fill_id for fill_id in self._last_marks if fill_id not in marks]
        previous, self._last_marks = self._last_marks, {k: dict(v, at_ms=now_ms) for k, v in marks.items()}
        if not gone:
            return
        rows = self._db.execute_query(
            "SELECT id, pnl, market_slug FROM future_orders WHERE id::text = ANY(%s) AND pnl IS NOT NULL",
            (gone,), fetch_all=True) or []
        if not rows:
            return
        os.makedirs(os.path.dirname(self._jump_log), exist_ok=True)
        with open(self._jump_log, "a", encoding="utf-8") as out:
            for row in rows:
                last = previous[str(row["id"])]
                pnl = float(row["pnl"])
                open_pnl = last["value"] - last["cost"]
                out.write(json.dumps({
                    "at": datetime.now(timezone.utc).isoformat(), "fill_id": str(row["id"]),
                    "strat_id": last["strat_id"], "slug": row.get("market_slug"), "last_state": last["state"],
                    "last_open_pnl": round(open_pnl, 6), "settled_pnl": round(pnl, 6),
                    "settle_jump": round(pnl - open_pnl, 6),
                    "mark_age_s": round((now_ms - last["at_ms"]) / 1000, 1),
                }) + "\n")

    async def _market_loop(self) -> None:
        delay = 1.0
        while True:
            with self._lock:
                wanted = set(self._wanted)
            if not wanted:
                await asyncio.sleep(1.0)
                continue
            try:
                async with websockets.connect(MARKET_WS_URL, ping_interval=30, ping_timeout=10,
                                              max_size=32 * 1024 * 1024) as ws:
                    subscribed: set = set()
                    with self._lock:
                        self._market_connected = True
                    delay, last_ping = 1.0, time.monotonic()
                    while True:
                        with self._lock:
                            wanted = set(self._wanted)
                        if not wanted:
                            break
                        added, removed = wanted - subscribed, subscribed - wanted
                        if added:
                            await ws.send(json.dumps({"assets_ids": sorted(added), "operation": "subscribe",
                                                      "custom_feature_enabled": True}))
                        if removed:
                            await ws.send(json.dumps({"assets_ids": sorted(removed), "operation": "unsubscribe",
                                                      "custom_feature_enabled": True}))
                        subscribed = wanted
                        if time.monotonic() - last_ping >= self.MARKET_PING_S:
                            await ws.send("PING")
                            last_ping = time.monotonic()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        self._apply_market(raw, subscribed)
            except Exception as exc:
                logger.warning("Live P&L market feed dropped: %s; retry in %.0f s", exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            finally:
                with self._lock:
                    self._market_connected = False
                    self._books.books.clear()   # a book with missed changes is wrong: wait for new snapshots

    def _apply_market(self, raw: Any, subscribed: set) -> None:
        if not isinstance(raw, (str, bytes)) or raw in ("PONG", b"PONG"):
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        messages = payload if isinstance(payload, list) else [payload]
        not_ours = _NotIn(subscribed)
        with self._lock:
            for message in messages:
                if isinstance(message, dict):
                    if message.get("event_type") == "market_resolved":
                        # About 145 s after the end, sooner than Gamma: the winner pays 1, the others 0.
                        winner = str(message.get("winning_asset_id") or "")
                        for token in message.get("assets_ids") or []:
                            if winner and str(token) in subscribed:
                                self._won[str(token)] = 1.0 if str(token) == winner else 0.0
                        continue
                    try:
                        self._books.apply(message, skip=not_ours)
                    except (KeyError, TypeError, ValueError):
                        continue
            self._book_msg_at = time.monotonic()

    async def _chainlink_loop(self) -> None:
        delay = 1.0
        while True:
            try:
                async with websockets.connect(RTDS_WS_URL, ping_interval=None, ping_timeout=None) as ws:
                    await ws.send(json.dumps({"action": "subscribe", "subscriptions": [
                        {"topic": "crypto_prices_chainlink", "type": "*"}]}))
                    delay, last_ping = 1.0, time.monotonic()
                    while True:
                        if time.monotonic() - last_ping >= self.RTDS_PING_S:
                            await ws.send("PING")
                            last_ping = time.monotonic()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        self._apply_chainlink(raw)
            except Exception as exc:
                logger.warning("Live P&L Chainlink feed dropped: %s; retry in %.0f s", exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    def _apply_chainlink(self, raw: Any) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(message, dict) or message.get("topic") != "crypto_prices_chainlink":
            return
        payload = message.get("payload") or {}
        coin = _COINS.get(str(payload.get("symbol", "")).lower().split("/", 1)[0])
        if coin is None:
            return
        # An update carries one tick; the answer to the subscription can carry recent ticks in `data`.
        points = payload.get("data") if isinstance(payload.get("data"), list) else [payload]
        ticks_in = []
        for point in points:
            try:
                ts, value = float(point["timestamp"]), float(point["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if value > 0:
                ticks_in.append((ts, value))
        if not ticks_in:
            return
        with self._lock:
            ticks = self._chainlink.setdefault(coin, collections.deque(maxlen=self.CHAINLINK_KEEP))
            for ts, value in sorted(ticks_in):
                if not ticks or ts > ticks[-1][0]:
                    ticks.append((ts, value))
            self._chainlink_at = time.monotonic()


class _NotIn:
    """`x in _NotIn(s)` is True for x not in s: the `skip` set of `OrderBookState.apply`."""

    def __init__(self, keep: set) -> None:
        self._keep = keep

    def __contains__(self, item: object) -> bool:
        return item not in self._keep


live_pnl_service = LivePnlService()
