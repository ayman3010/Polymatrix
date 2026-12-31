"""OrderBookState gives the books of the code before the ingestion speed-ups, on random market-channel input."""

import json
import os
import random
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.streams.order_book_state import _LEVELS, Book, OrderBookState, _level  # noqa: E402
from _workers.services.streams.polymarket_data_stream_service import PolymarketDataStreamService  # noqa: E402


class _OldBooks(OrderBookState):
    """`apply` and `apply_changes` as they were: `_level` for every snapshot level; every price change parsed,
    then the ones with a book applied. They had no `skip`; these tests give none."""

    def apply(self, message, skip=()):
        assert skip == ()
        kind = message.get("event_type") or message.get("type")
        if kind == "book":
            book = Book()
            for level in message.get("bids") or message.get("buys") or []:
                book.bids[_level(level["price"])] = float(level["size"])
            for level in message.get("asks") or message.get("sells") or []:
                book.asks[_level(level["price"])] = float(level["size"])
            self.books[str(message.get("asset_id"))] = book
        elif kind == "price_change":
            for change in message.get("price_changes") or message.get("changes") or []:
                book = self.books.get(str(change.get("asset_id") or message.get("asset_id")))
                if book is None:
                    continue
                levels = book.bids if str(change.get("side", "")).upper() == "BUY" else book.asks
                price, size = _level(change["price"]), float(change["size"])
                if size <= 0:
                    levels.pop(price, None)
                else:
                    levels[price] = size
        elif kind == "last_trade_price":
            return {
                "asset_id": str(message.get("asset_id")),
                "side": str(message.get("side", "")).upper(),
                "price": float(message["price"]),
                "size": float(message.get("size") or 0.0),
            }
        return None

    def apply_changes(self, changes, skip=()):
        assert skip == ()
        levels_of = _LEVELS.get
        parsed = []
        for asset_id, price, size, side in changes:
            level = levels_of(price)
            if level is None:
                level = _level(price)
                if len(_LEVELS) > 8192:
                    _LEVELS.clear()
                _LEVELS[price] = level
            parsed.append((asset_id, level, float(size), side == "BUY" or side.upper() == "BUY"))
        books = self.books
        for asset_id, price, size, is_bid in parsed:
            book = books.get(asset_id)
            if book is None:
                continue
            levels = book.bids if is_bid else book.asks
            if size <= 0:
                levels.pop(price, None)
            else:
                levels[price] = size


def _snapshot(state):
    return {token: (list(book.bids.items()), list(book.asks.items())) for token, book in state.books.items()}


def _exact_snapshot(state):
    """Books in insertion order, by repr so that NaN and -0.0 keys compare too."""
    return {token: ([(repr(p), repr(s)) for p, s in book.bids.items()], [(repr(p), repr(s)) for p, s in book.asks.items()])
            for token, book in state.books.items()}


def _price(rng):
    roll = rng.random()
    if roll < 0.03:
        return rng.choice(["x", "", "0.5.1", "1e", "--1"])
    if roll < 0.05:
        return rng.choice(["0.50", "5e-1", " 0.5", "1", "0", "inf"])
    return f"{rng.randrange(1, 100) / 100:g}"


def _size(rng):
    roll = rng.random()
    if roll < 0.03:
        return rng.choice(["abc", "", "1,5"])
    return rng.choice(["0", "0.0", f"{rng.uniform(1, 900):.2f}", f"{rng.uniform(1, 900):.6f}"])


def _entries(rng, tokens):
    return [(rng.choice(tokens), _price(rng), _size(rng), rng.choice(["BUY", "SELL", "buy", "Sell", ""]))
            for _ in range(rng.randrange(1, 5))]


def _price_change_text(entries):
    changes = [{"asset_id": a, "price": p, "size": s, "side": d, "hash": "9a" * 8, "best_bid": "0.4", "best_ask": "0.6"}
               for a, p, s, d in entries]
    return json.dumps({"market": "0xm", "price_changes": changes, "timestamp": "1", "event_type": "price_change"},
                      separators=(",", ":"))


def _book_text(rng, token):
    levels = lambda: [{"price": f"{rng.randrange(1, 100) / 100:g}", "size": f"{rng.uniform(1, 900):.2f}"}
                      for _ in range(rng.randrange(0, 12))]
    return json.dumps([{"event_type": "book", "asset_id": token, "market": "0xm", "bids": levels(), "asks": levels()}])


