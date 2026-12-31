"""Passive account stream: time the first fill notice for a locally submitted order, and know when a cancelled
resting bid is off the book with its final matched size.

The stream never writes order state. The executor asks it (resting_final, wait_resting_final) and uses the answer
only when it is sure: else the REST order read decides, as before. All methods run on the worker's event loop; the
POST boundary and receive stamps use perf_counter so wall-clock changes do not affect latency. Recent notices survive
registration after the HTTP response.

Fill identity (docs/engine_plan.md, engine/fills.py): one fill per (trade_id, our order id); the same trade sent
again (MATCHED, MINED, CONFIRMED, a reconnect replay) is one fill; FAILED reverses it. The matched size of an order is
its cumulative `size_matched` (never a sum of trade events). A cancelled bid counts as final only when the booked
size of its trade legs equals that `size_matched`, no leg is FAILED, and the socket had no gap since the post.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import json
import logging
import math
import time
from typing import Any

import websockets

from .order_event_log import order_event_log

try:                                    # the shared fill identity rules of the engine (server/engine/fills.py)
    from engine import fills as _fills
except Exception:                       # pragma: no cover - the worker always has server/ on its path
    _fills = None

# Websockets' DEBUG frame logging includes the auth frame. Lifecycle diagnostics
# below deliberately replace protocol logging, even when the worker uses DEBUG.
_SOCKET_LOGGER = logging.Logger(__name__ + ".protocol", level=logging.CRITICAL + 1)


@dataclass
class _Account:
    user_id: Any
    url: str
    auth: dict[str, str] = field(repr=False)
    task: asyncio.Task | None = None
    state: str = "starting"
    connected_at: float | None = None
    last_received: float | None = None
    # Values are (local monotonic timestamp, data). All maps are bounded and expire.
    notices: OrderedDict = field(default_factory=OrderedDict)
    submissions: OrderedDict = field(default_factory=OrderedDict)
    emitted: OrderedDict = field(default_factory=OrderedDict)
    last_pong: float | None = None
    # Resting bids posted by this worker: clob id -> _Resting (bounded, expire with CACHE_TTL after the last event).
    resting: OrderedDict = field(default_factory=OrderedDict)
    # Order events and trade legs of ids not noted yet (an event can come before the POST answer).
    early: OrderedDict = field(default_factory=OrderedDict)
    fills: Any = None
    waiters: dict = field(default_factory=dict)


@dataclass
class _Resting:
    sent_perf: float
    created: float
    size_matched: float = 0.0
    matched_seen: bool = False
    canceled: bool = False
    canceled_perf: float | None = None
    final_size: bool = False        # a size_matched from the CANCELLATION event or an order event after it
    last: float = 0.0


class FillLatencyStream:
    PING_INTERVAL = 10.0
    PONG_TIMEOUT = 30.0
    CACHE_TTL = 600.0
    CACHE_LIMIT = 4096
    # Order event types and statuses that take an order off the book.
    DONE_TYPES = frozenset({"CANCELLATION"})
    # Events of ids not noted yet (other orders of the account, or an event before the POST answer).
    EARLY_LIMIT = 512
    DONE_STATUSES = frozenset({"CANCELED", "CANCELLED", "CANCELED_MARKET_RESOLVED"})

    def __init__(self) -> None:
        self._accounts: dict[Any, _Account] = {}

    def ensure_started(self, user_id: Any, client: Any) -> None:
        """Schedule one authenticated socket per account, without awaiting I/O."""
        try:
            loop = asyncio.get_running_loop()
            creds = client.sdk.credentials
            auth = {"apiKey": creds.key, "secret": creds.secret, "passphrase": creds.passphrase}
            url = client.sdk._ctx.environment_config.clob_user_ws_url
            previous = self._accounts.get(user_id)
            if previous and previous.url == url and previous.auth == auth:
                if previous.task and not previous.task.done():
                    return
            if previous and previous.task:
                previous.task.cancel()
            account = _Account(user_id=user_id, url=url, auth=auth)
            self._accounts[user_id] = account
            account.task = loop.create_task(self._run(account), name="fill-latency-stream")
        except Exception as exc:
            # Exception messages and payloads can contain authentication material.
            order_event_log.emit("fill_stream", mode="live", user_id=user_id,
                                 stream_state="unavailable", error_type=type(exc).__name__)

    def coverage(self, user_id: Any) -> dict[str, Any]:
        """Subscription sent is not proof the server accepted authentication."""
        account = self._accounts.get(user_id)
        now = time.perf_counter()
        return {
            "stream_state": account.state if account else "not_started",
            "stream_connected_ms": round((now - account.connected_at) * 1000, 3)
            if account and account.connected_at is not None else None,
            "stream_last_received_ms": round((now - account.last_received) * 1000, 3)
            if account and account.last_received is not None else None,
        }

    def register_submission(self, user_id: Any, clob_id: str, *, order_id: Any,
                            send_seq: Any, strat_id: Any, post_started_perf: float,
                            upload_complete_perf: float | None = None,
                            post_finished_perf: float | None = None) -> None:
        """Register after POST; an earlier cached notice keeps its receipt time."""
        try:
            account = self._accounts.get(user_id)
            if not account or not clob_id or not math.isfinite(post_started_perf):
                return
            now = time.perf_counter()
            self._prune(account, now)
            key = clob_id.lower()
            if key in account.emitted:
                return
            account.submissions.setdefault(key, (now, {
                "order_id": order_id, "send_seq": send_seq, "strat_id": strat_id,
                "post_started_perf": post_started_perf,
                "upload_complete_perf": upload_complete_perf,
                "post_finished_perf": post_finished_perf,
                **self.coverage(user_id),
            }))
            self._emit_notice(account, key)
            self._prune(account, now)
        except Exception:
            # Diagnostics must never affect the order submission path.
            pass

    async def stop(self) -> None:
        accounts = list(self._accounts.values())
        self._accounts.clear()
        tasks = [account.task for account in accounts if account.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _state(self, account: _Account, state: str, **fields: Any) -> None:
        account.state = state
        order_event_log.emit("fill_stream", mode="live", user_id=account.user_id,
                             stream_state=state, **fields)

    async def _run(self, account: _Account) -> None:
        delay = 1.0
        try:
            while True:
                try:
                    async with websockets.connect(account.url, ping_interval=None,
                                                  open_timeout=10, close_timeout=2,
                                                  max_queue=64, max_size=2**20,
                                                  logger=_SOCKET_LOGGER) as socket:
                        account.connected_at = time.perf_counter()
                        account.last_received = None
                        await socket.send(json.dumps({"auth": account.auth, "type": "user"}))
                        self._state(account, "subscription_sent")
                        await self._listen(account, socket)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    alive = (time.perf_counter() - account.connected_at
                             if account.connected_at is not None else 0)
                    account.connected_at = None
                    self._wake_all(account)
                    self._state(account, "disconnected", error_type=type(exc).__name__)
                    if alive >= self.PONG_TIMEOUT:
                        delay = 1.0
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30.0)
        finally:
            account.connected_at = None
            self._state(account, "stopped")

    async def _listen(self, account: _Account, socket: Any) -> None:
        last_pong = time.perf_counter()
        account.last_pong = last_pong

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(self.PING_INTERVAL)
                if time.perf_counter() - last_pong >= self.PONG_TIMEOUT:
                    raise TimeoutError("Account stream heartbeat expired")
                await socket.send("PING")

        async def receive() -> None:
            nonlocal last_pong
            async for raw in socket:
                received_perf = time.perf_counter()
                received_ts_us = time.time_ns() // 1000
                account.last_received = received_perf
                if raw == "PONG":
                    last_pong = received_perf
                    account.last_pong = received_perf
                    continue
                if raw == "PING":
                    await socket.send("PONG")
                    continue
                try:
                    events = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                for event in events if isinstance(events, list) else [events]:
                    if not isinstance(event, dict):
                        continue
                    if event.get("event_type") in ("order", "trade"):
                        if account.state != "user_event_seen":
                            self._state(account, "user_event_seen")
                        self._observe(account, event, received_perf, received_ts_us)
            raise ConnectionError("Account stream closed")

        tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(receive())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _positive(value: Any) -> bool:
        try:
            size = float(value)
            return math.isfinite(size) and size > 0
        except (ValueError, TypeError):
            return False

    def _observe(self, account: _Account, event: dict, received_perf: float,
                 received_ts_us: int) -> None:
        try:
            self._track(account, event, received_perf)
        except Exception:
            pass                        # order state is a fast path only; the REST read stays the fallback
        kind = event.get("event_type")
        if kind == "order":
            if not self._positive(event.get("size_matched")):
                return
            clob_id = event.get("id")
        else:
            if event.get("status") not in {"MATCHED", "MATCHED_NOT_BROADCASTED",
                                            "MINED", "CONFIRMED"}:
                return
            if not self._positive(event.get("size")):
                return
            clob_id = event.get("taker_order_id")
        if not isinstance(clob_id, str) or not clob_id:
            return
        key = clob_id.lower()
        self._prune(account, received_perf)
        if key in account.emitted:
            return
        fields = {name: event[name] for name in (
            "status", "timestamp", "match_time", "trader_side", "size_matched", "size"
        ) if name in event and isinstance(event[name], (str, int, float, bool))}
        if kind == "trade" and isinstance(event.get("id"), str):
            fields["trade_id"] = event["id"]
        fields.update(source=f"user_ws_{kind}", received_ts_us=received_ts_us,
                      received_perf=received_perf)
        account.notices.setdefault(key, (received_perf, fields))
        self._emit_notice(account, key)
        self._prune(account, received_perf)

    def _emit_notice(self, account: _Account, key: str) -> None:
        if key not in account.submissions or key not in account.notices:
            return
        _, submission = account.submissions[key]
        _, notice = account.notices[key]
        elapsed = notice["received_perf"] - submission["post_started_perf"]
        if elapsed < 0:
            # A prior use of this hash must not time a later submission.
            account.notices.pop(key, None)
            return
        order_event_log.emit(
            "fill_notice", mode="live", liquidity="taker", user_id=account.user_id,
            clob_id=key, post_to_notice_ms=round(elapsed * 1000, 3),
            upload_to_notice_ms=round((notice["received_perf"] - submission["upload_complete_perf"]) * 1000, 3)
            if submission["upload_complete_perf"] is not None else None,
            notice_to_http_return_ms=round((submission["post_finished_perf"] - notice["received_perf"]) * 1000, 3)
            if submission["post_finished_perf"] is not None else None,
            **{k: v for k, v in submission.items() if not k.endswith("_perf")},
            **{k: v for k, v in notice.items() if k != "received_perf"},
        )
        account.emitted[key] = (time.perf_counter(), None)
        account.submissions.pop(key, None)
        account.notices.pop(key, None)

    # --- resting bid state (cancel confirm) -------------------------------------------------------------------------

    def note_resting(self, user_id: Any, clob_id: str, sent_perf: float) -> None:
        """A resting bid of this account was posted (send start `sent_perf`): follow its order and trade events."""
        try:
            account = self._accounts.get(user_id)
            if account is None or not clob_id:
                return
            now = time.perf_counter()
            key = str(clob_id).lower()
            entry = account.resting.get(key)
            if entry is None:
                entry = account.resting[key] = _Resting(sent_perf=float(sent_perf), created=now, last=now)
            for kind, event, t in account.early.pop(key, ()):
                self._apply(account, key, entry, kind, event, t)
            self._prune(account, now)
        except Exception:
            pass

    def _fill_book(self, account: _Account) -> Any:
        if account.fills is None and _fills is not None:
            account.fills = _fills.FillBook()
        return account.fills

    def _track(self, account: _Account, event: dict, t: float) -> None:
        kind = event.get("event_type")
        if kind == "order":
            ids = [event.get("id")]
        elif kind == "trade":
            ids = [event.get("taker_order_id")] + [m.get("order_id") for m in event.get("maker_orders") or ()
                                                    if isinstance(m, dict)]
        else:
            return
        for oid in ids:
            if not isinstance(oid, str) or not oid:
                continue
            key = oid.lower()
            entry = account.resting.get(key)
            if entry is None:
                early = account.early.setdefault(key, [])
                if len(early) < 32:
                    early.append((kind, event, t))
                while len(account.early) > self.EARLY_LIMIT:
                    account.early.popitem(last=False)
                continue
            self._apply(account, key, entry, kind, event, t)

    def _apply(self, account: _Account, key: str, entry: _Resting, kind: str, event: dict, t: float) -> None:
        entry.last = max(entry.last, time.perf_counter())
        if kind == "order":
            size = None
            if event.get("size_matched") is not None:
                try:
                    size = float(event["size_matched"])
                except (TypeError, ValueError):
                    size = None
                if size is not None and math.isfinite(size):
                    entry.size_matched = max(entry.size_matched, size)      # cumulative: only grows
                    entry.matched_seen = True
                else:
                    size = None
            kind_type = str(event.get("type") or "").upper()
            status = str(event.get("status") or "").upper()
            if kind_type in self.DONE_TYPES or status in self.DONE_STATUSES:
                if not entry.canceled:
                    entry.canceled, entry.canceled_perf = True, t
            if entry.canceled and size is not None:
                entry.final_size = True         # the size at or after the cancel, not an older PLACEMENT size
        else:
            book = self._fill_book(account)
            if book is not None:
                for leg in _fills.legs(event, lambda oid, _e: oid.lower() == key):
                    book.apply(leg)
        waiter = account.waiters.get(key)
        if waiter is not None:
            waiter.set()

    def _legs_of(self, account: _Account, key: str) -> list:
        book = account.fills
        if book is None:
            return []
        return [f for f in book.fills.values() if f.clob_order_id == key]

    def healthy(self, user_id: Any, since_perf: float | None = None) -> str | None:
        """None when the stream is live with no gap since `since_perf`; else why not (no_stream, gap, stale)."""
        account = self._accounts.get(user_id)
        if account is None or account.state not in ("subscription_sent", "user_event_seen"):
            return "no_stream"
        if account.connected_at is None:
            return "gap"
        if since_perf is not None and account.connected_at > since_perf:
            return "gap"                # the socket (re)connected after the post: events may be lost
        now = time.perf_counter()
        if account.last_pong is None or now - account.last_pong > self.PONG_TIMEOUT:
            return "stale"
        return None

    def resting_final(self, user_id: Any, clob_id: str) -> tuple[float | None, str]:
        """(final matched shares, "ws") when the stream KNOWS the bid is off the book and its fills; else
        (None, why): not_noted, no_stream, gap, stale, open, no_size, failed_fill, ambiguous."""
        account = self._accounts.get(user_id)
        if account is None:
            return None, "no_stream"
        key = str(clob_id).lower()
        entry = account.resting.get(key)
        if entry is None:
            return None, "not_noted"
        why = self.healthy(user_id, entry.sent_perf)
        if why is not None:
            return None, why
        if not entry.canceled:
            return None, "open"
        if not entry.final_size:
            return None, "no_size"
        legs = self._legs_of(account, key)
        if any(f.reversed for f in legs):
            return None, "failed_fill"          # a reversed trade: the REST record decides
        booked = sum(f.booked for f in legs)
        if abs(booked - entry.size_matched) > 1e-6:
            return None, "ambiguous"            # a trade event not here yet (or an extra one)
        return entry.size_matched, "ws"

    async def wait_resting_final(self, user_id: Any, clob_id: str, timeout_s: float) -> tuple[float | None, str]:
        """resting_final, waiting up to `timeout_s` for the events when the stream is healthy (returns at once when
        it is not: no stream, a gap, stale, an order not noted)."""
        deadline = time.perf_counter() + max(float(timeout_s), 0.0)
        key = str(clob_id).lower()
        while True:
            matched, why = self.resting_final(user_id, key)
            if matched is not None or why not in ("open", "no_size", "ambiguous"):
                return matched, why
            left = deadline - time.perf_counter()
            if left <= 0:
                return None, f"timeout_{why}"
            account = self._accounts.get(user_id)
            if account is None:
                return None, "no_stream"
            waiter = account.waiters.get(key)
            if waiter is None:
                waiter = account.waiters[key] = asyncio.Event()
            waiter.clear()
            try:
                await asyncio.wait_for(waiter.wait(), left)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _wake_all(account: _Account) -> None:
        for waiter in list(account.waiters.values()):
            waiter.set()

    def _prune(self, account: _Account, now: float) -> None:
        for key in [k for k, e in account.resting.items() if now - e.last > self.CACHE_TTL]:
            account.resting.pop(key, None)
        while len(account.resting) > self.CACHE_LIMIT:
            account.resting.popitem(last=False)
        while len(account.early) > self.EARLY_LIMIT:
            account.early.popitem(last=False)
        for key in [k for k in account.waiters if k not in account.resting]:
            account.waiters.pop(key, None)
        book = account.fills
        if book is not None and len(book.fills) > self.CACHE_LIMIT:
            keep = set(account.resting)
            book.fills = {k: f for k, f in book.fills.items() if f.clob_order_id in keep}
        for cache in (account.notices, account.submissions, account.emitted):
            while cache:
                _, (created, _) = next(iter(cache.items()))
                if len(cache) <= self.CACHE_LIMIT and now - created <= self.CACHE_TTL:
                    break
                cache.popitem(last=False)


fill_latency_stream = FillLatencyStream()
