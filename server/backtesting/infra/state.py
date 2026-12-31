from __future__ import annotations

from collections import defaultdict, deque
from bisect import bisect_left, bisect_right
from decimal import Decimal

from .config import Config, HOLD_ACTIVITY_WINDOW_US
from .types import BookView, Event, ONE, PricePoint, SECOND, ZERO

# Level changes are kept this long for `changes_in` (the hold by book activity, config.HOLD_ACTIVITY_WINDOW_US).
CHANGES_KEPT_US = 2 * SECOND


class Book:
    def __init__(self, tick: Decimal):
        self.bids, self.asks = {}, {}
        # Per price, the receipt time the level was last empty: its age starts there and a size change keeps it.
        self.bid_since, self.ask_since = {}, {}
        self.changes = []           # receipt times of the level deltas applied, the last CHANGES_KEPT_US, sorted
        self.tick = tick
        self.receipt_us = -1
        self.valid = False
        self.reason = "no_snapshot"
        self.anchored = False
        self.expected_bid = self.expected_ask = None
        self.best_bid = self.best_ask = None
        self.invalid_levels = 0

    def apply(self, event: Event, now_us: int | None = None):
        """Apply one book event. Level ages and the change history are stamped at `now_us` when given (a client
        copy: the time the strategy receives the event, as the live bot's own clock), else at the event's receipt
        (the venue book)."""
        kind = event.kind
        stamp = event.receipt_us if now_us is None else now_us
        if kind == "delta":
            # Hot path: one level update. Same checks and order as the general case below.
            self.receipt_us = receipt_us = event.receipt_us
            changes = self.changes
            changes.append(stamp)
            if changes[0] < stamp - 2 * CHANGES_KEPT_US:        # trim now and then, not on every delta
                del changes[:bisect_left(changes, stamp - CHANGES_KEPT_US)]
            if not self.anchored:
                return
            side, price, size = event.side, event.price, event.size
            if side == "BUY":
                levels, since = self.bids, self.bid_since
            elif side == "SELL":
                levels, since = self.asks, self.ask_since
            else:
                raise ValueError("Malformed level delta")
            if price is None or size is None:
                raise ValueError("Malformed level delta")
            inside = ZERO < price < ONE
            previous = levels.get(price)
            if previous is not None and (not inside or previous <= ZERO):
                self.invalid_levels -= 1
            if size == ZERO:
                levels.pop(price, None)
                since.pop(price, None)
                if side == "BUY":
                    if price == self.best_bid:
                        self.best_bid = max(levels, default=None)
                elif price == self.best_ask:
                    self.best_ask = min(levels, default=None)
            else:
                if previous is None or previous <= ZERO:    # empty before (absent, or a 0-size snapshot level)
                    since[price] = stamp
                levels[price] = size
                if not inside or size < ZERO:
                    self.invalid_levels += 1
                if side == "BUY":
                    if self.best_bid is None or price > self.best_bid:
                        self.best_bid = price
                elif self.best_ask is None or price < self.best_ask:
                    self.best_ask = price
            self.expected_bid, self.expected_ask = event.best_bid, event.best_ask
            return
        if kind == "tick":
            if event.price is None or not 0 < event.price < 1:
                raise ValueError("Invalid tick change")
            self.tick = event.price
            return
        if kind != "book":
            return
        self.receipt_us = receipt_us = event.receipt_us
        self.bids, self.asks = dict(event.bids), dict(event.asks)
        # A snapshot (the venue sends one after every trade) keeps the age of each level it shows again.
        self.bid_since = {price: self.bid_since.get(price, stamp) for price, size in self.bids.items() if size > ZERO}
        self.ask_since = {price: self.ask_since.get(price, stamp) for price, size in self.asks.items() if size > ZERO}
        self.anchored = True
        self.expected_bid = self.expected_ask = None
        self.best_bid = max(self.bids, default=None)
        self.best_ask = min(self.asks, default=None)
        bids, asks = self.bids, self.asks
        if ((not bids or (min(bids) > ZERO and self.best_bid < ONE and min(bids.values()) > ZERO))
                and (not asks or (self.best_ask > ZERO and max(asks) < ONE and min(asks.values()) > ZERO))):
            self.invalid_levels = 0
        else:
            self.invalid_levels = sum(
                not 0 < price < 1 or size <= 0
                for levels in (bids, asks) for price, size in levels.items())

    def validate(self):
        # Validate only at the fixed causal buffer boundary, after all eligible rows.
        if not self.anchored:
            self.valid, self.reason = False, self.reason or "no_snapshot"
            return
        if self.invalid_levels:
            reason = "invalid_level"
        elif not self.bids or not self.asks:
            reason = "one_sided"
        elif self.best_bid >= self.best_ask:
            reason = "crossed"
        elif ((self.expected_bid is not None and self.best_bid != self.expected_bid)
              or (self.expected_ask is not None and self.best_ask != self.expected_ask)):
            reason = "bbo_mismatch"
        else:
            self.valid, self.reason = True, ""
            return
        self.valid, self.reason = False, reason
        # A price disagreement/cross can be a transient flattened-message state.
        # Keep applying subsequent received updates so consistency can recover.
        # Invalid levels are structural corruption and still require a snapshot.
        if reason == "invalid_level":
            self.anchored = False

    def changes_in(self, now_us: int, window_us: int = HOLD_ACTIVITY_WINDOW_US) -> int:
        """Level deltas received in the window_us (at most CHANGES_KEPT_US) up to now_us, counted whether or not
        the book had its snapshot yet (the recorder count the hold tables were made from counts every frame)."""
        changes = self.changes
        return bisect_right(changes, now_us) - bisect_left(changes, now_us - window_us)

    def best_ages_us(self, now_us: int):
        """(age of the best bid level, age of the best ask level) at now_us; None where the side is empty."""
        bid = None if self.best_bid is None else max(0, now_us - self.bid_since.get(self.best_bid, now_us))
        ask = None if self.best_ask is None else max(0, now_us - self.ask_since.get(self.best_ask, now_us))
        return bid, ask

    def diagnostics(self):
        bid_error = self.best_bid-self.expected_bid if self.best_bid is not None and self.expected_bid is not None else ZERO
        ask_error = self.best_ask-self.expected_ask if self.best_ask is not None and self.expected_ask is not None else ZERO
        return {"mismatch": bool(bid_error or ask_error), "bid_error": bid_error, "ask_error": ask_error}

    def usable(self, now_us, config, side=None, passive=False):
        if not self.anchored or not 0 <= now_us-self.receipt_us <= config.book_fresh_us:
            return False
        # A reported-quote mismatch is the depth update and the BBO arriving apart.
        # That delay is not a reason to skip the book.
        accepted = True if self.reason == "bbo_mismatch" else (
            self.valid if config.book_policy == "strict" or passive else True)
        return accepted and (bool(self.asks if side == "BUY" else self.bids) if side else bool(self.asks or self.bids))

    def view(self, now_us: int, config: Config, *, top_only=False):
        fresh = 0 <= now_us - self.receipt_us <= config.book_fresh_us
        if top_only:
            bids = ((self.best_bid, self.bids[self.best_bid]),) if self.best_bid is not None else ()
            asks = ((self.best_ask, self.asks[self.best_ask]),) if self.best_ask is not None else ()
        else:
            bids = tuple(sorted(self.bids.items(), reverse=True))
            asks = tuple(sorted(self.asks.items()))
        bid_error = self.best_bid-self.expected_bid if self.best_bid is not None and self.expected_bid is not None else ZERO
        ask_error = self.best_ask-self.expected_ask if self.best_ask is not None and self.expected_ask is not None else ZERO
        bid_age, ask_age = self.best_ages_us(now_us)
        return BookView(bids, asks, self.receipt_us, self.usable(now_us, config),
                        "stale" if self.anchored and not fresh else self.reason, self.tick,
                        bool(bid_error or ask_error), bid_error, ask_error,
                        self.expected_bid if fresh else None, self.expected_ask if fresh else None,
                        bid_age, ask_age, self.changes_in(now_us))


