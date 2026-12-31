"""Receipt-clock broker, aggregate queues and one conserved portfolio ledger."""
from __future__ import annotations

import hashlib
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal

from . import hold_model
from .config import (ACTIVITY_HOLD, MOVE_ACTIVITY_HOLD, REGRESSION_HOLD, RUN_HOLD, RUN_HOLD_FLOOR_US, RUN_HOLD_NORUN_MS,
                     RUN_HOLD_PROBE_US, RUN_HOLD_SHARES, RUN_HOLD_WINDOW_US, Config, measured_hold_us)
from .types import DAY, ZERO, ONE, Cancel, Event, Label, Market, OrderIntent


@dataclass
class Order:
    id: str
    intent: OrderIntent
    submitted_us: int
    remaining: Decimal
    reserve: Decimal = ZERO
    status: str = "pending"
    arrival_us: int | None = None
    filled: Decimal = ZERO
    reject_reason: str | None = None


class Broker:
    def __init__(self, markets, books, config: Config, record, notify, schedule_match=None):
        self.markets = {m.slug: m for m in markets}
        self.books, self.config, self.record, self.notify = books, config, record, notify
        # Called with (time, order id) when the venue holds a marketable order for its taker delay.
        self.schedule_match = schedule_match
        # With config.hold_model REGRESSION_HOLD: the HoldInputs of the simulator. hold_draws counts the model holds
        # and their fallbacks, and the draws by book activity (ACTIVITY_HOLD).
        self.hold_inputs = None
        self.hold_draws = defaultdict(int)
        self.cash = config.initial_cash
        self.orders = {}
        # RUN_HOLD: per held order, its arrival, the ask at arrival and the book (its outcome's asks at or under its
        # limit) at each venue update until the decision at arrival + RUN_HOLD_WINDOW_US.
        self.run_orders = {}
        self.positions = defaultdict(lambda: ZERO)
        self.down_positions = defaultdict(lambda: ZERO)
        self.outcome_basis = defaultdict(lambda: ZERO)
        self.basis = defaultdict(lambda: ZERO)
        self.market_cashflow = defaultdict(lambda: ZERO)
        self.rebates = defaultdict(lambda: ZERO)
        self.rebates_by_role = {"maker": ZERO, "taker": ZERO}
        self.fees = defaultdict(lambda: ZERO)
        self.receivables = {}
        self.settled = set()
        self.mode = defaultdict(lambda: "normal")
        # Our own taker consumption per price level, remembered with the displayed
        # quantity it was taken from. The recorded feed never contains our orders, so
        # the level stays depleted until the feed itself updates that quantity.
        self.consumed = {}
        self.queues = defaultdict(deque)
        # With config.queue_cancels: prints at a resting order's price since the feed last updated that level.
        self.printed = defaultdict(lambda: ZERO)
        self.rebate_pending_by_role = {"maker": ZERO, "taker": ZERO}
        self.uncertain = {}
        self.resting = {}
        self.peak_committed = ZERO
        self.traded_notional = ZERO

    @property
    def reserved(self):
        return sum((o.reserve for o in self.orders.values()), ZERO)

    @property
    def rebate_pending(self):
        return sum(self.rebate_pending_by_role.values(), ZERO)

    @property
    def committed(self):
        return self.reserved + sum(self.basis.values(), ZERO)

    def asset_committed(self, asset):
        total = sum((v for slug, v in self.basis.items() if self.markets[slug].asset == asset), ZERO)
        return total + sum((o.reserve for o in self.orders.values()
                            if o.reserve and self.markets[o.intent.market].asset == asset), ZERO)

    def _invariants(self, now=None):
        if self.cash < 0 or self.reserved > self.cash + Decimal("0.0000001"):
            raise AssertionError("Cash/reserve conservation failure")
        if any(q < 0 for positions in (self.positions, self.down_positions) for q in positions.values()):
            raise AssertionError("Naked short inventory")
        self.peak_committed = max(self.peak_committed, self.committed)

    def submit(self, intent: OrderIntent, now: int):
        oid = f"o{len(self.orders) + 1}"
        order = Order(oid, intent, now, intent.size)
        self.orders[oid] = order
        self.record("order", now, order_id=oid, action="submit", intent=intent)
        if intent.market not in self.markets:
            order.reject_reason = "unknown_market"
        elif not self.markets[intent.market].start_us <= now < self.markets[intent.market].end_us:
            order.reject_reason = "outside_lifecycle"
        elif intent.outcome not in {"Up", "Down"}:
            order.reject_reason = "outcome"
        elif (intent.side not in {"BUY", "SELL"} or not intent.size.is_finite()
              or not intent.limit.is_finite() or intent.size <= 0 or not ZERO < intent.limit < ONE):
            order.reject_reason = "size_or_price"
        else:
            order.reject_reason = self._reserve(order)
        self._invariants(now)
        return oid

    def _reject(self, order, now, reason, detail=None):
        order.status, order.reserve = "rejected", ZERO
        order.reject_reason = reason
        self.record("order", now, order_id=order.id, action="reject", reason=reason, detail=detail)
        self.notify(now, "order", order.id, "rejected", order.filled)

    def inventory(self, outcome):
        return self.positions if outcome == "Up" else self.down_positions

    def levels(self, market, outcome, side):
        book = self.books[market]
        if outcome == "Up":
            return book.asks if side == "BUY" else book.bids
        raw = book.bids if side == "BUY" else book.asks
        return {ONE-p: q for p, q in raw.items()}

    @staticmethod
    def liquidity_key(market, outcome, side, price):
        return ((market, side, price) if outcome == "Up" else
                (market, "SELL" if side == "BUY" else "BUY", ONE-price))

    def _reserve(self, order):
        i = order.intent
        if i.side == "SELL":
            others = sum((o.remaining for o in self.orders.values() if o.id != order.id
                          and o.intent.market == i.market and o.intent.outcome == i.outcome and o.intent.side == "SELL"
                          and o.status in {"resting", "accepted", "pending"} and o.reject_reason is None), ZERO)
            return "inventory" if i.size + others > self.inventory(i.outcome)[i.market] else None
        needed = self.config.reserve(i.size, i.limit)
        if needed > self.cash - self.reserved:
            return "cash"
        market = self.markets[i.market]
        per_market = self.basis[i.market] + sum((o.reserve for o in self.orders.values() if o.intent.market == i.market), ZERO)
        per_asset = sum((v for slug, v in self.basis.items() if self.markets[slug].asset == market.asset), ZERO)
        per_asset += sum((o.reserve for o in self.orders.values() if o.reserve and self.markets[o.intent.market].asset == market.asset), ZERO)
        if (per_market + needed > self.config.initial_cash * self.config.market_risk
                or per_asset + needed > self.config.initial_cash * self.config.asset_risk
                or self.committed + needed > self.config.initial_cash * self.config.total_risk):
            return "risk"
        order.reserve = needed
        return None

    def arrive(self, oid, now):
        order = self.orders[oid]
        if order.status != "pending":
            return
        if order.reject_reason:
            return self._reject(order, now, order.reject_reason)
        i = order.intent
        if i.market not in self.markets:
            return self._reject(order, now, "unknown_market")
        m, book = self.markets[i.market], self.books[i.market]
        if i.outcome == "Down" and (i.tif not in {"FAK", "FOK"} or i.post_only):
            return self._reject(order, now, "down_passive_not_supported")
        if i.side not in {"BUY", "SELL"} or i.tif not in {"FAK", "FOK", "GTC", "GTD"}:
            return self._reject(order, now, "order_type")
        if not (i.size.is_finite() and i.limit.is_finite() and i.size >= m.min_size and ZERO < i.limit < ONE):
            return self._reject(order, now, "size_or_price")
        if i.limit % book.tick or (i.post_only and i.tif not in {"GTC", "GTD"}):
            return self._reject(order, now, "tick_or_post_only")
        if i.tif == "GTD" and i.expires_us is None:
            return self._reject(order, now, "missing_expiry")
        if not m.start_us <= now < m.end_us or (i.expires_us is not None and now >= i.expires_us):
            return self._reject(order, now, "outside_lifecycle")
        mode = self.mode[i.market]
        if mode in {"halt", "cancel_only"} or (mode == "post_only" and not i.post_only):
            return self._reject(order, now, f"venue_{mode}")
        canonical_side = i.side if i.outcome == "Up" else ("SELL" if i.side == "BUY" else "BUY")
        if not book.usable(now, self.config, canonical_side, passive=i.tif not in {"FAK", "FOK"}):
            return self._reject(order, now, "unavailable_book", book.view(now, self.config).reason or "Required trading side has no quotes")
        order.status, order.arrival_us = "accepted", now
        levels = self.levels(i.market, i.outcome, i.side)
        crossing = (i.limit >= min(levels) if i.side == "BUY" else i.limit <= max(levels))
        if crossing and i.post_only:
            return self._reject(order, now, "post_only_cross")
        self.record("order", now, order_id=oid, action="accept")
        self.notify(now, "order", oid, "accepted", order.filled)
        if (crossing and self.schedule_match is not None and self.config.hold_model == RUN_HOLD and i.side == "BUY"
                and self.config.drawn_hold(now, m)):
            snap = self._run_snapshot(i)
            self.run_orders[oid] = {"t0": now, "a0": self._run_ask(i, snap), "snaps": [(now, snap)]}
            self.hold_draws["run"] += 1
            # Probes every RUN_HOLD_PROBE_US record the book (a lazy-book replay only advances the book at scheduled
            # work); the last one, at the end of the window, finds the match.
            for t in range(now + RUN_HOLD_PROBE_US, now + RUN_HOLD_WINDOW_US, RUN_HOLD_PROBE_US):
                self.schedule_match(t, oid)
            self.schedule_match(now + RUN_HOLD_WINDOW_US, oid)
            return
        delay = self.taker_delay(now, m, i) if crossing and self.schedule_match is not None else 0
        if delay:
            self.schedule_match(now + delay, oid)
            return
        self._execute(order, now, crossing)

    def taker_delay(self, now, market, intent):
        """The venue hold of a marketable order arriving at now. REGRESSION_HOLD: the regression model on the state
        at send (now less the order delay) when every covariate is known, else a random pick. ACTIVITY_HOLD: a draw
        from the live holds seen at the same book activity, the market's level changes in the 500 ms before the send.
        MOVE_ACTIVITY_HOLD: a draw from the live holds seen at the same Binance move (1 s before the send) and book
        activity; with no Binance feed, the activity draw. Else the configured hold (fixed, the dated rule, or the
        random pick)."""
        key = f"{intent.outcome}|{intent.side}"
        drawn = self.config.drawn_hold(now, market)
        if self.config.hold_model == REGRESSION_HOLD and drawn:
            x = None if self.hold_inputs is None else self.hold_inputs.covariates(market, now - self.config.outbound_us,
                                                                                  intent.outcome)
            if x is not None:
                self.hold_draws["model"] += 1
                return hold_model.hold_us(x, market.slug, key, now, self.config.hold_floor_quantile)
            self.hold_draws["fallback"] += 1
            return measured_hold_us(market.slug, key, now, self.config.hold_floor_quantile)
        activity = move = None
        if self.config.hold_model in (ACTIVITY_HOLD, MOVE_ACTIVITY_HOLD) and drawn:
            activity = self.books[market.slug].changes_in(now - self.config.outbound_us)
            if self.config.hold_model == MOVE_ACTIVITY_HOLD and self.hold_inputs is not None:
                move = self.hold_inputs.abs_move_1s_bp(market, now - self.config.outbound_us)
            self.hold_draws["activity" if move is None else "move_activity"] += 1
        return self.config.taker_delay(now, market, key, activity, move)

    def _run_snapshot(self, i):
        return {p: q for p, q in self.levels(i.market, i.outcome, i.side).items() if p <= i.limit}

    @staticmethod
    def _run_ask(i, snap):
        return min(snap) if snap else i.limit + Decimal("0.01")

    def record_book(self, market, now):
        """RUN_HOLD: keep the book of each held order of this market after a venue update (full-book replays)."""
        for oid, run in self.run_orders.items():
            i = self.orders[oid].intent
            if i.market == market and now <= run["t0"] + RUN_HOLD_WINDOW_US:
                snap = self._run_snapshot(i)
                if snap != run["snaps"][-1][1]:
                    if run["snaps"][-1][0] > now:            # a probe ran first at a later time: keep the order
                        continue
                    run["snaps"].append((now, snap))

    def _run_match(self, oid, now):
        """RUN_HOLD at arrival + RUN_HOLD_WINDOW_US: find the match time from the price run, then match on the book of
        that time (or, for a no-run hold longer than the window, schedule the match later on the live book)."""
        run = self.run_orders.pop(oid)
        order = self.orders[oid]; i = order.intent
        t0, a0, snaps = run["t0"], run["a0"], run["snaps"]
        cap = i.limit + Decimal("0.01")
        size = min(self._run_ask(i, self._run_snapshot(i)), cap) - a0
        digest = hashlib.sha1(f"{i.market}|{i.outcome}|{i.side}|{t0}".encode()).digest()
        f = RUN_HOLD_SHARES[int.from_bytes(digest[:4], "big") % len(RUN_HOLD_SHARES)]
        if size <= 0 or f <= 0:
            when = t0 + RUN_HOLD_NORUN_MS[int.from_bytes(digest[4:8], "big") % len(RUN_HOLD_NORUN_MS)] * 1000
            if when > now:
                return self.schedule_match(when, oid)
        else:
            target = a0 + Decimal(str(f)) * size
            when = next((t for t, snap in snaps if self._run_ask(i, snap) >= target), now)
            when = max(when, t0 + RUN_HOLD_FLOOR_US)
        book = next((snap for t, snap in reversed(snaps) if t <= when), snaps[0][1])
        m = self.markets[i.market]
        if not when < m.end_us or (i.expires_us is not None and when >= i.expires_us):
            return self.finish(order, now, "expired", "Taker delay ended after the order lifetime")
        mode = self.mode[i.market]
        if mode in {"halt", "cancel_only"}:
            return self._reject(order, now, f"venue_{mode}")
        for price in sorted(book):
            if order.remaining <= 0:
                break
            take = min(book[price], order.remaining)
            if take > 0:
                self.fill(order, take, price, now, maker=False)
        if order.remaining == 0:
            return self.finish(order, now, "filled")
        return self.finish(order, now, "unfilled_remainder",
                           "Only part of the order could execute within the limit at the run-hold match time" if order.filled else
                           "No executable quantity within the limit at the run-hold match time")

    def match(self, oid, now):
        """Match a marketable order against the venue book at the end of its taker delay."""
        order = self.orders[oid]
        if order.status != "accepted":
            return
        if oid in self.run_orders:
            run = self.run_orders[oid]
            if now < run["t0"] + RUN_HOLD_WINDOW_US:
                snap = self._run_snapshot(order.intent)
                if snap != run["snaps"][-1][1]:
                    run["snaps"].append((now, snap))
                return
            return self._run_match(oid, now)
        i = order.intent
        m, book = self.markets[i.market], self.books[i.market]
        if not now < m.end_us or (i.expires_us is not None and now >= i.expires_us):
            return self.finish(order, now, "expired", "Taker delay ended after the order lifetime")
        mode = self.mode[i.market]
        if mode in {"halt", "cancel_only"} or (mode == "post_only" and not i.post_only):
            return self._reject(order, now, f"venue_{mode}")
        canonical_side = i.side if i.outcome == "Up" else ("SELL" if i.side == "BUY" else "BUY")
        if not book.usable(now, self.config, canonical_side, passive=i.tif not in {"FAK", "FOK"}):
            return self._reject(order, now, "unavailable_book", book.view(now, self.config).reason or "Required trading side has no quotes")
        levels = self.levels(i.market, i.outcome, i.side)
        self._execute(order, now, i.limit >= min(levels) if i.side == "BUY" else i.limit <= max(levels))

    def _execute(self, order, now, crossing):
        oid, i = order.id, order.intent
        book = self.books[i.market]
        if crossing:
            plan = self._taker_plan(order)
            if i.tif == "FOK" and sum((q for _, _, q in plan), ZERO) < order.remaining:
                return self.finish(order, now, "fok_unfilled", "Not enough executable liquidity within the limit to fill the entire FOK order")
            displayed = self.levels(i.market, i.outcome, i.side)
            for raw_price, fill_price, size in plan:
                key = self.liquidity_key(i.market, i.outcome, i.side, raw_price)
                self.consumed[key] = (self.used(key, displayed[raw_price]) + size, displayed[raw_price])
                self.fill(order, size, fill_price, now, maker=False)
        if order.remaining == 0:
            return self.finish(order, now, "filled")
        if i.tif in {"FAK", "FOK"}:
            return self.finish(order, now, "unfilled_remainder",
                               "Best executable quote was outside the order limit at arrival" if not crossing else
                               "Only part of the order could execute within the limit and liquidity caps; remainder cancelled" if order.filled else
                               "No executable quantity within the limit after price allowance, depth and participation caps")
        order.status, order.arrival_us = "resting", now
        self.resting[oid] = order
        queue = self.queues[i.market, i.side, i.limit]
        levels = book.bids if i.side == "BUY" else book.asks
        ahead = levels.get(i.limit, ZERO) * self.config.queue_ahead_fraction
        external = sum((q for owner, q in queue if owner is None), ZERO)
        if ahead > external:
            queue.append([None, ahead - external])
        queue.append([oid, order.remaining])
        self.notify(now, "order", oid, "resting", order.filled)
        self._invariants(now)

    def used(self, key, displayed):
        """Our earlier consumption at this level, while the feed still shows the same quantity."""
        taken = self.consumed.get(key)
        if taken is None:
            return ZERO
        if taken[1] != displayed:
            del self.consumed[key]
            return ZERO
        return taken[0]

    def _taker_plan(self, order):
        i, book = order.intent, self.books[order.intent.market]
        levels = self.levels(i.market, i.outcome, i.side)
        sign = 1 if i.side == "BUY" else -1
        eligible = [(p, q) for p, q in sorted(levels.items(), reverse=i.side == "SELL")
                    if (p <= i.limit if i.side == "BUY" else p >= i.limit)]
        if self.config.top_of_book_only:
            eligible = eligible[:1]
        remaining = min(order.remaining, sum((q for _, q in eligible), ZERO) * self.config.participation)
        plan = []
        for p, raw in eligible:
            fill_price = p + sign * book.tick * self.config.quote_penalty_ticks
            if not ZERO < fill_price < ONE or (fill_price > i.limit if sign == 1 else fill_price < i.limit):
                continue
            available = max(ZERO, raw * self.config.depth_fraction - self.used(self.liquidity_key(i.market, i.outcome, i.side, p), raw))
            q = min(remaining, available)
            if q:
                plan.append((p, fill_price, q))
                remaining -= q
            if remaining <= 0:
                break
        return plan

    def fill(self, order, quantity, price, now, *, maker):
        i = order.intent
        fee = self.config.fee(quantity, price, maker=maker)
        cash_delta = -(quantity * price + fee) if i.side == "BUY" else quantity * price - fee
        inventory = self.inventory(i.outcome)
        basis_key = (i.market, i.outcome)
        if i.side == "BUY":
            order.reserve = max(ZERO, order.reserve - quantity * i.limit - self.config.fee(quantity, min(i.limit, Decimal(".5"))))
            self.basis[i.market] += quantity * price + fee
            self.outcome_basis[basis_key] += quantity * price + fee
            inventory[i.market] += quantity
        else:
            removed_basis = self.outcome_basis[basis_key] * quantity / inventory[i.market]
            self.basis[i.market] -= removed_basis
            self.outcome_basis[basis_key] -= removed_basis
            inventory[i.market] -= quantity
            if inventory[i.market] == 0:
                inventory.pop(i.market)
                self.outcome_basis.pop(basis_key, None)
            if self.basis[i.market] == 0:
                self.basis.pop(i.market, None)
        self.cash += cash_delta
        self.traded_notional += quantity * price
        self.market_cashflow[i.market] += cash_delta
        self.fees[i.market] += fee
        equivalent = self.config.fee(quantity, price, reference=True)
        rebate = equivalent * self.config.maker_rebate_fraction if maker else fee * self.config.taker_rebate_fraction
        # Fee stress does not invent a larger incentive allocation.
        if not maker:
            rebate = equivalent * self.config.taker_rebate_fraction
        self.rebates[i.market] += rebate
        role = "maker" if maker else "taker"
        self.rebates_by_role[role] += rebate
        self.rebate_pending_by_role[role] += rebate
        order.remaining -= quantity
        order.filled += quantity
        self.record("fill", now, order_id=order.id, market=i.market, side=i.side, size=quantity,
                    price=price, outcome=i.outcome, fee=fee, rebate_accrual=rebate, role="maker" if maker else "taker",
                    cash_delta=cash_delta, decision_limit=i.limit, arrival_us=order.arrival_us,
                    book_diagnostics=self.books[i.market].diagnostics(),
                    execution_book={"bids": sorted(self.books[i.market].bids.items(), reverse=True),
                                    "asks": sorted(self.books[i.market].asks.items()),
                                    "receipt_us": self.books[i.market].receipt_us})
        self.notify(now, "fill", order.id, quantity, cash_delta, price)
        self._invariants(now)

    def finish(self, order, now, reason, detail=None):
        if order.status == "resting":
            self.resting.pop(order.id, None)
        order.status, order.reserve = reason, ZERO
        self.record("order", now, order_id=order.id, action=reason, filled=order.filled, detail=detail)
        self.notify(now, "order", order.id, reason, order.filled)
        self._invariants(now)

    def cancel(self, oid, now):
        order = self.orders.get(oid)
        if order is None or order.status not in {"resting", "accepted", "pending"}:
            return
        if self.mode[order.intent.market] == "halt":
            self.record("order", now, order_id=oid, action="cancel_rejected", reason="venue_halt")
            self.notify(now, "order", oid, "cancel_rejected", order.filled)
            return
        self.finish(order, now, "canceled")

    def expire(self, oid, now):
        order = self.orders[oid]
        if order.status in {"resting", "accepted", "pending"}:
            self.finish(order, now, "expired")

    def trade(self, event: Event, now):
        if event.market not in self.markets or event.side not in {"BUY", "SELL"} or not event.size or event.size <= 0:
            return
        m = self.markets[event.market]
        if not m.start_us <= now < m.end_us or self.mode[event.market] in {"halt", "cancel_only"}:
            return
        book = self.books[event.market]
        if not book.valid or now - book.receipt_us > self.config.book_fresh_us:
            self.mark_uncertain(event.market, now, "trade_during_book_gap")
            return
        side = "SELL" if event.side == "BUY" else "BUY"
        # A print through a resting order's price fills it, capped by the print size (the shared fill model,
        # _core/trading/fill_model.print_step; before 2026-11-15 it filled the whole order).
        for order in [o for o in self.resting.values() if o.intent.market == event.market and o.intent.side == side]:
            if event.exchange_us >= order.arrival_us and (
                    event.price < order.intent.limit if side == "BUY" else event.price > order.intent.limit):
                self.fill(order, min(order.remaining, event.size), order.intent.limit, now, maker=True)
                if order.remaining == 0:
                    self.finish(order, now, "filled")
        queue = self.queues[event.market, side, event.price]
        remaining = event.size
        while queue and remaining > 0:
            oid, amount = queue[0]
            if oid is not None:
                order = self.orders[oid]
                if order.status != "resting":
                    queue.popleft()
                    continue
                if event.exchange_us < order.arrival_us:
                    break  # A delayed report cannot fill an order that did not yet exist.
                amount = min(amount, order.remaining)
            q = min(remaining, amount)
            remaining -= q
            queue[0][1] -= q
            if oid is not None:
                self.fill(order, q, event.price, now, maker=True)
                if order.remaining == 0:
                    self.finish(order, now, "filled")
            if queue[0][1] <= 0:
                queue.popleft()

    def watched(self, market):
        """The (side, price) levels of our resting orders in one market, whose feed updates move their queues."""
        return {(o.intent.side, o.intent.limit) for o in self.resting.values() if o.intent.market == market}

    def note_print(self, event: Event):
        """Count a print at a resting order's price, in feed order, so a later level drop is not read as cancels."""
        if event.side not in {"BUY", "SELL"} or not event.size or event.size <= 0:
            return
        key = (event.market, "SELL" if event.side == "BUY" else "BUY", event.price)
        if self.queues.get(key):
            self.printed[key] += event.size

    def level_changed(self, market, side, price, before, after):
        """config.queue_cancels: a displayed size drop at our price that the prints since the last update do not
        explain is cancels. They fall pro rata over the level, so each external amount ahead of our orders loses
        drop x amount / level. Calibrated on the live maker probe (deploy/box/calibrate_maker_fills.py): without
        this, paper fills came about 3 s late and caught only 41% of live fills."""
        key = (market, side, price)
        printed = self.printed.pop(key, ZERO)
        queue = self.queues.get(key)
        drop = before - after - printed
        if not queue or drop <= 0 or before <= 0:
            return
        share = min(ONE, drop / before)
        for entry in queue:
            if entry[0] is None:
                entry[1] -= entry[1] * share
        while queue and queue[0][0] is None and queue[0][1] <= 0:
            queue.popleft()

    def mark_uncertain(self, slug, now, reason):
        if not self.resting or not self.markets[slug].start_us <= now < self.markets[slug].end_us:
            return
        for order in self.orders.values():
            if order.intent.market == slug and order.status == "resting" and order.id not in self.uncertain:
                self.uncertain[order.id] = order.remaining
                self.record("quality", now, market=slug, order_id=order.id, reason=reason, uncertain_size=order.remaining)

    def resolution(self, label: Label, now):
        if label.market in self.settled:
            return ZERO
        if now < self.markets[label.market].end_us:
            raise ValueError("Resolution precedes measurement close")
        self.settled.add(label.market)
        for order in self.orders.values():
            if order.intent.market == label.market and order.status in {"resting", "pending", "accepted"}:
                self.finish(order, now, "resolved")
        quantity = self.positions.pop(label.market, ZERO)
        down_quantity = self.down_positions.pop(label.market, ZERO)
        payout = quantity if label.winner_up else down_quantity
        self.basis.pop(label.market, None)
        for outcome in ("Up", "Down"):
            self.outcome_basis.pop((label.market, outcome), None)
        self.market_cashflow[label.market] += payout
        self.receivables[label.market] = payout
        self.record("settlement", now, market=label.market, quantity=quantity, down_quantity=down_quantity, winner_up=label.winner_up, payout=payout, source=label.source,
                    published_us=label.published_us, historical_availability_known=label.published_us is not None)
        if label.published_us is not None:
            self.notify(now, "settlement", label.market, quantity, down_quantity)
        return payout

    def release(self, slug, now):
        amount = self.receivables.pop(slug, ZERO)
        self.cash += amount
        self.record("cash", now, reason="redemption", market=slug, amount=amount)
        self.notify(now, "cash", amount)
        self._invariants(now)

    def pay_rebates(self, now):
        for role, amount in self.rebate_pending_by_role.items():
            if amount > 0 and amount >= self.config.rebate_minimum:
                self.rebate_pending_by_role[role] = ZERO
                self.cash += amount
                self.record("cash", now, reason="recurring_rebates", role=role, amount=amount)
                self.notify(now, "cash", amount)
                self._invariants(now)

    def equity(self, now):
        lower = upper = self.cash + sum(self.receivables.values(), ZERO) + self.rebate_pending
        uncertain = []
        holdings = [(slug, outcome, quantity) for outcome, inventory in
                    (("Up", self.positions), ("Down", self.down_positions)) for slug, quantity in inventory.items()]
        for slug, outcome, quantity in holdings:
            if quantity <= 0:
                continue
            book = self.books[slug]
            remaining, liquidation = quantity, ZERO
            if book.valid and now - book.receipt_us <= self.config.book_fresh_us:
                for p, size in sorted(self.levels(slug, outcome, "SELL").items(), reverse=True):
                    q = min(remaining, max(ZERO, size * self.config.depth_fraction - self.used(self.liquidity_key(slug, outcome, "SELL", p), size)))
                    liquidation += q * p - self.config.fee(q, p)
                    remaining -= q
                    if remaining <= 0:
                        break
            lower += liquidation
            upper += liquidation + remaining
            if remaining:
                uncertain.append(slug)
        return lower, upper, uncertain
