"""Risk gate (docs/engine_plan.md section 2; docs/risk.md). It reads only in-memory counters and fails closed: an
error in a check, an unknown bot, a stale registry or a lagging ledger refuses the post.

Checks, in this order (the first that fails gives the reason):
    gate_error      any exception in the checks
    unknown_bot     no counters for the bot
    registry_stale  the last full registry read is older than REGISTRY_MAX_AGE_S (or never happened)
    ledger_lag      the oldest ledger record not yet in Postgres is older than ledger.MAX_LAG_S
    paused          the pause set of the bot is not empty (each writer adds or removes only its own reason)
    stage_size      the order is larger than the stage size of the spec
    stop            opening P&L + settled P&L <= -stop_usd
    net_budget      budget + opening P&L + settled P&L - at risk (unsettled fill cost + open orders + this order) < 0
    market_cap      control 2: worst-case loss in this market with the order > cap (_core/market_cap.py)
    day_cap         control 4: orders with a fill on this ET day + open orders >= max_fills_day

SELL orders (exits of held shares) skip the money checks: they lower the exposure.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from _core import market_cap as mc

from .ledger import MAX_LAG_S

REGISTRY_MAX_AGE_S = 15.0


@dataclass
class Intent:
    bot_id: str
    condition_id: str
    token_id: str
    outcome: str
    side: str
    price: float
    size: float
    outcomes: tuple | None = None       # all outcomes of the market (default: binary)

    @property
    def usd(self) -> float:
        return float(self.price) * float(self.size)


@dataclass
class Decision:
    ok: bool
    reason: str | None = None
    detail: dict = field(default_factory=dict)


@dataclass
class BotRisk:
    bot_id: str
    stop_usd: float
    stage_shares: float | None = None
    stage_usd: float | None = None
    opening_pnl: float = 0.0
    net_budget_usd: float | None = None
    market_cap: str | float = "auto"
    max_fills_day: int | None = None
    realized_pnl: float = 0.0
    pause: set = field(default_factory=set)
    cost: dict = field(default_factory=dict)          # condition_id -> {outcome: USD of booked fills}
    shares: dict = field(default_factory=dict)        # condition_id -> {outcome: shares held}
    settled: set = field(default_factory=set)         # condition_ids settled
    open_orders: dict = field(default_factory=dict)   # order_key -> (condition_id, outcome, remaining USD)
    day_fills: dict = field(default_factory=dict)     # ET day -> {order_key}

    @classmethod
    def from_spec(cls, spec) -> "BotRisk":
        r, s = spec.risk, spec.size
        return cls(bot_id=spec.id, stop_usd=float(r["stop_usd"]), stage_shares=s.get("shares"), stage_usd=s.get("usd"),
                   opening_pnl=float(r.get("opening_pnl", 0.0)), net_budget_usd=r.get("net_budget_usd"),
                   market_cap=r.get("market_cap", "auto"), max_fills_day=r.get("max_fills_day"))

    # ---- counter updates (OrderManager calls these) ----------------------------------------------------------------
    def order_open(self, key: str, condition_id: str, outcome: str, usd: float) -> None:
        self.open_orders[key] = (condition_id, outcome, max(0.0, float(usd)))

    def order_remaining(self, key: str, usd: float) -> None:
        if key in self.open_orders:
            c, o, _ = self.open_orders[key]
            self.open_orders[key] = (c, o, max(0.0, float(usd)))

    def order_closed(self, key: str) -> None:
        self.open_orders.pop(key, None)

    def fill(self, key: str, condition_id: str, outcome: str, side: str, d_shares: float, price: float,
             t: float) -> None:
        """A change of booked size (negative for a reversal)."""
        sign = 1.0 if str(side).upper() == "BUY" else -1.0
        c = self.cost.setdefault(condition_id, {})
        h = self.shares.setdefault(condition_id, {})
        c[outcome] = c.get(outcome, 0.0) + sign * d_shares * price
        h[outcome] = h.get(outcome, 0.0) + sign * d_shares
        day = mc.et_day(t)
        if d_shares > 0:
            self.day_fills.setdefault(day, set()).add(key)

    def settle(self, condition_id: str, pnl: float) -> None:
        if condition_id not in self.settled:
            self.settled.add(condition_id)
            self.realized_pnl += float(pnl)

    # ---- views -----------------------------------------------------------------------------------------------------
    def open_usd(self, condition_id: str | None = None) -> dict:
        out: dict = {}
        for c, o, usd in self.open_orders.values():
            if condition_id is None or c == condition_id:
                out[o if condition_id else c] = out.get(o if condition_id else c, 0.0) + usd
        return out

    def at_risk(self) -> float:
        fills = sum(max(0.0, sum(v.values())) for c, v in self.cost.items() if c not in self.settled)
        return fills + sum(usd for _, _, usd in self.open_orders.values())

    def fills_today(self, now: float) -> int:
        return len(self.day_fills.get(mc.et_day(now), ()))


class RiskGate:
    def __init__(self, ledger_lag: Callable[[], float], clock: Callable[[], float] = time.time):
        self.bots: dict[str, BotRisk] = {}
        self.ledger_lag = ledger_lag
        self.clock = clock
        self.registry_read_t: float | None = None
        self.refusals: dict[str, int] = {}

    def mark_registry_read(self, t: float | None = None) -> None:
        self.registry_read_t = self.clock() if t is None else t

    def check(self, it: Intent) -> Decision:
        try:
            d = self._check(it)
        except Exception as e:
            d = Decision(False, "gate_error", {"error": f"{type(e).__name__}: {str(e)[:200]}"})
        if not d.ok:
            self.refusals[d.reason] = self.refusals.get(d.reason, 0) + 1
        return d

    def _check(self, it: Intent) -> Decision:
        now = self.clock()
        b = self.bots.get(it.bot_id)
        if b is None:
            return Decision(False, "unknown_bot")
        if self.registry_read_t is None or now - self.registry_read_t > REGISTRY_MAX_AGE_S:
            return Decision(False, "registry_stale")
        lag = float(self.ledger_lag())
        if lag > MAX_LAG_S:
            return Decision(False, "ledger_lag", {"lag_s": round(lag, 3)})
        if b.pause:
            return Decision(False, "paused", {"reasons": sorted(b.pause)})
        if not (it.price > 0 and it.size > 0):
            return Decision(False, "bad_order")
        if b.stage_shares is not None and it.size > float(b.stage_shares) + 1e-9:
            return Decision(False, "stage_size", {"size": it.size, "stage": b.stage_shares})
        if b.stage_usd is not None and it.usd > float(b.stage_usd) + 1e-9:
            return Decision(False, "stage_size", {"usd": it.usd, "stage": b.stage_usd})
        if str(it.side).upper() != "BUY":
            return Decision(True)
        pnl = b.opening_pnl + b.realized_pnl
        if pnl <= -b.stop_usd + 1e-9:
            return Decision(False, "stop", {"pnl": round(pnl, 6), "stop": b.stop_usd})
        budget = float(b.net_budget_usd if b.net_budget_usd is not None else b.stop_usd)
        left = budget + pnl - b.at_risk() - it.usd
        if left < -1e-9:
            return Decision(False, "net_budget", {"left": round(left, 6)})
        cap = (mc.cap_usd(b.stop_usd, it.usd) if b.market_cap == "auto" else float(b.market_cap))
        refused, loss = mc.refuse(b.cost.get(it.condition_id, {}), b.shares.get(it.condition_id, {}),
                                  b.open_usd(it.condition_id), it.outcome, it.usd, cap, it.outcomes)
        if refused:
            return Decision(False, "market_cap", {"loss": loss, "cap": cap})
        if b.max_fills_day is not None:
            today = b.day_fills.get(mc.et_day(now), set())
            n = len(today) + sum(1 for k in b.open_orders if k not in today)
            if n >= b.max_fills_day:
                return Decision(False, "day_cap", {"filled_plus_open": n, "cap": b.max_fills_day})
        return Decision(True)
