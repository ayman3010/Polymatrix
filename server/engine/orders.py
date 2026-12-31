"""OrderManager: one order state machine for a LiveVenue or a PaperVenue (docs/engine_plan.md section 2).

    place(intent):  gate.check -> WAL record (state "sending", fsync) -> venue.post -> state from the ack
                    -> the paper twin (optional) runs in its own task after the send; its exceptions are isolated
    on_order_event: the cumulative size_matched of the order (never a sum of deltas); CANCELLATION closes it
    on_trade_event: fills by (trade_id, our order id) through fills.FillBook; FAILED reverses; CONFIRMED is final

Events for a clob id that is not known yet (the WS can be faster than the HTTP ack) wait in a small buffer and are
applied at the ack. Nothing here sends a live order in this build: LiveVenue.post raises LiveDisabled.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Protocol

from . import fills as fl
from .ledger import Ledger
from .risk import BotRisk, Intent, RiskGate

log = logging.getLogger(__name__)


class State(str, Enum):
    SENDING = "sending"
    OPEN = "open"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELING = "canceling"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"


TERMINAL = {State.FILLED, State.CANCELED, State.REJECTED, State.EXPIRED}
ALLOWED = {
    State.SENDING: {State.OPEN, State.PARTIAL, State.FILLED, State.CANCELED, State.REJECTED},
    State.OPEN: {State.PARTIAL, State.FILLED, State.CANCELING, State.CANCELED, State.EXPIRED},
    State.PARTIAL: {State.PARTIAL, State.FILLED, State.CANCELING, State.CANCELED, State.EXPIRED},
    State.CANCELING: {State.PARTIAL, State.FILLED, State.CANCELED, State.OPEN},
}


@dataclass
class Order:
    order_key: str
    bot_id: str
    stage_id: str | None
    mode: str
    condition_id: str
    token_id: str
    outcome: str
    side: str
    price: float
    size: float
    state: State = State.SENDING
    clob_id: str | None = None
    size_matched: float = 0.0
    booked: float = 0.0                 # booked fill size from trade events (can come before the order event)
    reason: str | None = None
    created_t: float = field(default_factory=time.time)
    updated_t: float = field(default_factory=time.time)

    def row(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        return d

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.size - max(self.size_matched, self.booked)) * self.price


class Venue(Protocol):
    mode: str

    async def post(self, order: Order) -> dict: ...

    async def cancel(self, order: Order) -> bool: ...


class LiveDisabled(RuntimeError):
    pass


class LiveVenue:
    """The TradingClient venue. Disabled in this build: the cutover of each bot (step 7 and later) needs the owner."""
    mode = "live"
    ENABLED = False

    def __init__(self, client: Any = None):
        self.client = client

    async def post(self, order: Order) -> dict:
        raise LiveDisabled("live posts are off in the engine build (docs/engine_plan.md step 7 needs the owner)")

    async def cancel(self, order: Order) -> bool:
        raise LiveDisabled("live cancels are off in the engine build")


try:                                    # the shared fill model of step 1 (PR #257: research/common/fill_model.py)
    from backtesting.research.common import fill_model as FILL_MODEL  # type: ignore
except Exception:                       # pragma: no cover - depends on the import path
    FILL_MODEL = None


class PaperVenue:
    """Paper orders. post() rests the order; fill() makes the user-WS events of a fill, so paper and live orders go
    through the same event path. The fill decision belongs to the shared fill model (step 1) when it lands; until
    then only an explicit fill() fills."""
    mode = "paper"

    def __init__(self) -> None:
        self.manager: "OrderManager | None" = None
        self.fill_model = FILL_MODEL

    async def post(self, order: Order) -> dict:
        return {"clob_id": f"paper-{uuid.uuid4().hex}", "status": "live"}

    async def cancel(self, order: Order) -> bool:
        return True

    def fill(self, order: Order, size: float, price: float | None = None, statuses=("MATCHED",),
             trade_id: str | None = None) -> str:
        trade_id = trade_id or f"ptrade-{uuid.uuid4().hex}"
        price = order.price if price is None else price
        m = self.manager
        assert m is not None and order.clob_id
        for st in statuses:
            m.on_trade_event({"event_type": "trade", "id": trade_id, "status": st, "market": order.condition_id,
                              "asset_id": order.token_id, "side": "SELL" if order.side == "BUY" else "BUY",
                              "price": price, "size": size, "taker_order_id": f"ptaker-{trade_id}",
                              "maker_orders": [{"order_id": order.clob_id, "asset_id": order.token_id,
                                                "matched_amount": size, "price": price,
                                                "outcome": order.outcome}]})
        m.on_order_event({"event_type": "order", "id": order.clob_id, "type": "UPDATE",
                          "size_matched": order.size_matched + size, "original_size": order.size})
        return trade_id


class OrderManager:
    PENDING_LIMIT = 1024

    def __init__(self, venue: Venue, gate: RiskGate, ledger: Ledger,
                 twin: Callable[[Intent], Awaitable[Any]] | None = None, clock: Callable[[], float] = time.time):
        self.venue = venue
        self.gate = gate
        self.ledger = ledger
        self.twin = twin
        self.clock = clock
        self.orders: dict[str, Order] = {}
        self.by_clob: dict[str, str] = {}
        self.book = fl.FillBook(clock)
        self.pending: OrderedDict[str, list[tuple[str, dict]]] = OrderedDict()
        self.twin_errors = 0
        self.tasks: set[asyncio.Task] = set()
        if isinstance(venue, PaperVenue):
            venue.manager = self

    @property
    def mode(self) -> str:
        return self.venue.mode

    def _risk(self, o: Order) -> BotRisk | None:
        return self.gate.bots.get(o.bot_id)

    def _save(self, o: Order) -> None:
        o.updated_t = self.clock()
        self.ledger.record("order", o.order_key, o.row())

    def _move(self, o: Order, new: State, reason: str | None = None) -> bool:
        if o.state == new and new != State.PARTIAL:
            return False
        if o.state in TERMINAL or new not in ALLOWED.get(o.state, set()):
            log.warning("order %s: no move %s -> %s", o.order_key, o.state.value, new.value)
            return False
        o.state = new
        if reason:
            o.reason = reason
        r = self._risk(o)
        if r:
            if new in TERMINAL:
                r.order_closed(o.order_key)
            else:
                r.order_remaining(o.order_key, o.remaining_usd)
        return True

    # ---- place / cancel -------------------------------------------------------------------------------------------
    async def place(self, it: Intent, stage_id: str | None = None) -> Order:
        d = self.gate.check(it)
        now = self.clock()
        o = Order(order_key=uuid.uuid4().hex, bot_id=it.bot_id, stage_id=stage_id, mode=self.mode,
                  condition_id=it.condition_id, token_id=it.token_id, outcome=it.outcome, side=it.side.upper(),
                  price=float(it.price), size=float(it.size), created_t=now, updated_t=now)
        if not d.ok:
            o.state, o.reason = State.REJECTED, f"gate:{d.reason}"
            return o                                    # a refusal is not a ledger row (the gate counts it)
        self.orders[o.order_key] = o
        r = self._risk(o)
        if r:
            r.order_open(o.order_key, o.condition_id, o.outcome, o.remaining_usd)   # counted before the post
        try:
            self._save(o)                               # WAL fsync BEFORE the post
        except Exception as e:
            o.state, o.reason = State.REJECTED, f"ledger:{type(e).__name__}"
            if r:
                r.order_closed(o.order_key)
            return o
        try:
            ack = await self.venue.post(o)
        except Exception as e:
            self._move(o, State.REJECTED, f"post:{type(e).__name__}: {str(e)[:120]}")
            self._save(o)
            return o
        self._ack(o, ack)
        if self.twin is not None:
            task = asyncio.get_running_loop().create_task(self._run_twin(it))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return o

    async def _run_twin(self, it: Intent) -> None:
        try:
            await self.twin(it)
        except Exception:
            self.twin_errors += 1
            log.exception("paper twin failed")

    def _ack(self, o: Order, ack: dict) -> None:
        status = str(ack.get("status") or "").lower()
        o.clob_id = (ack.get("clob_id") or "").lower() or None
        if status in ("live", "delayed", "matched", "unmatched") and o.clob_id:
            self.by_clob[o.clob_id] = o.order_key
            self._move(o, State.OPEN)
            sm = float(ack.get("size_matched") or 0)
            if sm > 0:
                self._matched(o, sm)
            if status == "unmatched" and o.state not in TERMINAL:   # FAK rest canceled at once
                self._move(o, State.CANCELED, "unmatched")
        else:
            self._move(o, State.REJECTED, f"ack:{status or 'none'}:{str(ack.get('error') or '')[:120]}")
        self._save(o)
        for kind, ev in self.pending.pop(o.clob_id or "", []):
            (self.on_order_event if kind == "order" else self.on_trade_event)(ev)

    async def cancel(self, order_key: str) -> bool:
        o = self.orders.get(order_key)
        if not o or o.state in TERMINAL:
            return False
        self._move(o, State.CANCELING)
        self._save(o)
        try:
            ok = await self.venue.cancel(o)
        except Exception as e:
            log.warning("cancel %s failed: %s", order_key, type(e).__name__)
            return False
        if ok and o.state == State.CANCELING:
            self._move(o, State.CANCELED, "cancel")
            self._save(o)
        return bool(ok)

    # ---- user-WS events -------------------------------------------------------------------------------------------
    def _buffer(self, clob_id: str, kind: str, ev: dict) -> None:
        self.pending.setdefault(clob_id, []).append((kind, ev))
        while len(self.pending) > self.PENDING_LIMIT:
            self.pending.popitem(last=False)

    def _matched(self, o: Order, cumulative: float) -> None:
        if cumulative <= o.size_matched + 1e-12:
            return                                      # a repeat or an older event: size never goes down
        o.size_matched = min(cumulative, o.size)
        self._move(o, State.FILLED if o.size_matched >= o.size - 1e-9 else State.PARTIAL)

    def on_order_event(self, ev: dict) -> None:
        cid = str(ev.get("id") or "").lower()
        key = self.by_clob.get(cid)
        if key is None:
            if cid:
                self._buffer(cid, "order", ev)
            return
        o = self.orders[key]
        before = (o.state, o.size_matched)
        try:
            self._matched(o, float(ev.get("size_matched") or 0))
        except (TypeError, ValueError):
            pass
        if str(ev.get("type") or "").upper() == "CANCELLATION" and o.state not in TERMINAL:
            self._move(o, State.CANCELED, "venue_cancel")
        if (o.state, o.size_matched) != before:
            self._save(o)

    def on_trade_event(self, ev: dict) -> list[fl.Fill]:
        changed = []
        legs = fl.legs(ev, lambda oid, entry: True)
        for leg in legs:
            key = self.by_clob.get(leg.clob_order_id)
            if key is None:
                if leg.liquidity == "taker" and str(ev.get("trader_side") or "").upper() != "TAKER":
                    continue                            # the taker of this trade is another trader
                self._buffer(leg.clob_order_id, "trade", {**ev, "maker_orders": [
                    m for m in ev.get("maker_orders") or () if str(m.get("order_id", "")).lower() == leg.clob_order_id]}
                    if leg.liquidity == "maker" else {**ev, "maker_orders": []})
                continue
            o = self.orders[key]
            res = self.book.apply(leg)
            if res is None:
                continue
            f, delta = res
            o.booked = self.book.booked_by_order(leg.clob_order_id)
            r = self._risk(o)
            if r and delta:
                r.fill(o.order_key, o.condition_id, o.outcome, leg.side, delta, leg.price, self.clock())
                if o.state not in TERMINAL:
                    r.order_remaining(o.order_key, o.remaining_usd)
            self.ledger.record("fill", f"{f.trade_id}:{f.clob_order_id}",
                               f.row(order_key=o.order_key, bot_id=o.bot_id, mode=o.mode))
            changed.append(f)
        return changed

    # ---- restart --------------------------------------------------------------------------------------------------
    def rebuild(self, records: list[dict]) -> None:
        """Rebuild orders, fills and risk counters from the WAL (the last snapshot of each key wins)."""
        last: dict[tuple, dict] = {}
        for r in records:
            last[(r["kind"], r["key"])] = r
        for (kind, _), r in sorted(last.items(), key=lambda kv: kv[1]["seq"]):
            row = r["row"]
            if kind == "order":
                o = Order(**{**row, "state": State(row["state"])})
                self.orders[o.order_key] = o
                if o.clob_id:
                    self.by_clob[o.clob_id] = o.order_key
                rk = self._risk(o)
                if rk and o.state not in TERMINAL:
                    rk.order_open(o.order_key, o.condition_id, o.outcome, o.remaining_usd)
        for (kind, _), r in sorted(last.items(), key=lambda kv: kv[1]["seq"]):
            if kind != "fill":
                continue
            row = r["row"]
            self.book.load([row])
            o = self.orders.get(row["order_key"])
            rk = self._risk(o) if o else None
            booked = 0.0 if row["reversed"] else row["size"]
            if rk and booked:
                rk.fill(o.order_key, o.condition_id, o.outcome, row["side"], booked, row["price"], row["first_t"])
        for o in self.orders.values():
            if o.clob_id:
                o.booked = self.book.booked_by_order(o.clob_id)
            rk = self._risk(o)
            if rk and o.state not in TERMINAL:
                rk.order_remaining(o.order_key, o.remaining_usd)
