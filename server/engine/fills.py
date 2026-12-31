"""Fill identity from user-WS trade events (docs/engine_plan.md section 6, first risk).

One fill = one (trade_id, our order id). One trade event can carry 2 of our orders (our taker order and our maker
order, or 2 of our maker orders): that gives 2 fills. The same trade arrives several times (MATCHED, MINED,
CONFIRMED, RETRYING): that is one fill with a new status, never a second fill.

    status      booked   final
    MATCHED     yes      no
    MINED       yes      no
    RETRYING    yes      no
    CONFIRMED   yes      yes      a later FAILED is an anomaly and changes nothing
    FAILED      no       yes      the fill is reversed (booked size 0); a later MATCHED of it changes nothing

The filled size of an ORDER comes from the cumulative `size_matched` of its order events (orders.py), never from a
sum of trade events, so a repeated event cannot add size twice.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable

BOOK = {"MATCHED", "MATCHED_NOT_BROADCASTED", "MINED", "RETRYING", "CONFIRMED"}
RANK = {"MATCHED": 1, "MATCHED_NOT_BROADCASTED": 1, "RETRYING": 2, "MINED": 3, "CONFIRMED": 4, "FAILED": 4}


@dataclass
class Leg:
    """Our part of one trade event."""
    trade_id: str
    clob_order_id: str
    liquidity: str          # maker | taker
    side: str               # BUY | SELL (our side)
    price: float
    size: float
    token_id: str | None
    condition_id: str | None
    outcome: str | None
    status: str
    tx_hash: str | None = None


@dataclass
class Fill:
    trade_id: str
    clob_order_id: str
    liquidity: str
    side: str
    price: float
    size: float
    token_id: str | None
    condition_id: str | None
    outcome: str | None
    status: str
    final: bool = False
    reversed: bool = False
    tx_hash: str | None = None
    first_t: float = field(default_factory=time.time)
    updated_t: float = field(default_factory=time.time)
    anomalies: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return (self.trade_id, self.clob_order_id)

    @property
    def booked(self) -> float:
        return 0.0 if self.reversed else self.size

    def row(self, **extra) -> dict:
        d = asdict(self)
        d.pop("anomalies")
        return {**d, **extra}


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _flip(side: str) -> str:
    return "SELL" if str(side).upper() == "BUY" else "BUY"


def legs(event: dict, ours: Callable[[str, dict], bool]) -> list[Leg]:
    """Our legs of one user-WS (or REST /data/trades) trade event. `ours(order_id, entry)` says if an order id is
    ours; `entry` is the maker_orders item of a maker leg, or the event itself for the taker leg (its trader_side,
    owner and maker_address help in a read-only shadow that does not know our order ids)."""
    if event.get("event_type", "trade") != "trade":
        return []
    trade_id = event.get("id")
    status = str(event.get("status") or "").upper()
    if not isinstance(trade_id, str) or not trade_id or not status:
        return []
    taker_side = str(event.get("side") or "").upper()
    taker_token = event.get("asset_id")
    cond = event.get("market")
    tx = event.get("transaction_hash")
    out: list[Leg] = []
    tid = event.get("taker_order_id")
    if isinstance(tid, str) and tid and ours(tid, event):
        out.append(Leg(trade_id, tid.lower(), "taker", taker_side, _f(event.get("price")), _f(event.get("size")),
                       taker_token, cond, event.get("outcome"), status, tx))
    for m in event.get("maker_orders") or ():
        oid = m.get("order_id")
        if not (isinstance(oid, str) and oid and ours(oid, m)):
            continue
        token = m.get("asset_id") or taker_token
        # Same token: the maker took the other side. The other token (a mint or a merge): the same side.
        side = str(m.get("side") or (taker_side if token != taker_token else _flip(taker_side))).upper()
        out.append(Leg(trade_id, oid.lower(), "maker", side, _f(m.get("price")), _f(m.get("matched_amount")),
                       token, cond, m.get("outcome"), status, tx))
    return out


class FillBook:
    def __init__(self, clock: Callable[[], float] = time.time):
        self.fills: dict[tuple[str, str], Fill] = {}
        self.clock = clock

    def apply(self, leg: Leg) -> tuple[Fill, float] | None:
        """Apply one leg. Returns (fill, change of booked size) when the fill changed, None for a repeat."""
        now = self.clock()
        key = (leg.trade_id, leg.clob_order_id)
        f = self.fills.get(key)
        st = leg.status
        if f is None:
            f = Fill(leg.trade_id, leg.clob_order_id, leg.liquidity, leg.side, leg.price, leg.size, leg.token_id,
                     leg.condition_id, leg.outcome, st, final=st in ("CONFIRMED", "FAILED"), reversed=st == "FAILED",
                     tx_hash=leg.tx_hash, first_t=now, updated_t=now)
            self.fills[key] = f
            return f, f.booked
        if f.final:
            if st != f.status:
                f.anomalies += 1                    # CONFIRMED then FAILED, or FAILED then MATCHED
            return None
        before = f.booked
        if st == "FAILED":
            f.status, f.reversed, f.final = st, True, True
        elif st in BOOK:
            if RANK.get(st, 0) < RANK.get(f.status, 0):
                return None                         # an older status that arrives late
            if st == f.status and leg.size == f.size and (leg.tx_hash or None) == (f.tx_hash or None):
                return None
            f.status, f.final = st, st == "CONFIRMED"
            if leg.size > 0:
                f.size = leg.size
            f.tx_hash = leg.tx_hash or f.tx_hash
        else:
            return None
        f.updated_t = now
        return f, f.booked - before

    def booked_by_order(self, clob_order_id: str) -> float:
        k = clob_order_id.lower()
        return sum(f.booked for f in self.fills.values() if f.clob_order_id == k)

    def load(self, rows: Iterable[dict]) -> None:
        """Rebuild from ledger rows (WAL replay)."""
        for r in rows:
            f = Fill(**{k: r[k] for k in ("trade_id", "clob_order_id", "liquidity", "side", "price", "size",
                                          "token_id", "condition_id", "outcome", "status", "final", "reversed",
                                          "tx_hash", "first_t", "updated_t")})
            self.fills[f.key] = f
