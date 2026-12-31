"""Level-2 order books kept from the Polymarket market channel (`book` and `price_change` events)."""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Callable, Container, Deque, Dict, Iterable, List, Optional, Tuple

# Level changes applied to a book are kept this long for `changes_in` (a strategy reads the activity of the book
# in the last 500 ms before it sends: a quiet book goes with a long exchange hold, docs/live_trading.md). One
# entry is counted per applied `price_change` entry of the subscribed token; every frame of the channel carries
# exactly one entry per token (checked on 425 live orders against the box recorder), so the count is the frame
# count of the market. Snapshots are not counted.
CHANGES_KEPT_S = 2.0
# Market prints kept per token for `trades_in` (the ML maker filter reads the prints of the last 5 s).
TRADES_KEPT_S = 6.0


def _level(price: Any) -> float:
    return round(float(price), 4)


# Price text -> level: a market channel repeats a few hundred price strings.
_LEVELS: Dict[str, float] = {}
# The same for book snapshots, kept apart so price changes see the cache they always had. NaN is not kept:
# each NaN level stays its own key, as `_level` makes it.
_BOOK_LEVELS: Dict[str, float] = {}


def _put_levels(out: Dict[float, float], levels: Iterable[Dict[str, Any]]) -> None:
    """Store book-snapshot levels by price, as `out[_level(price)] = float(size)` does."""
    levels_of = _BOOK_LEVELS.get
    for level in levels:
        size = float(level["size"])
        price = level["price"]
        if price.__class__ is not str:
            out[_level(price)] = size
            continue
        key = levels_of(price)
        if key is None:
            key = _level(price)
            if key == key:
                if len(_BOOK_LEVELS) > 8192:
                    _BOOK_LEVELS.clear()
                _BOOK_LEVELS[price] = key
        out[key] = size


class Book:
    """Bid and ask sizes by price for one token.

    `bid_since` / `ask_since` hold, per price, the clock time the level was last empty (its age starts there; a
    size change keeps it). `changes` holds the clock times of the level changes applied from `price_change`
    events, the last CHANGES_KEPT_S. The clock is `OrderBookState.clock` (monotonic seconds)."""

    def __init__(self) -> None:
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.bid_since: Dict[float, float] = {}
        self.ask_since: Dict[float, float] = {}
        self.changes: Deque[float] = deque()
        self.updated_at: Optional[float] = None

    def best_bid(self) -> Optional[float]:
        return max(self.bids) if self.bids else None

    def best_ask(self) -> Optional[float]:
        return min(self.asks) if self.asks else None

    def note_change(self, now: float) -> None:
        changes = self.changes
        changes.append(now)
        cutoff = now - CHANGES_KEPT_S
        while changes[0] < cutoff:
            changes.popleft()


def _set_level(levels: Dict[float, float], since: Dict[float, float], price: float, size: float, now: float) -> None:
    if size <= 0:
        levels.pop(price, None)
        since.pop(price, None)
    else:
        if levels.get(price, 0.0) <= 0:         # empty before (absent, or a 0-size level a snapshot showed)
            since[price] = now
        levels[price] = size


