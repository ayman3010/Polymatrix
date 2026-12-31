"""Event simulator with separate venue and delayed strategy state."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import asdict, replace
import gzip
import heapq
import itertools
import json
from pathlib import Path

from .config import MOVE_ACTIVITY_HOLD, REGRESSION_HOLD, Config
from .data import deterministic_gzip
from .execution import Broker
from .hold_model import HoldInputs
from .policy import DevelopmentPolicy
from .state import Book, PriceHistory, ReferenceTimeline
from .types import Cancel, DAY, Event, Forecast, Label, OrderIntent, OrderView, SECOND, View, ZERO, json_value

# Fallback publication delay for recovered labels when no recorded label gives one.
RECOVERED_LABEL_DELAY_US = 120 * SECOND


def recovered_label_delay(labels, markets):
    """Median recorded publication delay after close, used for labels without a recorded time."""
    delays = sorted(l.published_us - markets[l.market].end_us for l in labels if l.published_us is not None)
    return delays[len(delays) // 2] if delays else RECOVERED_LABEL_DELAY_US


def batches(events, config):
    """Bounded reordering for a fixed collector offset, then fixed clock buckets.

    Buckets end by clock, never by inspecting a future exchange timestamp or batch
    identity. The one-event iterator lookahead is never passed to strategy state.
    """
    if config.buffer_us == 0 and config.underlying_offset_us == 0:
        # No clock offset and no collector bucket: receipt order is already the
        # decision order. Rows sharing one receipt timestamp arrived in the same
        # websocket message, so they form one observation; a strategy must never
        # see a half-applied multi-level update. The next row only closes the group.
        previous = None
        group, group_us = [], None
        for event in events:
            if previous is not None and event.key <= previous:
                raise ValueError("Input order or source-row identity is not stable")
            previous = event.key
            if group and event.receipt_us != group_us:
                yield group_us, tuple(group)
                group = []
            group_us = event.receipt_us
            group.append(event)
        if group:
            yield group_us, tuple(group)
        return

    def adjusted():
        pending = []
        previous = None
        for event in events:
            if previous is not None and event.key <= previous:
                raise ValueError("Input order or source-row identity is not stable")
            previous = event.key
            offset = config.underlying_offset_us if event.kind in {"spot", "twap60"} else 0
            effective = event.receipt_us + offset
            heapq.heappush(pending, (effective, event.source, event.row, event))
            watermark = event.receipt_us - abs(config.underlying_offset_us)
            while pending and pending[0][0] <= watermark:
                t, _, _, e = heapq.heappop(pending)
                yield config.buffered(t), e
        while pending:
            t, _, _, e = heapq.heappop(pending)
            yield config.buffered(t), e

    # Same-timestamp rows form one observation (one message, or one bucket).
    for timestamp, group in itertools.groupby(adjusted(), key=lambda pair: pair[0]):
        yield timestamp, tuple(event for _, event in group)


class Journal:
    def __init__(self, output: Path | None = None, *, retain=True):
        self.records = [] if output is None and retain else None
        self.counts = Counter()
        self.output = output
        self.stream = None
        self._compressed_context = None
        if output:
            output.mkdir(parents=True, exist_ok=False)
            self._compressed_context = deterministic_gzip(output / "ledger.jsonl.gz")
            self.stream = self._compressed_context.__enter__()

    def __call__(self, kind, now, **fields):
        row = {"kind": kind, "time_us": now, **fields}
        self.counts[kind] += 1
        if kind == "order":
            self.counts[f"order:{fields['action']}"] += 1
        if self.stream:
            self.stream.write(json.dumps(row, default=json_value, separators=(",", ":")) + "\n")
        elif self.records is not None:
            self.records.append(row)

    def close(self):
        if self.stream:
            self._compressed_context.__exit__(None, None, None)
            self.stream = None


class Simulator:
    def __init__(self, markets, strategy, config: Config, start_us, end_us, *, journal=None,
                 store_equity=True, access_policy=None, decision_start_us=None,
                 client_top_of_book_only=False, recovered_label_delay_us=None):
        policy = access_policy or DevelopmentPolicy(start_us, end_us)
        if (policy.start_us, policy.end_us) != (start_us, end_us):
            raise ValueError("Access policy must match the simulation interval")
        for market in markets:
            policy.market(market)
        if len({m.slug for m in markets}) != len(markets):
            raise ValueError("Duplicate market identity")
        self.markets = {m.slug: m for m in markets}
        self.strategy, self.config, self.start_us, self.end_us = strategy, config, start_us, end_us
        self.journal = journal if journal is not None else Journal()
        self.books = {m.slug: Book(m.tick) for m in markets}
        self.client_books = {m.slug: Book(m.tick) for m in markets}
        self.prices = PriceHistory(config.history_us)
        self.trades = deque()
        self.queue, self.counter = [], itertools.count()
        self.client_cash = config.initial_cash
        self.client_positions = defaultdict(lambda: ZERO)
        self.client_down_positions = defaultdict(lambda: ZERO)
        self.client_orders = {}
        self.client_notices = {}
        self.active_markets = {}
        self.broker = Broker(markets, self.books, config, self.journal, self._notify,
                             lambda timestamp, oid: self._schedule(timestamp, 20, "match", oid))
        self.hold_inputs = self.broker.hold_inputs = (
            HoldInputs() if config.hold_model in (REGRESSION_HOLD, MOVE_ACTIVITY_HOLD) else None)
        # Recovered labels settle at close plus this delay (None: the typical delay of the run's own labels).
        self.recovered_label_delay_us = recovered_label_delay_us
        self.coverage = Counter()
        self.equity = []
        self.store_equity = store_equity
        self.premarket_observer = None
        self.decisions = 0
        self.forecasts = []
        self.markouts = []
        self.last_decision_us = None
        self.last_quality = {}
        self.decision_start_us = decision_start_us or {}
        self.client_top_of_book_only = client_top_of_book_only
        # Strategies that declare the per-market contract (see baselines/baseline_rules.py) let the
        # simulator skip decisions that cannot change anything: outside the strategy's decision
        # window, after the strategy has finished a market, and when the market's visible top of
        # book and order states equal those of its last decision inside the window.
        self.skip_redundant = bool(getattr(strategy, "top_of_book_decisions", False)) and client_top_of_book_only
        self.decision_window = getattr(strategy, "decision_window", None)
        # Feed-driven strategies (strategies/staleask): observe_feed(event, now) gets every delivered reference
        # price and Binance update and returns the market slugs to decide on now.
        self.observe_feed = getattr(strategy, "observe_feed", None)
        # A strategy with decide_on_order_end (staleask with retry_at_fair) also decides on a market when the
        # answer of one of its orders there arrives (the order ends), on that market only.
        self.decide_on_order_end = bool(getattr(strategy, "decide_on_order_end", False))
        self.finished = getattr(strategy, "finished", None)
        self.last_signature, self.windows = {}, {}

    def _schedule(self, timestamp, priority, kind, payload):
        heapq.heappush(self.queue, (timestamp, priority, next(self.counter), kind, payload))

    def _notify(self, timestamp, *payload):
        self._schedule(timestamp + self.config.ack_us, 30, "ack", payload)
        if payload[0] == "fill":
            _, oid, quantity, _, price = payload
            order = self.broker.orders[oid]
            for horizon in (1, 5, 30):
                target = timestamp + horizon * 1_000_000
                if target < self.markets[order.intent.market].end_us:
                    self._schedule(target, 26, "markout", (oid, quantity, price, horizon))
        if payload[0] in {"fill", "cash", "settlement"}:
            self._mark(timestamp)

    def _ack(self, payload, now):
        kind, *rest = payload
        if kind == "order":
            oid, status, filled = rest
            old = self.client_orders[oid]
            # A failed cancellation leaves the previously known live order intact.
            if status == "cancel_rejected":
                status = "resting" if old.filled < old.intent.size else "filled"
            self.client_orders[oid] = OrderView(oid, old.intent, status, filled)
            if status not in {"pending", "accepted", "resting", "cancel_pending"}:
                self._schedule(now + self.config.history_us, 35, "forget_order", oid)
                if self.decide_on_order_end and self.start_us <= now < self.end_us:
                    self._schedule(now, 40, "order_decision", old.intent.market)
        elif kind == "fill":
            oid, quantity, cash_delta, _ = rest
            old = self.client_orders[oid]
            self.client_cash += cash_delta
            inventory = self.client_positions if old.intent.outcome == "Up" else self.client_down_positions
            inventory[old.intent.market] += quantity if old.intent.side == "BUY" else -quantity
            if inventory[old.intent.market] == 0:
                inventory.pop(old.intent.market)
            self.client_orders[oid] = OrderView(oid, old.intent, old.status, old.filled + quantity)
        elif kind == "cash":
            self.client_cash += rest[0]
        elif kind == "settlement":
            market, quantity, down_quantity = rest
            for inventory, amount in ((self.client_positions, quantity), (self.client_down_positions, down_quantity)):
                inventory[market] -= amount
                if inventory[market] == 0:
                    inventory.pop(market)
        if self.config.decision_on_ack and self.start_us <= now < self.end_us:
            self._schedule(now, 40, "event_decision", None)

    def _venue_batch(self, now, events):
        inputs = self.hold_inputs
        if len(events) == 1 and events[0].kind == "binance":
            # The receipt time of a Binance update already includes its measured feed age (infra/binance.py).
            if inputs is not None:
                inputs.price(events[0].asset, events[0].receipt_us, events[0].price)
            self._deliver(now, events)
            return
        if len(events) == 1 and events[0].kind in {"book", "delta", "tick"}:
            event = events[0]
            if inputs is not None:
                inputs.book(event.market, event.receipt_us)
            if event.market not in self.markets:
                raise ValueError("Event not in registered universe")
            book = self.books[event.market]
            self._apply_venue(book, event)
            book.validate()
            if not book.valid and self.broker.resting:
                self.broker.mark_uncertain(event.market, now, book.reason)
            self._schedule(now + self.config.inbound_us, 10, "delivery", events)
            return
        changed = set()
        public, received = [], []
        if self.config.queue_cancels and self.broker.resting:
            # Prints of the batch count before its level updates (same receipt time), so a level drop they explain
            # is not also read as cancels ahead.
            for event in events:
                if event.kind == "trade" and event.market in self.markets:
                    self.broker.note_print(event)
        for event in events:
            if event.kind == "binance":
                if inputs is not None:
                    inputs.price(event.asset, event.receipt_us, event.price)
                received.append(event)
                continue
            if event.market and event.market not in self.markets:
                raise ValueError("Event not in registered universe")
            if event.kind in {"book", "delta", "tick"}:
                self._apply_venue(self.books[event.market], event)
                changed.add(event.market)
                if inputs is not None:
                    inputs.book(event.market, event.receipt_us)
            elif event.kind == "venue":
                if event.mode not in {"normal", "halt", "cancel_only", "post_only"}:
                    raise ValueError("Unknown venue mode")
                self.broker.mode[event.market] = event.mode
                if event.notice_us is not None:
                    self._schedule(max(now, event.notice_us) + self.config.inbound_us, 10, "notice", event)
            if event.kind != "venue":
                public.append(event)
        for slug in changed:
            self.books[slug].validate()
            if not self.books[slug].valid:
                self.broker.mark_uncertain(slug, now, self.books[slug].reason)
        for event in events:
            if event.kind == "trade":
                self.broker.trade(event, now)
        if public:
            self._schedule(now + self.config.inbound_us, 10, "delivery", tuple(public))
        if received:
            self._deliver(now, tuple(received))

    def _apply_venue(self, book, event):
        """Apply one event to the venue book. With config.queue_cancels, tell the broker each change of a level our
        resting orders queue at."""
        watched = self.broker.watched(event.market) if self.config.queue_cancels and self.broker.resting else None
        if not watched:
            book.apply(event)
            if self.broker.run_orders:
                self.broker.record_book(event.market, event.receipt_us)
            return
        before = [(side, price, (book.bids if side == "BUY" else book.asks).get(price, ZERO)) for side, price in watched]
        book.apply(event)
        for side, price, size in before:
            after = (book.bids if side == "BUY" else book.asks).get(price, ZERO)
            # A snapshot or a delta at the level resets its print count even when the size is the same.
            if after != size or event.kind == "book" or (event.price == price and event.side == side):
                self.broker.level_changed(event.market, side, price, size, after)
        if self.broker.run_orders:
            self.broker.record_book(event.market, event.receipt_us)

    def _after_delivery(self, now, changed):
        if self.trades:
            while self.trades and self.trades[0].receipt_us < now - self.config.history_us:
                self.trades.popleft()
        if self.premarket_observer is not None and now < self.start_us:
            self.premarket_observer(now)
        if self.config.decision_on_delivery and self.start_us <= now < self.end_us:
            if self.config.buffer_us == 0:
                # Decide immediately after this observation is applied. Queueing
                # at the same clock would collapse same-time observations.
                if isinstance(changed, tuple) and len(changed) == 1:
                    slug = changed[0]
                    if now >= self.decision_start_us.get(slug, self.start_us) and (
                            not self.skip_redundant or self._needs_decision(slug, now)):
                        self._decision(now, repeat_at_same_time=True, market_slugs=changed)
                else:
                    decision_slugs = {slug for slug in changed
                                      if now >= self.decision_start_us.get(slug, self.start_us)
                                      and (not self.skip_redundant or self._needs_decision(slug, now))}
                    if decision_slugs:
                        self._decision(now, repeat_at_same_time=True, market_slugs=decision_slugs)
            else:
                self._schedule(now, 40, "event_decision", None)

    def _needs_decision(self, slug, now):
        window = self.windows.get(slug)
        if window is None:
            window = self.windows[slug] = self.decision_window(self.markets[slug])
        if not window[0] <= now < window[1]:
            if slug in self.last_signature:
                del self.last_signature[slug]
            return False
        if slug not in self.active_markets or self.finished(slug):
            return False
        book = self.client_books[slug]
        fresh = 0 <= now - book.receipt_us <= self.config.book_fresh_us
        bid, ask = book.best_bid, book.best_ask
        signature = (bid, book.bids.get(bid), ask, book.asks.get(ask), book.tick, fresh,
                     book.usable(now, self.config), book.reason,
                     tuple((o.order_id, o.status, o.filled) for o in self.client_orders.values()
                           if o.intent.market == slug) if self.client_orders else ())
        if self.last_signature.get(slug) == signature:
            return False
        self.last_signature[slug] = signature
        return True

    def _deliver(self, now, events):
        if len(events) == 1 and events[0].kind in {"book", "delta", "tick"}:
            event = events[0]
            book = self.client_books[event.market]
            book.apply(event, now)
            book.validate()
            self._after_delivery(now, (event.market,))
            return
        changed = set()
        wanted = set()
        observe = self.observe_feed
        for event in events:
            if event.kind in {"book", "delta", "tick"}:
                self.client_books[event.market].apply(event, now)
                changed.add(event.market)
            elif event.kind in {"spot", "twap60"}:
                self.prices.apply(event, now)
                if observe is not None:
                    wanted.update(observe(event, now))
            elif event.kind == "binance":
                if observe is not None:
                    wanted.update(observe(event, now))
            elif event.kind == "trade":
                self.trades.append(event)
        for slug in changed:
            self.client_books[slug].validate()
        self._after_delivery(now, changed)
        if wanted and self.start_us <= now < self.end_us:
            # A feed-driven strategy asked to decide on these markets at this receive time.
            self._decision(now, repeat_at_same_time=True, market_slugs=wanted)

    def _view(self, now, market_slugs=None):
        orders = self.client_orders
        if orders:
            known_reserved = ZERO
            for order in orders.values():
                if order.status in {"pending", "accepted", "resting", "cancel_pending"} and order.intent.side == "BUY":
                    known_reserved += self.config.reserve(max(ZERO, order.intent.size - order.filled), order.intent.limit)
            order_views = tuple(orders.values())
        else:
            known_reserved = ZERO
            order_views = ()
        if market_slugs is None:
            active = tuple(self.active_markets.values())
        elif len(self.active_markets) == 1:
            market = next(iter(self.active_markets.values()))
            active = (market,) if market.slug in market_slugs else ()
        else:
            active = tuple(market for market in self.active_markets.values() if market.slug in market_slugs)
        books = tuple((market.slug, self.client_books[market.slug].view(
            now, self.config, top_only=self.client_top_of_book_only)) for market in active)
        prices = self.prices.frozen(now) if self.prices.points else ()
        return View(now, active, books, prices,
                    tuple(self.trades) if self.trades else (), self.client_cash,
                    max(ZERO, self.client_cash - known_reserved),
                    tuple(sorted(self.client_positions.items())) if self.client_positions else (),
                    order_views,
                    tuple(sorted(self.client_notices.items())) if self.client_notices else (),
                    self.config.report_fresh_us,
                    tuple(sorted(self.client_down_positions.items())) if self.client_down_positions else ())

    def _decision(self, now, *, repeat_at_same_time=False, market_slugs=None):
        if not repeat_at_same_time and self.last_decision_us == now:
            return
        self.last_decision_us = now
        view = self._view(now, market_slugs)
        self.decisions += 1
        resting = self.broker.resting
        for slug, book in view.books:
            self.coverage["scheduled_market_ticks"] += 1
            self.coverage["eligible_book_ticks" if book.valid else f"excluded_{book.reason}"] += 1
            status = "eligible" if book.valid else book.reason
            if self.last_quality.get(slug) != status:
                self.journal("quality", now, market=slug, reason=status, book_receipt_us=book.receipt_us)
                self.last_quality[slug] = status
            if resting:
                venue_book = self.books[slug]
                if not venue_book.valid or now - venue_book.receipt_us > self.config.book_fresh_us:
                    self.broker.mark_uncertain(slug, now, "resting_order_during_gap")
        actions = self.strategy.on_decision(view)
        if not isinstance(actions, (list, tuple)):
            raise TypeError("Strategy must return OrderIntent/Cancel actions")
        for action in actions:
            self.journal("decision", now, action=action,
                         visible_book_receipts={slug: b.receipt_us for slug, b in view.books},
                         book_diagnostics={slug: {"mismatch": b.mismatch, "bid_error": b.bid_error, "ask_error": b.ask_error} for slug,b in view.books},
                         last_reference_receipts={f"{a}:{f}": points[-1].receipt_us for a, f, points in view.prices if points})
            arrival = now + self.config.compute_us + self.config.outbound_us
            if isinstance(action, Forecast):
                if (action.market not in {m.slug for m in view.markets}
                        or not action.probability_up.is_finite() or not 0 <= action.probability_up <= 1):
                    raise ValueError("Invalid probability forecast")
                book = view.book(action.market)
                midpoint = (book.bids[0][0] + book.asks[0][0]) / 2 if book.valid and book.bids and book.asks else None
                self.forecasts.append((now, action.market, action.tag, action.probability_up, midpoint))
            elif isinstance(action, OrderIntent):
                action = replace(action, size=action.size * self.config.size_fraction)
                oid = self.broker.submit(action, now)
                self.client_orders[oid] = OrderView(oid, action, "pending", ZERO)
                self._schedule(arrival, 20, "arrival", oid)
                if action.expires_us is not None:
                    self._schedule(max(now, action.expires_us), 15, "expiry", oid)
            elif isinstance(action, Cancel):
                if (action.order_id in self.client_orders
                        and self.client_orders[action.order_id].status in {"pending", "accepted", "resting"}):
                    old = self.client_orders[action.order_id]
                    self.client_orders[action.order_id] = OrderView(old.order_id, old.intent, "cancel_pending", old.filled)
                    self._schedule(now + self.config.compute_us + self.config.cancel_us, 20, "cancel", action.order_id)
            else:
                raise TypeError("Unsupported strategy action")
        # Event-driven signals need every delivery, but equity sampling stays at
        # the declared grid interval. Fill/settlement/cash events mark separately.
        if not self.equity or now - self.equity[-1][0] >= self.config.decision_interval_us:
            self._mark(now)

    def _mark(self, now):
        if not self.store_equity:
            return
        lower, upper, uncertain = self.broker.equity(now)
        self.equity.append((now, lower, upper))
        self.journal("equity", now, lower=lower, upper=upper, cash=self.broker.cash,
                     available_cash=self.broker.cash - self.broker.reserved,
                     committed=self.broker.committed, uncertain_markets=uncertain)

    def run(self, events, labels):
        try:
            return self._run(events, labels)
        finally:
            self.journal.close()

    def _before_scheduled(self, now, kind, payload):
        """Internal state-adapter hook; ordinary event replay needs no action."""
        pass

    def _run(self, events, labels):
        steps = self.iter_run(events, labels)
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def iter_run(self, events, labels):
        """Yield after each clock step so research can share read-only inputs."""
        labels = list(labels)
        if len({l.market for l in labels}) != len(labels):
            raise ValueError("Duplicate labels")
        for label in labels:
            if label.market not in self.markets or type(label.winner_up) is not bool:
                raise ValueError("Unverified label/universe")
            if label.published_us is not None and label.published_us < self.markets[label.market].end_us:
                raise ValueError("Label published before close")
        # Recovered labels have no recorded publication time. Settle them at close plus
        # the typical observed publication delay so their cash returns like any other
        # market's; the outcome is public by then, so this reveals nothing early.
        assumed_delay = (self.recovered_label_delay_us if self.recovered_label_delay_us is not None
                         else recovered_label_delay(labels, self.markets))
        for label in labels:
            published = (label.published_us if label.published_us is not None
                         else self.markets[label.market].end_us + assumed_delay)
            self._schedule(published, 5, "resolution", label)
        for market in self.markets.values():
            self._schedule(market.start_us, 15, "open", market.slug)
            self._schedule(market.end_us, 16, "close", market.slug)
        if self.config.decision_on_clock:
            self._schedule(self.start_us, 40, "decision", None)
        for midnight in range((self.start_us // DAY + 1) * DAY, self.end_us + 2 * DAY, DAY):
            self._schedule(midnight, 25, "rebates", None)
        stream = iter(batches(events, self.config))
        following = next(stream, None)
        try:
            while following is not None or self.queue:
                if following is not None and (not self.queue or following[0] <= self.queue[0][0]):
                    now, batch = following
                    self._venue_batch(now, batch)
                    following = next(stream, None)
                    yield now
                    continue
                now, _, _, kind, payload = heapq.heappop(self.queue)
                self._before_scheduled(now, kind, payload)
                if kind == "delivery":
                    self._deliver(now, payload)
                elif kind == "ack":
                    self._ack(payload, now)
                elif kind == "forget_order":
                    self.client_orders.pop(payload, None)
                elif kind == "notice":
                    self.client_notices[payload.market] = payload.mode
                elif kind == "decision":
                    if now < self.end_us:
                        self._decision(now)
                        if self.config.decision_on_clock:
                            self._schedule(now + self.config.decision_interval_us, 40, "decision", None)
                elif kind == "event_decision":
                    self._decision(now)
                elif kind == "order_decision":
                    if payload in self.active_markets:
                        # One market only: a clock or event decision at this same time still runs.
                        last = self.last_decision_us
                        self._decision(now, repeat_at_same_time=True, market_slugs={payload})
                        self.last_decision_us = last
                elif kind == "markout":
                    oid, quantity, price, horizon = payload
                    order = self.broker.orders[oid]
                    book = self.books[order.intent.market]
                    valid = book.valid and 0 <= now - book.receipt_us <= self.config.book_fresh_us
                    mid = (max(book.bids) + min(book.asks)) / 2 if valid else None
                    if mid is not None and order.intent.outcome == "Down":
                        mid = 1 - mid
                    value = (mid - price) * (1 if order.intent.side == "BUY" else -1) if mid is not None else None
                    row = {"order_id": oid, "market": order.intent.market, "time_us": now, "horizon_s": horizon,
                           "size": quantity, "signed_midpoint_markout": value}
                    self.markouts.append(row)
                    self.journal("markout", now, **{k: v for k, v in row.items() if k != "time_us"})
                elif kind == "arrival":
                    self.broker.arrive(payload, now)
                elif kind == "match":
                    self.broker.match(payload, now)
                elif kind == "cancel":
                    self.broker.cancel(payload, now)
                elif kind == "expiry":
                    self.broker.expire(payload, now)
                elif kind == "close":
                    self.active_markets.pop(payload, None)
                    # Request cancellation; a halt can still reject it. Window close
                    # prohibits fills but does not fabricate a successful cancellation.
                    for order in self.broker.orders.values():
                        if order.intent.market == payload and order.status in {"pending", "resting", "accepted"}:
                            self._schedule(now + self.config.compute_us + self.config.cancel_us, 20, "cancel", order.id)
                elif kind == "open":
                    self.active_markets[payload] = self.markets[payload]
                elif kind == "resolution":
                    self.broker.resolution(payload, now)
                    self._schedule(now + self.config.redemption_delay_us, 25, "release", payload.market)
                elif kind == "release":
                    self.broker.release(payload, now)
                elif kind == "rebates":
                    self.broker.pay_rebates(now)
                yield now
            return self.result(labels)
        finally:
            self.journal.close()

    def result(self, labels):
        rows = []
        known = {l.market for l in labels}
        for slug, market in self.markets.items():
            pre = self.broker.market_cashflow[slug]
            rebate = self.broker.rebates[slug]
            # At most one outcome pays out, so the best case is the larger holding.
            unresolved = max(self.broker.positions.get(slug, ZERO), self.broker.down_positions.get(slug, ZERO)) if slug not in known else ZERO
            rows.append({"market": slug, "asset": market.asset, "start_us": market.start_us,
                         "pnl_before_rebates": pre, "rebates": rebate, "pnl_lower": pre + rebate,
                         "pnl_upper": pre + rebate + unresolved, "unresolved_shares": unresolved,
                         "fees": self.broker.fees[slug]})
        return {"markets": rows, "coverage": dict(self.coverage), "decisions": self.decisions,
                "ledger_counts": dict(self.journal.counts), "cash": self.broker.cash,
                "reserved_cash": self.broker.reserved, "receivables": dict(self.broker.receivables),
                "unpaid_rebates": self.broker.rebate_pending, "peak_committed": self.broker.peak_committed,
                "rebates_by_role": self.broker.rebates_by_role, "unpaid_rebates_by_role": self.broker.rebate_pending_by_role,
                "uncertain_fill_orders": self.broker.uncertain, "equity": self.equity, "forecasts": self.forecasts,
                "markouts": self.markouts, "traded_notional": self.broker.traded_notional,
                "orders_requested_shares": sum((o.intent.size for o in self.broker.orders.values() if o.intent.size.is_finite() and o.intent.size > 0), ZERO),
                "orders_filled_shares": sum((o.filled for o in self.broker.orders.values()), ZERO),
                "partial_fill_orders": sum(0 < o.filled < o.intent.size for o in self.broker.orders.values()),
                "assumptions": asdict(self.config),
                "execution_model": "receipt_clock_aggregate_depth; approximate passive fills",
                "verdict": "infrastructure output; no automatic profitability certification"}


class LazyBookSimulator(Simulator):
    """Sparse book observations for feed-driven FAK replay.

    ``book_rows`` takes a Market and returns a LazyBook or quote_arrays rows.
    The event iterator passed to run contains non-book public events only.
    """

    def __init__(self, *args, book_rows, binance_arrays=None, reference_events=None,
                 python_book_tails=False, **kwargs):
        super().__init__(*args, **kwargs)
        if (self.config.buffer_us != 0 or self.config.decision_on_clock
                or self.config.decision_on_delivery or self.config.decision_on_ack
                or self.observe_feed is None or self.premarket_observer is not None):
            raise ValueError("Lazy books require an unbuffered feed-driven strategy")
        self._book_rows = book_rows
        self._python_book_tails = python_book_tails
        self._binance_arrays = binance_arrays
        if reference_events is not None:
            self.prices = ReferenceTimeline(reference_events, self.config.history_us,
                                            self.config.underlying_offset_us + self.config.inbound_us)
        self._lazy_books = {}
        self.book_event_count = 0

    def _lazy(self, slug):
        if slug not in self._lazy_books:
            from .lazy_books import LazyBook
            rows = self._book_rows(self.markets[slug])
            if isinstance(rows, LazyBook):
                self.book_event_count += len(rows.receipts)
                self._lazy_books[slug] = rows
            elif rows is not None:
                self.book_event_count += len(rows["receipt_us"])
                self._lazy_books[slug] = LazyBook(rows, self.markets[slug].tick,
                                                python_tails=self._python_book_tails)
            else:
                self._lazy_books[slug] = None
        return self._lazy_books[slug]

    def _venue_batch(self, now, events):
        if any(event.kind in {"book", "delta", "tick"} for event in events):
            raise ValueError("Lazy book replay expects a non-book event stream")
        super()._venue_batch(now, events)

    def _venue_book_at(self, slug, now):
        lazy = self._lazy(slug)
        if lazy is not None:
            lazy.advance("venue", now, self.books[slug])

    def _client_book_at(self, slug, now):
        lazy = self._lazy(slug)
        if lazy is not None:
            # Feed events are delivered within their venue batch. Scheduled
            # book deliveries at the same timestamp follow that batch.
            lazy.advance("client", now - self.config.inbound_us - 1,
                         self.client_books[slug], stamp_offset=self.config.inbound_us,
                         top_only=self.client_top_of_book_only)

    def _view(self, now, market_slugs=None):
        slugs = self.active_markets if market_slugs is None else market_slugs
        for slug in slugs:
            if slug in self.active_markets:
                self._client_book_at(slug, now)
        return super()._view(now, market_slugs)

    def _before_scheduled(self, now, kind, payload):
        if self.broker.resting:
            raise ValueError("Lazy book replay supports taker orders only")
        if kind == "open":
            # Open every source, including markets without a feed signal, so
            # malformed rows remain observable and source checks stay complete.
            self._lazy(payload)
        elif kind == "close":
            self._venue_book_at(payload, now)
            lazy = self._lazy_books[payload]
            if lazy is not None:
                lazy.save_observations()
            # The final Decimal state remains available for late broker work.
            # Release the much larger row arrays as the market ends.
            self._lazy_books[payload] = None
            self.books[payload].changes = []
            self.client_books[payload].changes = []
        if kind in {"arrival", "match"}:
            slug = self.broker.orders[payload].intent.market
            if slug in self.markets:
                self._venue_book_at(slug, now)
                if kind == "arrival" and self.hold_inputs is not None:
                    lazy = self._lazy(slug)
                    if lazy is not None:
                        self.hold_inputs.books[slug] = deque(
                            int(t) for t in lazy.recent_receipts(now, 3 * SECOND))
                    if self._binance_arrays is not None:
                        import numpy as np
                        asset = self.markets[slug].asset
                        times, prices = self._binance_arrays[asset]
                        end = int(np.searchsorted(times, now, side="right"))
                        if end:
                            # Match HoldInputs.price's retained history, including
                            # the last older tick across a quiet feed interval.
                            lower = max(0, int(np.searchsorted(
                                times[:end], times[end - 1] - 3 * SECOND // 2, side="right")) - 1)
                            self.hold_inputs.binance[asset] = deque(
                                (int(t), float(p)) for t, p in zip(times[lower:end], prices[lower:end]))
        elif kind == "markout":
            slug = self.broker.orders[payload[0]].intent.market
            self._venue_book_at(slug, now)

    def _mark(self, now):
        if self.store_equity:
            for slug in set(self.broker.positions) | set(self.broker.down_positions):
                self._venue_book_at(slug, now)
        super()._mark(now)
