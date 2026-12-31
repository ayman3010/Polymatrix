"""Lab stale ask after a Binance move: the live bot's rule, replayed by the backtest engine.

The rule is the bot's own code, imported read-only from `server/_workers/services/strategies/lab`:
  * `Signals.fair_up(binance=True)`: the TWAP fair value of the window from the Chainlink reports received so far,
    with the latest report moved by the Binance return since it was observed;
  * `stale_ask.FairMoveDetector`: a 5c fair-value move within 1 s, 2 s dead time per side; with setting
    `event_move_bp`, `stale_ask.PriceMoveDetector`: a feed move of that many bp within EVENT_LOOKBACK_S;
  * feed 0 (Binance spot) or 2 (Binance perp, the engine's BinanceFeed with market "perp"); feed 1 (Coinbase)
    has no replay data;
  * `stale_ask.limit_price`, `margin_for`, `stake_for`, `buys_for`, `buy_gap_for`, `alternates`, `min_gap_for`, `min_gap_pct_for`, `gap_too_small`,
    `min_ask_age_for`, `min_book_events_for`, `retries_at_fair`.
The gates follow `LabStrategy._stale_decide` and `_stale_next_row`: one order in flight per side, after a fill the
side waits `buy_gap_s` (or, with `alternate`, the other side buys next), and `buys` fills per side and window. The
ask-age and quiet-book filters read the strategy's book view: the rest of the best ask level and the level changes
of the book in the last 500 ms (`BookView.best_ask_age_us`, `changes_500ms`). With `retry_at_fair`, a first order
that buys nothing gets one retry capped at the decision's fair value, sent at the decision the engine runs when
the bot gets the answer (`decide_on_order_end`), as `LabStrategy._stale_retry` does live.

Timing: the engine gives every Chainlink report and every Binance update to `observe_feed` at its receive time.
Each Binance update runs the detector of the open windows of that coin (window start + 2 s to end - 1 s, the
bot's TakerRule). A move asks the engine for a decision at that receive time; the decision reads the book the bot
would hold then (`View`), and sends a FAK BUY capped at the limit. The engine adds the compute and order delays
and, on held markets, one measured exchange hold, then walks the book of that moment up to the limit.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from pathlib import Path
import sys

from ...infra.types import SECOND, OrderIntent

_SERVER = str(Path(__file__).resolve().parents[3])
if _SERVER not in sys.path:      # the bot code imports `_workers...` from server/
    sys.path.append(_SERVER)

from _workers.services.strategies.lab import stale_ask  # noqa: E402
from _workers.services.strategies.lab.signals import Signals, feed_key  # noqa: E402

STRATEGY_ID = "staleask"
WINDOW_BEGIN_S = 2.0     # rules.TAKER_RULES["staleask"]: begin = start + 2 s, stop = end - 1 s
WINDOW_STOP_S = 1.0
CENT = Decimal("0.01")
TERMINAL = {"filled", "unfilled_remainder", "rejected", "expired", "fok_unfilled", "cancelled"}


class ReplaySignals(Signals):
    """The bot's Signals on the replay clock: the Chainlink snapshot is rebuilt when a report was added, not
    every 0.2 s of wall time (the bot's cache would hold one snapshot for many replayed seconds)."""

    def chain(self, coin):
        buffer = self._chains.get(coin)
        return buffer.snapshot() if buffer else None


class _Window:
    __slots__ = ("market", "begin_us", "stop_us", "detector", "candidates", "pending", "inflight", "bought",
                 "last_buy", "last_side", "orders", "retries")

    def __init__(self, market, move_bp=0.0):
        self.market = market
        self.begin_us = market.start_us + int(WINDOW_BEGIN_S * SECOND)
        self.stop_us = market.end_us - int(WINDOW_STOP_S * SECOND)
        self.detector = stale_ask.PriceMoveDetector(move_bp) if move_bp > 0 else stale_ask.FairMoveDetector()
        self.candidates = []            # (side, fair_up, base_up, Binance event) waiting for the decision
        self.pending = set()            # sides with an order in flight or done for the window
        self.inflight = set()
        self.bought = {}
        self.last_buy = {}
        self.last_side = None
        self.orders = {}                # tag -> (side, record)
        self.retries = []               # (side, first record): first orders that bought nothing, to retry now


class StaleAsk:
    """Engine strategy. `params` are the normalized PARAMETERS['staleask'] values (the live bots' keys)."""

    uses_prices = True
    uses_trades = False
    independent_markets = False

    def __init__(self, markets, **params):
        self.params = dict(params)
        self.margin = stale_ask.margin_for(STRATEGY_ID, self.params)
        self.sizing = stale_ask.sizing_for(self.params)
        self.budget = float(self.params.get("budget_usdc", 5))
        self.buys = stale_ask.buys_for(self.params)
        self.gap_s = stale_ask.buy_gap_for(self.params)
        self.alternate = stale_ask.alternates(self.params)
        self.min_gap = stale_ask.min_gap_for(self.params)
        self.min_gap_pct = stale_ask.min_gap_pct_for(self.params)
        self.min_ask_age = stale_ask.min_ask_age_for(self.params)
        self.min_book_events = stale_ask.min_book_events_for(self.params)
        self.vol_scale = stale_ask.vol_scale_for(self.params)
        self.retry_at_fair = stale_ask.retries_at_fair(self.params)
        self.feed = stale_ask.spot_feed_for(self.params)
        if self.feed not in ("binance", "perp"):
            raise ValueError("The stale-ask replay has Binance spot and perp data only; use feed 0 or 2")
        self.stream = "spot" if self.feed == "binance" else "perp_spot"
        self.move_bp = stale_ask.event_move_bp_for(self.params)
        self.decide_on_order_end = self.retry_at_fair     # the engine decides on the market when an order ends
        self.prices = ReplaySignals()
        self.windows = {m.slug: _Window(m, self.move_bp) for m in markets}
        self.by_asset = {}
        for window in sorted(self.windows.values(), key=lambda w: w.market.start_us):
            self.by_asset.setdefault(window.market.asset, []).append(window)
        self._next = {asset: 0 for asset in self.by_asset}
        self.records = []               # one dict per decision, as the bot's stale-ask log line
        self.signals = {}               # slug -> decisions in that market (batch check_metrics)
        self.events = 0

    # --- feed ----------------------------------------------------------------

    def observe_feed(self, event, now):
        """Record a delivered Chainlink report or Binance update; return the slugs to decide on now."""
        compiled = getattr(event, "compiled_candidates", None)
        if compiled is not None:
            for slug, side, fair_up, base_up in compiled:
                self.windows[slug].candidates.append((side, fair_up, base_up, event))
            return [slug for slug, _, _, _ in compiled]
        kind = event.kind
        if kind == "binance":
            self.events += 1
            ms = now / 1000.0
            self.prices.record(event.asset, {"stream": self.stream, "value": event.price, "received_timestamp": ms})
            return self._detect(event, now)
        if kind in ("spot", "twap60"):
            update = {"stream": "chainlink_spot" if kind == "spot" else "chainlink_twap",
                      "value": float(event.price), "received_timestamp": now / 1000.0,
                      "timestamp": event.exchange_us // 1000, "window_seconds": 60}
            self.prices.record(event.asset, update)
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
            if window.stop_us <= now:
                continue
            m = window.market
            fair_up = self.prices.fair_up(m.asset, m.start_us // SECOND, m.end_us // SECOND, t, binance=True,
                                          vol_scale=self.vol_scale, feed=self.feed)
            if fair_up is None:
                continue
            if self.move_bp > 0:
                # LabStrategy._stale_ask_event: the feed's own move, no fair value before the event.
                move = self.prices.move_bp(feed_key(m.asset, self.feed), t, stale_ask.EVENT_LOOKBACK_S)
                side, base = window.detector.update(t, move), None
            else:
                side = window.detector.update(t, fair_up)
                base = window.detector.base
            if side is not None:
                window.candidates.append((side, fair_up, base, event))
                wanted.append(m.slug)
        return wanted

    # --- decisions -----------------------------------------------------------

    def _reconcile(self, window, view):
        """Order results the bot has received by now (the engine's acknowledged order states)."""
        if not window.orders:
            return
        known = {o.intent.tag: o for o in view.orders if o.intent.tag in window.orders}
        for tag, order in known.items():
            if order.status not in TERMINAL:
                continue
            side, record = window.orders.pop(tag)
            record["outcome"] = "filled" if order.filled > 0 else "no_match"
            # Only a FAK the venue killed for no match retries, as live (`no_match`); a reject does not.
            if (order.filled <= 0 and order.status == "unfilled_remainder" and self.retry_at_fair
                    and record.get("attempt", 1) == 1
                    and stale_ask.capped_limit(stale_ask.limit_price(record["fair"], 0.0), self.params)
                    > record["limit"] + 1e-9):
                window.retries.append((side, record))        # the side stays taken until the retry ends
                continue
            window.inflight.discard(side)
            record["fill_shares"] = float(order.filled)
            if order.filled > 0:
                # _stale_next_row: one more buy on this side; the side is free again unless it has all its buys.
                window.bought[side] = window.bought.get(side, 0) + 1
                window.last_buy[side] = record["decision_us"] / SECOND
                window.last_side = side
                if window.bought[side] < self.buys:
                    window.pending.discard(side)
            else:
                window.pending.discard(side)

    def on_decision(self, view):
        actions = []
        for market in view.markets:
            window = self.windows.get(market.slug)
            if window is None:
                continue
            self._reconcile(window, view)
            retries, window.retries = window.retries, []
            for side, first in retries:
                intent = self._retry(window, view, side, first)
                if intent is not None:
                    actions.append(intent)
            candidates, window.candidates = window.candidates, []
            for side, fair_up, base_up, event in candidates:
                intent = self._decide(window, view, side, fair_up, base_up, event)
                if intent is not None:
                    actions.append(intent)
        return actions

    def _decide(self, window, view, tok, fair_up, base_up, event):
        """LabStrategy._stale_decide on the replayed book."""
        now = view.now_us
        if not window.begin_us <= now < window.stop_us or tok in window.pending:
            return None
        if self.alternate:
            if window.last_side == tok or window.inflight:
                return None
        else:
            last = window.last_buy.get(tok)
            if last is not None and now / SECOND < last + self.gap_s:
                return None
        market = window.market
        outcome = "Up" if tok == "U" else "Down"
        fair = fair_up if tok == "U" else 1 - fair_up
        before = None if base_up is None else (base_up if tok == "U" else 1 - base_up)
        limit = stale_ask.capped_limit(stale_ask.limit_price(fair, self.margin), self.params)
        book = view.book(market.slug, outcome)
        ask = float(book.asks[0][0]) if book is not None and book.asks else None
        age_us = None if book is None or ask is None else book.best_ask_age_us
        events = None if book is None else book.changes_500ms
        stake, kelly_f = stale_ask.stake_for(self.sizing, self.budget, self.params, fair, ask, limit)
        record = {"market_slug": market.slug, "side": tok, "binance_event_us": event.exchange_us,
                  "receive_us": event.receipt_us, "decision_us": now, "fair": round(fair, 4),
                  "fair_before": None if before is None else round(before, 4), "limit": limit,
                  "ask_at_decision": ask, "seconds_left": round((market.end_us - now) / SECOND, 3),
                  "margin": self.margin, "min_gap": self.min_gap, "min_gap_pct": self.min_gap_pct,
                  "min_ask_age": self.min_ask_age,
                  "min_book_events": self.min_book_events, "vol_scale": self.vol_scale,
                  "ask_age_ms": None if age_us is None else round(age_us / 1000.0, 1), "book_events": events,
                  "sizing": self.sizing, "kelly_f": kelly_f,
                  "stake_usdc": stake, "status": "decided", "outcome": None, "tag": None}
        self.records.append(record)
        self.signals[market.slug] = self.signals.get(market.slug, 0) + 1
        small_gap = ask is not None and stale_ask.gap_too_small(fair, ask, self.min_gap, self.min_gap_pct)
        fresh = bool(self.min_ask_age) and (age_us is None or age_us < self.min_ask_age * SECOND)
        quiet = bool(self.min_book_events) and (events is None or events < self.min_book_events)
        if (ask is None or ask > limit + 1e-9 or small_gap or fresh or quiet
                or (self.sizing != "usd" and stale_ask.below_minimum(stake, limit))):
            if ask is None or ask > limit + 1e-9:
                record["status"] = "no_stale_ask"
            elif small_gap:
                record["status"] = "small_gap"
            elif fresh:
                record["status"] = "fresh_ask"
            elif quiet:
                record["status"] = "quiet_book"
            else:
                record["status"] = "small_stake"
            return None
        return self._send(window, tok, record, limit, stake)

    def _send(self, window, tok, record, limit, stake):
        market = window.market
        limit_dec = Decimal(str(limit))
        if not Decimal(0) < limit_dec < 1:
            record["status"] = "bad_limit"
            return None
        shares = (Decimal(str(stake)) / limit_dec).quantize(CENT, rounding=ROUND_DOWN)
        tag = f"{STRATEGY_ID}:{market.slug}:{tok}:{len(self.records)}"
        record.update(status="sent", tag=tag, shares=float(shares))
        window.pending.add(tok)
        window.inflight.add(tok)
        window.orders[tag] = (tok, record)
        return OrderIntent(market.slug, "BUY", shares, limit_dec, tif="FAK", tag=tag,
                           outcome="Up" if tok == "U" else "Down")

    def _retry(self, window, view, tok, first):
        """LabStrategy._stale_retry: one more FAK at once, capped at the decision's fair value, when the best ask
        is at or under it; else the side is free for a later event."""
        now = view.now_us
        market = window.market
        limit = stale_ask.capped_limit(stale_ask.limit_price(first["fair"], 0.0), self.params)
        book = view.book(market.slug, "Up" if tok == "U" else "Down")
        ask = float(book.asks[0][0]) if book is not None and book.asks else None
        record = {**first, "attempt": 2, "decision_us": now, "limit": limit, "margin": 0.0,
                  "ask_at_decision": ask, "seconds_left": round((market.end_us - now) / SECOND, 3),
                  "ask_age_ms": (None if book is None or ask is None or book.best_ask_age_us is None
                                 else round(book.best_ask_age_us / 1000.0, 1)),
                  "book_events": None if book is None else book.changes_500ms,
                  "status": "decided", "outcome": None, "tag": None, "fill_shares": None}
        record.pop("shares", None)
        stake, kelly_f = stale_ask.stake_for(self.sizing, self.budget, self.params, first["fair"], ask, limit)
        record.update(stake_usdc=stake, kelly_f=kelly_f)
        self.records.append(record)
        if (now >= window.stop_us or ask is None or ask > limit + 1e-9
                or (self.sizing != "usd" and stale_ask.below_minimum(stake, limit))):
            record["status"] = ("expired" if now >= window.stop_us else "no_stale_ask" if ask is None or ask > limit + 1e-9
                                else "small_stake")
            window.pending.discard(tok)
            window.inflight.discard(tok)
            return None
        window.inflight.discard(tok)
        intent = self._send(window, tok, record, limit, stake)
        if intent is None:
            window.pending.discard(tok)
        return intent


def constructor(markets, parameters):
    return StaleAsk(markets, **parameters)
