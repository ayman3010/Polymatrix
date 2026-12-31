"""Locked favourite taker in the last minute (lockfav), replayed by the backtest engine.

Research rule (research/nested-window/lockfav.py, strategy-lab/mechanism_lockfav_15m.md), frozen on Oct 27:
in the last `from_s` seconds of a window the end TWAP60 is mostly known. After every Chainlink spot report
received in [end - from_s, end - to_s), the bot fair value of the window (`Signals.fair_up`, Chainlink reports
only, no Binance move, realised volatility times `vol_scale`) gives P(Up). When P(side) >= theta and the best ask
of that side is at or under the cap, send one FAK BUY of `shares` at that ask. One attempt per window (the first
signal, filled or killed). Hold to settlement; taker fee 0.07 p (1 - p).

The engine adds the compute and order delays and one measured exchange hold, then walks the book of that moment
up to the decision ask. Chainlink reports reach the strategy at their PMData receive time plus the relay offset.

Replay: the signals do not depend on order state, so `prepare_lockfav_feed` compiles them over the Chainlink
reports before the run (as the stale-ask compiled feed does over Binance updates); the engine then delivers one
sparse event per signal and the strategy checks the book at that moment.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys

from ...infra.types import SECOND, OrderIntent
from ..staleask.staleask_rules import ReplaySignals

_SERVER = str(Path(__file__).resolve().parents[3])
if _SERVER not in sys.path:
    sys.path.append(_SERVER)

STRATEGY_ID = "lockfav"
TERMINAL = {"filled", "unfilled_remainder", "rejected", "expired", "fok_unfilled", "cancelled"}


class _Window:
    __slots__ = ("market", "begin_us", "stop_us", "candidates", "done", "orders")

    def __init__(self, market, from_s, to_s):
        self.market = market
        self.begin_us = market.end_us - int(from_s * SECOND)
        self.stop_us = market.end_us - int(to_s * SECOND)
        self.candidates = []            # (side, fair, event) waiting for the decision
        self.done = False               # one attempt per window
        self.orders = {}                # tag -> record


class LockFav:
    """Engine strategy. `params` are the normalized PARAMETERS['lockfav'] values."""

    uses_prices = True
    uses_trades = False
    independent_markets = False
    feed = "chainlink"                  # batch.run compiles the signals over the Chainlink reports

    def __init__(self, markets, **params):
        self.params = dict(params)
        self.theta = float(self.params.get("theta", 0.999))
        self.cap = float(self.params.get("cap_cents", 98)) / 100.0
        self.from_s = float(self.params.get("from_s", 60))
        self.to_s = float(self.params.get("to_s", 1))
        self.vol_scale = float(self.params.get("vol_scale", 1.4))
        self.shares = Decimal(str(self.params.get("shares", 5)))
        self.prices = ReplaySignals()
        self.windows = {m.slug: _Window(m, self.from_s, self.to_s) for m in markets}
        self.by_asset = {}
        for window in sorted(self.windows.values(), key=lambda w: w.market.end_us):
            self.by_asset.setdefault(window.market.asset, []).append(window)
        self._next = {asset: 0 for asset in self.by_asset}
        self.records = []
        self.signals = {}
        self.events = 0

    # --- feed ----------------------------------------------------------------

    def observe_feed(self, event, now):
        compiled = getattr(event, "compiled_candidates", None)
        if compiled is not None:
            for slug, side, fair in compiled:
                self.windows[slug].candidates.append((side, fair, event))
            return [slug for slug, _, _ in compiled]
        kind = event.kind
        if kind in ("spot", "twap60"):
            update = {"stream": "chainlink_spot" if kind == "spot" else "chainlink_twap",
                      "value": float(event.price), "received_timestamp": now / 1000.0,
                      "timestamp": event.exchange_us // 1000, "window_seconds": 60}
            self.prices.record(event.asset, update)
            if kind == "spot":
                return self._detect(event, now)
        return ()

    def _open_windows(self, asset, now):
        windows = self.by_asset.get(asset)
        if not windows:
            return ()
        index = self._next[asset]
        while index < len(windows) and windows[index].stop_us <= now:
            index += 1
        self._next[asset] = index
        found = []
        for window in windows[index:]:
            if window.begin_us > now:
                break
            found.append(window)
        return found

    def _detect(self, event, now):
        wanted = []
        t = now / SECOND
        for window in self._open_windows(event.asset, now):
            if window.done:
                continue
            m = window.market
            fair_up = self.prices.fair_up(m.asset, m.start_us // SECOND, m.end_us // SECOND, t, binance=False,
                                          vol_scale=self.vol_scale)
            if fair_up is None:
                continue
            if fair_up >= self.theta:
                window.candidates.append(("U", fair_up, event))
            elif 1.0 - fair_up >= self.theta:
                window.candidates.append(("D", 1.0 - fair_up, event))
            else:
                continue
            wanted.append(m.slug)
        return wanted

    # --- decisions -----------------------------------------------------------

    def _reconcile(self, window, view):
        if not window.orders:
            return
        known = {o.intent.tag: o for o in view.orders if o.intent.tag in window.orders}
        for tag, order in known.items():
            if order.status not in TERMINAL:
                continue
            record = window.orders.pop(tag)
            record["outcome"] = "filled" if order.filled > 0 else "no_match"
            record["fill_shares"] = float(order.filled)

    def on_decision(self, view):
        actions = []
        for market in view.markets:
            window = self.windows.get(market.slug)
            if window is None:
                continue
            self._reconcile(window, view)
            candidates, window.candidates = window.candidates, []
            for side, fair, event in candidates:
                intent = self._decide(window, view, side, fair, event)
                if intent is not None:
                    actions.append(intent)
        return actions

    def _decide(self, window, view, tok, fair, event):
        now = view.now_us
        if window.done or not window.begin_us <= now < window.stop_us:
            return None
        market = window.market
        outcome = "Up" if tok == "U" else "Down"
        book = view.book(market.slug, outcome)
        ask = float(book.asks[0][0]) if book is not None and book.asks else None
        size = float(book.asks[0][1]) if ask is not None else None
        record = {"market_slug": market.slug, "side": tok, "report_us": event.exchange_us,
                  "receive_us": event.receipt_us, "decision_us": now, "fair": round(fair, 5),
                  "ask_at_decision": ask, "ask_size": size, "seconds_left": round((market.end_us - now) / SECOND, 3),
                  "theta": self.theta, "cap": self.cap, "vol_scale": self.vol_scale,
                  "status": "decided", "outcome": None, "tag": None}
        self.records.append(record)
        self.signals[market.slug] = self.signals.get(market.slug, 0) + 1
        if ask is None or ask > self.cap + 1e-9:
            record["status"] = "ask_over_cap"
            return None
        limit = Decimal(str(round(ask, 4)))
        tag = f"{STRATEGY_ID}:{market.slug}:{tok}:{len(self.records)}"
        record.update(status="sent", tag=tag, shares=float(self.shares), limit=float(limit))
        window.done = True
        window.orders[tag] = record
        return OrderIntent(market.slug, "BUY", self.shares, limit, tif="FAK", tag=tag, outcome=outcome)


def constructor(markets, parameters):
    return LockFav(markets, **parameters)


def compile_lockfav_feed(markets, reference_events, *, inbound_us, underlying_offset_us=0, parameters=None):
    """One sparse 'binance'-kind event per signal, at the receive time of the Chainlink report that made it,
    carrying `compiled_candidates` = ((slug, side, fair), ...). Order state does not affect the signals."""
    from ...infra.binance import _event
    strategy = LockFav(markets, **(parameters or {}))
    signals = []
    for event in reference_events:
        now = event.receipt_us + underlying_offset_us + inbound_us
        wanted = strategy.observe_feed(event, now)
        if not wanted:
            continue
        candidates = []
        for slug in wanted:
            side, fair, _ = strategy.windows[slug].candidates.pop()
            candidates.append((slug, side, fair))
        signal = _event(now, event.exchange_us, event.source, event.row, event.asset, float(event.price))
        object.__setattr__(signal, "compiled_candidates", tuple(candidates))
        signals.append(signal)
    return tuple(signals)


def prepare_lockfav_feed(reader, markets, policy, config, feed, parameters=None):
    """The batch feed for lockfav: the compiled signals as events, the Chainlink references for the engine's
    price timeline, and the full Binance arrays for the hold model (no Binance update asks for a decision)."""
    from ...infra.compiled_feed import CompiledSignalFeed
    if config.buffer_us:
        raise ValueError("Compiled feed requires unbuffered replay")
    reader.record_reference_prices()
    feed.record_files()
    references = tuple(reader.reference_events())
    raw_arrays = {asset: feed.load(asset) for asset in sorted({m.asset for m in markets})}
    updates = sum(len(times) for times, _ in raw_arrays.values())
    events = compile_lockfav_feed(markets, references, inbound_us=config.inbound_us,
                                  underlying_offset_us=config.underlying_offset_us, parameters=parameters)
    arrays = {asset: (times + feed.feed_age_us, prices) for asset, (times, prices) in raw_arrays.items()}
    return CompiledSignalFeed(events, updates, references, arrays)