class ReferenceTimeline:
    """Validated reference history indexed by the time it reaches the strategy."""

    def __init__(self, events, history_us, delay_us):
        history = PriceHistory(history_us)
        points, times = defaultdict(list), defaultdict(list)
        previous = None
        for event in events:
            if previous is not None and event.key <= previous:
                raise ValueError("Input order or source-row identity is not stable")
            previous = event.key
            now = event.receipt_us + delay_us
            duplicates = history.duplicates
            history.apply(event, now)
            if history.duplicates != duplicates:
                continue
            key = event.asset, event.kind
            points[key].append(history.points[key][-1])
            times[key].append(now)
        self.history_us = history_us
        self.points = {key: tuple(rows) for key, rows in points.items()}
        self._times = {key: tuple(rows) for key, rows in times.items()}

    def frozen(self, now_us):
        result = []
        for (asset, feed), points in sorted(self.points.items()):
            times = self._times[asset, feed]
            # Feed decisions precede scheduled reference deliveries at the
            # same clock time, just as in Simulator.iter_run.
            if times[0] < now_us:
                result.append((asset, feed, points[bisect_left(times, now_us-self.history_us):
                                                   bisect_left(times, now_us)]))
        return tuple(result)


class PriceHistory:
    def __init__(self, history_us: int):
        self.history_us = history_us
        self.points = defaultdict(deque)
        self.identities = {}
        self.conflicts = set()
        self.duplicates = 0
        self._frozen_cache = {}
        self._available = defaultdict(deque)
        self._unordered = defaultdict(int)

    def apply(self, event: Event, available_us: int):
        key = (event.asset, event.kind, event.exchange_us, event.version)
        if event.price is None or event.price <= 0:
            raise ValueError("Invalid reference price")
        if key in self.identities:
            if self.identities[key] != event.price:
                self.conflicts.add((event.asset, event.kind))
                raise ValueError("Conflicting repeated Chainlink report")
            self.duplicates += 1
            return
        self.identities[key] = event.price
        history_key = (event.asset, event.kind)
        self._frozen_cache.pop(history_key, None)
        q = self.points[history_key]
        times = self._available[history_key]
        if times and available_us < times[-1]:
            self._unordered[history_key] += 1
        times.append(available_us)
        q.append(PricePoint(event.exchange_us, event.receipt_us, available_us, event.price, event.source,
                            expires_us=event.expires_us))
        while q and q[0].available_us < available_us - self.history_us:
            q.popleft()
            removed = times.popleft()
            if times and removed > times[0]:
                self._unordered[history_key] -= 1
        # Keep dedup memory bounded while retaining the entire configured lookback.
        if len(self.identities) > 100_000:
            cutoff = available_us - self.history_us - 60 * SECOND
            self.identities = {k: v for k, v in self.identities.items() if k[2] >= cutoff}

    def frozen(self, now_us: int):
        result = []
        for (a, f), q in sorted(self.points.items()):
            key = (a, f)
            if key not in self._frozen_cache:
                points = tuple(q)
                times = tuple(self._available[key])
                self._frozen_cache[key] = (points, times, self._unordered[key] == 0)
            points, times, ordered = self._frozen_cache[key]
            if ordered:
                visible = points[bisect_left(times, now_us-self.history_us):bisect_right(times, now_us)]
            else:
                visible = tuple(p for p in points if now_us-self.history_us <= p.available_us <= now_us)
            result.append((a, f, visible))
        return tuple(result)

    def trailing_spot_proxy(self, asset: str, boundary_us: int, now_us: int, *, error_bound: Decimal,
                            calibration_cutoff_us: int, max_gap_us: int = 5 * SECOND):
        """Causal piecewise-constant 60s estimate, never an official reference/label.

        Error bounds must come from an earlier training prefix. No extrapolation
        beyond the last observation, interpolation through later reports, or long gaps.
        """
        if calibration_cutoff_us >= now_us or error_bound < 0:
            raise ValueError("Proxy error calibration must predate the decision")
        points = [p for p in self.points[asset, "spot"] if p.available_us <= now_us]
        by_observation = {p.observation_us: p for p in points}
        points = sorted(by_observation.values(), key=lambda p: p.observation_us)
        start = boundary_us - 60 * SECOND
        before = [p for p in points if p.observation_us <= start]
        after = [p for p in points if p.observation_us >= boundary_us]
        if not before or not after or start - before[-1].observation_us > max_gap_us:
            return None
        selected = [before[-1]] + [p for p in points if start < p.observation_us <= after[0].observation_us]
        if any(b.observation_us - a.observation_us > max_gap_us for a, b in zip(selected, selected[1:])):
            return None
        area = ZERO
        for a, b in zip(selected, selected[1:]):
            width = max(0, min(boundary_us, b.observation_us) - max(start, a.observation_us))
            area += a.price * width
        return PricePoint(boundary_us, max(p.receipt_us for p in selected), now_us,
                          area / (60 * SECOND), "causal_spot_proxy", True, error_bound)