def _apply_or_error(apply, entries):
    try:
        apply(entries)
    except ValueError as exc:
        return str(exc)
    return None


def test_apply_changes_matches_the_old_code_entry_by_entry():
    """Same books, the same ValueError (a malformed entry of a token with no book too) and the same level cache."""
    rng = random.Random(11)
    old, new = _OldBooks(), OrderBookState()
    for state in (old, new):
        state.books["A"], state.books["B"] = Book(), Book()
    raised = 0
    for _ in range(20000):
        entries = _entries(rng, "AABBCD")
        before = _snapshot(new)
        cache = dict(_LEVELS)
        error = _apply_or_error(old.apply_changes, entries)
        old_cache = dict(_LEVELS)
        _LEVELS.clear()
        _LEVELS.update(cache)
        assert _apply_or_error(new.apply_changes, entries) == error
        assert _LEVELS == old_cache
        if error is not None:
            raised += 1
            assert _snapshot(new) == before
        assert _snapshot(new) == _snapshot(old)
    assert raised > 1000


def test_socket_reads_give_the_old_books_with_bad_numbers_on_any_token():
    """Reads of 1 to 10 frames through the stream service, against the service on the old code."""
    rng = random.Random(12)
    frames = []
    for _ in range(6000):
        roll = rng.random()
        if roll < 0.02:
            frames.append(_book_text(rng, rng.choice("ABBC")))
        elif roll < 0.03:
            frames.append(json.dumps({"event_type": "last_trade_price", "asset_id": rng.choice("AC"), "price": "0.5",
                                      "side": "BUY", "size": "3", "market": "0xm"}))
        else:
            frames.append(_price_change_text(_entries(rng, "AABBCCD")))
    services = []
    for books in (_OldBooks(), OrderBookState()):
        service = PolymarketDataStreamService()
        service.order_books = books
        trades = []
        service.set_trade_callback(trades.append)
        services.append((service, trades))
    (old, old_trades), (new, new_trades) = services
    for text in (_book_text(rng, "A"), _book_text(rng, "B")):
        old._handle_message(text)
        new._handle_message(text)
    i = 0
    while i < len(frames):
        n = rng.randrange(1, 11)
        old._handle_messages(frames[i:i + n])
        new._handle_messages(frames[i:i + n])
        assert _snapshot(new.order_books) == _snapshot(old.order_books)
        i += n
    assert new_trades == old_trades
    assert "C" in new.order_books.books and len(new.order_books.books["A"].bids) > 10


def _book_price(rng):
    roll = rng.random()
    if roll < 0.003:
        return rng.choice(["x", "", "0.5.1", None, [0.5], {"p": 1}])
    if roll < 0.05:
        return rng.choice(["nan", "NaN", "inf", "-inf", "-0", "0", "0.50", ".5", "5e-1", " 0.5", "0.123456", 0.5, 1, True])
    if roll < 0.15:
        return f"{rng.random():.6f}"   # many distinct texts, so the snapshot cache fills up and is cleared
    return f"{rng.randrange(1, 100) / 100:g}"


def _book_level(rng):
    level = {"price": _book_price(rng), "size": rng.choice(["0", f"{rng.uniform(1, 900):.2f}", "12", 3.5])}
    roll = rng.random()
    if roll < 0.001:
        level["size"] = rng.choice(["abc", None, ""])
        level["price"] = rng.choice(["0.5", "x"])
    elif roll < 0.0015:
        del level["price"]
    elif roll < 0.002:
        del level["size"]
    elif roll < 0.0025:
        level = rng.choice([["0.5", "1"], "0.5", None])
    elif roll < 0.003:   # the size is read first, so its error wins
        del level["price"]
        level["size"] = rng.choice(["abc", None])
    return level


def _apply_error(state, message):
    try:
        state.apply(message)
    except (KeyError, TypeError, ValueError) as exc:   # what the stream service catches
        return type(exc), str(exc)
    return None