class OrderBookState:
    """Books per token, plus Up/Down pairs so one subscribed token describes both.

    A binary market's two books mirror each other: a bid on one token at p is an ask on the other at 1 - p.
    The monitor subscribes one token per market, so reads for the other token go through its pair.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.books: Dict[str, Book] = {}
        self._pairs: Dict[str, str] = {}
        self.clock = clock
        self.trades: Dict[str, Deque[Tuple[float, str, float, float]]] = {}   # token -> (clock, side, price, size)
        # Called with the token ids of each applied snapshot or price change, after the change (the paper resting
        # bids read the level drops: their cancels ahead). It must not raise; an error is ignored.
        self.on_change: Optional[Callable[[Iterable[str]], None]] = None

    def _changed(self, token_ids: Iterable[str]) -> None:
        callback = self.on_change
        if callback is None:
            return
        try:
            callback(token_ids)
        except Exception:  # a listener must never break the books
            pass

    def link_pair(self, token_a: str, token_b: str) -> None:
        self._pairs[str(token_a)] = str(token_b)
        self._pairs[str(token_b)] = str(token_a)

    def pair(self, token_id: str) -> Optional[str]:
        return self._pairs.get(str(token_id))

    def discard(self, token_ids: Iterable[str]) -> None:
        for token_id in token_ids:
            self.books.pop(str(token_id), None)
            self.trades.pop(str(token_id), None)

    def apply(self, message: Dict[str, Any], skip: Container[str] = ()) -> Optional[Dict[str, Any]]:
        """Update books from one market-channel event; return the trade for `last_trade_price` events.

        Snapshots and price changes of tokens in `skip` are not applied. A snapshot (the channel sends one after
        every trade on the market) keeps the age of each level it shows again and the change history. The
        snapshot after a reconnect keeps them too: a level emptied and refilled during the gap keeps its old age,
        and the gap has no changes (a decision right after the reopen reads a quiet book)."""
        kind = message.get("event_type") or message.get("type")
        if kind == "book":
            asset_id = str(message.get("asset_id"))
            if asset_id in skip:
                return None
            book = Book()
            _put_levels(book.bids, message.get("bids") or message.get("buys") or [])
            _put_levels(book.asks, message.get("asks") or message.get("sells") or [])
            now = self.clock()
            book.updated_at = now
            old = self.books.get(asset_id)
            for levels, since, before in ((book.bids, book.bid_since, None if old is None else old.bid_since),
                                          (book.asks, book.ask_since, None if old is None else old.ask_since)):
                for price, size in levels.items():
                    if size > 0:
                        since[price] = now if before is None else before.get(price, now)
            if old is not None:
                book.changes = old.changes
            self.books[asset_id] = book
            if self.on_change is not None:
                self._changed((asset_id,))
        elif kind == "price_change":
            now = None
            changed = set() if self.on_change is not None else None
            for change in message.get("price_changes") or message.get("changes") or []:
                asset_id = str(change.get("asset_id") or message.get("asset_id"))
                book = self.books.get(asset_id)
                if book is None or asset_id in skip:
                    continue
                is_bid = str(change.get("side", "")).upper() == "BUY"
                price, size = _level(change["price"]), float(change["size"])
                if now is None:
                    now = self.clock()
                _set_level(book.bids if is_bid else book.asks, book.bid_since if is_bid else book.ask_since,
                           price, size, now)
                book.note_change(now)
                book.updated_at = now
                if changed is not None:
                    changed.add(asset_id)
            if changed:
                self._changed(changed)
        elif kind == "last_trade_price":
            trade = {
                "asset_id": str(message.get("asset_id")),
                "side": str(message.get("side", "")).upper(),
                "price": float(message["price"]),
                "size": float(message.get("size") or 0.0),
            }
            self.note_trade(trade)
            return trade
        return None

    def note_trade(self, trade: Dict[str, Any]) -> None:
        """Keep a print of a token (subscribed or paired) for `trades_in`."""
        now = self.clock()
        kept = self.trades.setdefault(trade["asset_id"], deque())
        kept.append((now, trade["side"], trade["price"], trade["size"]))
        cutoff = now - TRADES_KEPT_S
        while kept[0][0] < cutoff:
            kept.popleft()

    def trades_in(self, token_id: str, seconds: float, now: Optional[float] = None) -> List[Tuple[str, float, float]]:
        """(side, price, size) of this token's prints in the last `seconds` (at most TRADES_KEPT_S), oldest first."""
        kept = self.trades.get(str(token_id))
        if not kept:
            return []
        cutoff = (self.clock() if now is None else now) - seconds
        return [(side, price, size) for t, side, price, size in kept if t >= cutoff]

    def apply_changes(self, changes: Iterable[Tuple[str, str, str, str]], skip: Container[str] = ()) -> None:
        """Apply `price_change` entries given as (asset_id, price, size, side) text, as `apply` does.

        Every entry is parsed before any is applied, so a malformed one changes nothing (ValueError). Entries
        for tokens with no book (an event carries both tokens of a market, and the monitor subscribes one) or in
        `skip` are only parsed."""
        books = self.books
        levels_of = _LEVELS.get
        parsed = []
        tokens = set() if self.on_change is not None else None
        for asset_id, price, size, side in changes:
            level = levels_of(price)
            if level is None:
                level = _level(price)
                if len(_LEVELS) > 8192:
                    _LEVELS.clear()
                _LEVELS[price] = level
            size = float(size)
            book = books.get(asset_id)
            if book is not None and asset_id not in skip:
                parsed.append((level, size, book, side == "BUY" or side.upper() == "BUY"))
                if tokens is not None:
                    tokens.add(asset_id)
        if not parsed:
            return
        now = self.clock()
        for price, size, book, is_bid in parsed:
            _set_level(book.bids if is_bid else book.asks, book.bid_since if is_bid else book.ask_since,
                       price, size, now)
            book.note_change(now)
            book.updated_at = now
        if tokens:
            self._changed(tokens)

    def quote_age_s(self, token_id: str) -> Optional[float]:
        """Age of the last observed book event, including mirrored outcomes."""
        book = self.books.get(str(token_id)) or self.books.get(self.pair(token_id) or "")
        if book is None or book.updated_at is None:
            return None
        return max(0.0, self.clock() - book.updated_at)

    def top(self, token_id: str) -> Tuple[Optional[float], Optional[float]]:
        """(best bid, best ask) for a token, from its own book or mirrored from its pair's."""
        book = self.books.get(str(token_id))
        if book is not None:
            return book.best_bid(), book.best_ask()
        other = self.books.get(self.pair(token_id) or "")
        if other is None:
            return None, None
        bid, ask = other.best_ask(), other.best_bid()
        return (
            None if bid is None else round(1 - bid, 4),
            None if ask is None else round(1 - ask, 4),
        )

    def levels(self, token_id: str, side: str) -> Optional[List[Tuple[float, float]]]:
        """(price, size) levels a taker on `side` walks, best first; None when neither book is known."""
        want_asks = str(side).upper() == "BUY"
        book = self.books.get(str(token_id))
        if book is not None:
            levels = list((book.asks if want_asks else book.bids).items())
        else:
            other = self.books.get(self.pair(token_id) or "")
            if other is None:
                return None
            # This token's asks are the pair's bids at 1 - p, and the reverse.
            levels = [(round(1 - p, 4), size) for p, size in (other.bids if want_asks else other.asks).items()]
        return sorted(((p, size) for p, size in levels if size > 0), reverse=not want_asks)

    def ask_age_s(self, token_id: str, price: float, now: Optional[float] = None) -> Optional[float]:
        """Seconds since this token's ask level at `price` was last empty (a size change does not reset it),
        from its own book or its pair's bid at 1 - price; None when the level is not known."""
        book = self.books.get(str(token_id))
        if book is not None:
            since = book.ask_since.get(_level(price))
        else:
            other = self.books.get(self.pair(token_id) or "")
            since = None if other is None else other.bid_since.get(_level(1 - price))
        if since is None:
            return None
        return max(0.0, (self.clock() if now is None else now) - since)

    def changes_in(self, token_id: str, seconds: float, now: Optional[float] = None) -> Optional[int]:
        """Level changes applied to this token's market in the last `seconds` (at most CHANGES_KEPT_S), from its
        own book or its pair's (a price change carries both tokens; the monitor keeps one book per market);
        None when neither book is known."""
        book = self.books.get(str(token_id)) or self.books.get(self.pair(token_id) or "")
        if book is None:
            return None
        cutoff = (self.clock() if now is None else now) - seconds
        count = 0
        for t in reversed(book.changes):        # newest first: stop at the first change before the window
            if t < cutoff:
                break
            count += 1
        return count

    def bid_depth(self, token_id: str, price: float) -> Optional[float]:
        """Resting size bidding for a token at price, or None when neither side of the market is known."""
        book = self.books.get(str(token_id))
        if book is not None:
            return book.bids.get(_level(price), 0.0)
        other = self.books.get(self.pair(token_id) or "")
        if other is None:
            return None
        return other.asks.get(_level(1 - price), 0.0)
