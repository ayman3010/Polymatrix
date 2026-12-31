"""Paper fills for resting limit BUY orders, from the live queue and trade prints.

An order joins behind `ahead_fraction` of the displayed queue at its price. A print at that price fills it only after
the size ahead of it has traded; a print through its price (a seller below it) fills it, capped by the print size.
The paper bots use the shared fill model (_core/trading/fill_model.py, fit on live fills in research/fill-calibration):
ahead_fraction = QUEUE_SHARE['crypto'], prints only. A buyer of
the paired token at 1 - p trades against bids at p, so pair prints count too. No latency is modelled, so
this is an upper bound on what a live order would get.

Options (the backtest replay sets them; the bots keep the defaults): `ahead_fraction` joins behind that share of
the displayed size, and `cancels_ahead` (for all orders, or per order in `place`) also moves the order up when `refresh_levels` sees its level drop by more
than the prints at its price since the last change (cancels ahead, spread pro rata over the level). Fit on the
live maker probe of Oct 28 (deploy/box/calibrate_maker_fills.py): the defaults caught 41% of the live fills and
filled late; cancels ahead with fraction 0.5 caught 81% and filled about as often as live.
`cancel_share` scales the cancels ahead (1 = pro rata over the level; less = cancels come more from behind us).
The print of a trade and the level drop it causes come in either order (in 20 recorded ETH 5m markets the drop came
first for 2,594 trades and the print first for 700). A drop is first explained by the prints at our price since the
last change; the rest counts as cancels at once but stays open for MATCH_S: a print in that time is matched to it, and
the queue gets back the cancel move of the matched shares (the print then moves the queue by its own size, once).
A print that no drop has explained yet waits MATCH_S for its drop. So one trade moves the queue once, in either order.
Books with no clock (a test stub, the spot10 replay's books) keep the earlier rule: prints explain only a later drop,
until the next level change.

`crosses(token_id, price)` is the post-only check of a live bid: a bid at or above the token's best ask would trade,
so the exchange refuses it ("invalid post-only order: order crosses book").
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Optional

from _workers.services.streams.order_book_state import OrderBookState

_EPS = 1e-9
# A print and its level drop belong together when they come at most this far apart (seconds of the books' clock).
MATCH_S = 1.0


@dataclass
class PaperRestingOrder:
    token_id: str
    price: float
    size: float
    queue_ahead: float
    filled: float = 0.0
    level: Optional[float] = None   # displayed size at our price at the last level change (cancels_ahead)
    printed: float = 0.0            # prints at our price that no level drop has explained yet
    printed_at: Optional[float] = None
    pending_drop: float = 0.0       # level drop counted as cancels that a print may still explain
    pending_move: float = 0.0       # the queue move given for pending_drop
    pending_at: Optional[float] = None
    cancels: bool = False           # this order moves up on cancels ahead (refresh_levels)


class PaperRestingOrders:
    def __init__(
        self,
        order_books: Optional[OrderBookState] = None,
        on_event: Optional[Callable[..., None]] = None,
        cancels_ahead: bool = False,
        ahead_fraction: float = 1.0,
        cancel_share: float = 1.0,
    ) -> None:
        self.order_books = order_books or OrderBookState()
        self.cancels_ahead, self.ahead_fraction = cancels_ahead, float(ahead_fraction)
        self.cancel_share = float(cancel_share)
        self.orders: Dict[str, PaperRestingOrder] = {}
        self._orders_by_token: Dict[str, Dict[str, PaperRestingOrder]] = {}
        # Called as on_event(event, key, order, **fields) for each queue or fill step (the order event log).
        self.on_event = on_event

    def _emit(self, event: str, key: str, order: PaperRestingOrder, **fields: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event, key, order, **fields)
        except Exception:  # logging must never change a fill
            pass

    def place(self, key: str, token_id: str, price: float, size: float,
              cancels_ahead: Optional[bool] = None) -> PaperRestingOrder:
        """`cancels_ahead` sets the cancels-ahead model for this order only; None takes the instance default."""
        depth = self.order_books.bid_depth(token_id, price)
        # Unknown depth: assume we are never reached by prints at our price, only by trade-throughs.
        ahead = math.inf if depth is None else depth * self.ahead_fraction
        order = PaperRestingOrder(str(token_id), float(price), float(size), ahead,
                                  level=None if depth is None else float(depth),
                                  cancels=self.cancels_ahead if cancels_ahead is None else bool(cancels_ahead))
        self.cancel(key)
        self.orders[key] = order
        self._orders_by_token.setdefault(order.token_id, {})[key] = order
        return order

    def crosses(self, token_id: str, price: float) -> bool:
        """True when a post-only BUY at `price` would cross the token's book now (price at or above its best ask)."""
        try:
            ask = self.order_books.top(str(token_id))[1]
        except Exception:
            return False
        return ask is not None and float(price) >= float(ask) - _EPS

    def _now(self) -> Optional[float]:
        try:
            return float(self.order_books.clock())
        except Exception:
            return None

    @staticmethod
    def _fresh(at: Optional[float], now: Optional[float]) -> bool:
        return at is None or now is None or now - at <= MATCH_S

    def matched(self, key: str) -> float:
        order = self.orders.get(key)
        return order.filled if order else 0.0

    def cancel(self, key: str) -> float:
        order = self.orders.pop(key, None)
        if order is not None:
            by_token = self._orders_by_token[order.token_id]
            del by_token[key]
            if not by_token:
                del self._orders_by_token[order.token_id]
        return order.filled if order else 0.0

    def on_trade(self, trade: Dict[str, Any]) -> None:
        asset_id, side = str(trade["asset_id"]), str(trade["side"]).upper()
        # A sell advances bids on this token; a buy advances bids on its pair.
        # Most prints concern other markets, so avoid scanning every bot's orders.
        if side == "SELL":
            token_id = asset_id
        elif side == "BUY":
            token_id = self.order_books.pair(asset_id)
        else:
            return
        orders = self._orders_by_token.get(token_id)
        if not orders:
            return
        price = float(trade["price"])
        if side == "BUY":
            price = round(1 - price, 4)
        size = float(trade.get("size") or 0.0)
        now = self._now()
        for key, order in orders.items():
            if order.filled >= order.size - _EPS:
                continue
            ahead, filled = order.queue_ahead, order.filled
            if price < order.price - _EPS:
                # a print through our price: our level is gone; the fill is capped by the print size (fill model)
                order.filled = min(order.size, order.filled + size)
            elif abs(price - order.price) < _EPS:
                rest = size
                if order.cancels and order.pending_drop > _EPS:
                    if now is not None and order.pending_at is not None and now - order.pending_at <= MATCH_S:
                        # the level drop of this trade came first and was counted as cancels: undo that move
                        matched = min(size, order.pending_drop)
                        back = order.pending_move * matched / order.pending_drop
                        order.queue_ahead += back
                        order.pending_drop -= matched
                        order.pending_move -= back
                        rest = size - matched
                    else:
                        order.pending_drop = order.pending_move = 0.0
                if rest > _EPS:
                    if not self._fresh(order.printed_at, now):
                        order.printed = 0.0
                    order.printed += rest
                    order.printed_at = now
                if size <= order.queue_ahead:
                    order.queue_ahead -= size
                else:
                    order.filled = min(order.size, order.filled + size - order.queue_ahead)
                    order.queue_ahead = 0.0
            else:
                continue
            print_fields = {"print_price": price, "print_size": size, "print_asset": asset_id, "ahead_before": ahead}
            if order.filled > filled + _EPS:
                self._emit("fill", key, order, shares=order.filled - filled, through=price < order.price - _EPS,
                           **print_fields)
            elif order.queue_ahead < ahead:
                self._emit("queue", key, order, **print_fields)

    def refresh_levels(self, token_ids: Optional[Iterable[str]] = None) -> None:
        """For the orders with the cancels-ahead model: after a book update, a drop in the displayed size at an order's
        price that the prints at that price do not explain is cancels; the size ahead loses cancel_share x drop x
        ahead / level. A print
        that comes after its drop (within MATCH_S) takes that move back (on_trade), so a trade is never counted twice.
        `token_ids`: only the orders on these tokens and their pairs (the tokens of the book event; an order may read
        its pair's book); None checks every order."""
        if not self.orders:
            return
        if token_ids is None:
            items = list(self.orders.items())
        else:
            tokens = set()
            for t in token_ids:
                tokens.add(str(t))
                p = self.order_books.pair(str(t))
                if p is not None:
                    tokens.add(p)
            items = [kv for t in tokens for kv in self._orders_by_token.get(t, {}).items()]
        now = None
        for key, order in items:
            if not order.cancels or order.level is None or order.filled >= order.size - _EPS:
                continue
            size = self.order_books.bid_depth(order.token_id, order.price)
            if size is None or abs(size - order.level) < _EPS:
                continue
            if now is None:
                now = self._now()
            fall = order.level - size
            ahead = order.queue_ahead
            drop = 0.0
            if fall > _EPS:
                if order.printed > _EPS and not self._fresh(order.printed_at, now):
                    order.printed = 0.0
                explained = min(order.printed, fall)          # prints that came before their drop
                order.printed -= explained
                drop = fall - explained
                if drop > _EPS and order.level > _EPS and math.isfinite(ahead):
                    move = min(ahead, self.cancel_share * drop * min(1.0, ahead / order.level))
                    order.queue_ahead = ahead - move
                    if order.pending_drop > _EPS and not self._fresh(order.pending_at, now):
                        order.pending_drop = order.pending_move = 0.0
                    order.pending_drop += drop
                    order.pending_move += move
                    order.pending_at = now
            order.level = float(size)
            if now is None:
                order.printed = 0.0         # no clock: a level change ends the prints it may explain (as before)
            if order.queue_ahead < ahead - _EPS:
                self._emit("queue", key, order, ahead_before=ahead, cancelled=drop)