def test_book_snapshots_match_the_old_code():
    """Random snapshots (odd, malformed and non-text prices, NaN, missing keys), each followed by price changes."""
    rng = random.Random(13)
    old, new = _OldBooks(), OrderBookState()
    failed = with_nan = 0
    for _ in range(6000):
        sides = [rng.choice(["bids", "buys"]), rng.choice(["asks", "sells"])]
        message = {"event_type": "book", "asset_id": rng.choice("AB"), "market": "0xm"}
        for side in sides:
            message[side] = [_book_level(rng) for _ in range(rng.randrange(0, 30))]
        if rng.random() < 0.01:
            message[sides[0]] = rng.choice([None, [], 5])
        error = _apply_error(old, message)
        assert _apply_error(new, message) == error
        failed += error is not None
        # A NaN level must stay a key of its own: a later NaN price change does not find it.
        entries = [(rng.choice("AB"), rng.choice(["nan", "0.5", f"{rng.randrange(1, 100) / 100:g}"]),
                    rng.choice(["0", "7"]), rng.choice(["BUY", "SELL"])) for _ in range(rng.randrange(0, 4))]
        old.apply_changes(entries)
        new.apply_changes(entries)
        assert _exact_snapshot(new) == _exact_snapshot(old)
        with_nan += any(p != p for book in new.books.values() for p in (*book.bids, *book.asks))
    assert 300 < failed < 2000
    assert with_nan > 100


def test_level_ages_and_change_counts_follow_the_clock():
    """A level's age starts when it stops being empty and survives size changes and snapshots; the change count
    is the price changes applied to the market's book in a window, read through either token of the pair."""
    clock = [100.0]
    state = OrderBookState(clock=lambda: clock[0])
    state.link_pair("UP", "DN")
    state.apply({"event_type": "book", "asset_id": "UP", "bids": [{"price": "0.40", "size": "10"}],
                 "asks": [{"price": "0.60", "size": "10"}, {"price": "0.61", "size": "5"}]})
    assert state.ask_age_s("UP", 0.60) == 0 and state.ask_age_s("UP", 0.62) is None
    assert state.changes_in("UP", 0.5) == 0 and state.changes_in("DN", 0.5) == 0 and state.changes_in("X", 0.5) is None
    clock[0] = 101.0
    state.apply_changes([("UP", "0.60", "25", "SELL"), ("UP", "0.62", "7", "SELL"), ("DN", "0.40", "7", "BUY")])
    clock[0] = 101.2
    assert state.ask_age_s("UP", 0.60) == pytest.approx(1.2) and state.ask_age_s("UP", 0.62) == pytest.approx(0.2)
    assert state.ask_age_s("DN", 0.60) == pytest.approx(1.2)          # the pair's bid at 0.40, from the snapshot
    assert state.changes_in("UP", 0.5) == 2 and state.changes_in("DN", 0.5) == 2    # the DN entry had no book
    clock[0] = 101.6
    state.apply({"event_type": "price_change", "price_changes": [
        {"asset_id": "UP", "side": "SELL", "price": "0.60", "size": "0"},
        {"asset_id": "UP", "side": "BUY", "price": "0.40", "size": "3"}]})
    assert state.ask_age_s("UP", 0.60) is None and state.ask_age_s("DN", 0.60) == pytest.approx(1.6)
    assert state.changes_in("UP", 0.5) == 2 and state.changes_in("UP", 1.0) == 4
    clock[0] = 102.0
    state.apply({"event_type": "book", "asset_id": "UP", "bids": [{"price": "0.40", "size": "3"}],
                 "asks": [{"price": "0.60", "size": "9"}, {"price": "0.62", "size": "7"}]})
    assert state.ask_age_s("UP", 0.60) == 0                           # empty before the snapshot: new
    assert state.ask_age_s("UP", 0.62) == pytest.approx(1.0) and state.ask_age_s("DN", 0.60) == pytest.approx(2.0)
    assert state.changes_in("UP", 0.5) == 2 and state.changes_in("UP", 1.5) == 4      # the history survives it
    clock[0] = 110.0
    state.apply_changes([("UP", "0.63", "1", "SELL")])
    assert state.changes_in("UP", 2.0) == 1 and len(state.books["UP"].changes) == 1   # old changes dropped
    # A 0-size level a snapshot shows is empty: its age starts when a later change fills it.
    state.apply({"event_type": "book", "asset_id": "UP", "bids": [], "asks": [{"price": "0.70", "size": "0"}]})
    assert state.ask_age_s("UP", 0.70) is None
    clock[0] = 111.0
    state.apply_changes([("UP", "0.70", "4", "SELL")])
    assert state.ask_age_s("UP", 0.70) == 0
