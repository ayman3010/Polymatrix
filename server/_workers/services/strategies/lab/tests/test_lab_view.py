"""The Lab view holds exactly what the view built the old way held: random windows, books, quotes and fills."""

import os
import random
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab import rules  # noqa: E402
from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from _workers.services.strategies.lab_strategy import LabStrategy, _Window  # noqa: E402
from _workers.services.strategies.resting_maker_strategy import Placement  # noqa: E402
from _workers.services.streams.order_book_state import Book, OrderBookState  # noqa: E402


def _old_book_top(strat, up_token, fallback):
    books = strat._order_books()
    bids, asks = books.levels(up_token, "SELL"), books.levels(up_token, "BUY")
    if not bids or not asks:
        return fallback[0], fallback[1], (None, None)
    return bids[0][0], asks[0][0], (bids[0][1], asks[0][1])


def _old_view(strat, window):
    """LabStrategy._view before the change (with its _book_top, filled() and _paid scans)."""
    up_token, down_token = str(window.rows["U"]["token_id"]), str(window.rows["D"]["token_id"])
    bid, ask = strat._top(up_token, down_token)
    inputs = (window.taker or window.maker).inputs
    sizes = (None, None)
    if "sizes" in inputs:
        bid, ask, sizes = _old_book_top(strat, up_token, (bid, ask))

    def filled(tok):
        return sum(p.filled for p in window.placements if p.tok == tok)

    def paid(tok):
        shares = filled(tok)
        if shares <= 0:
            return None
        return sum(p.filled * p.price for p in window.placements if p.tok == tok) / shares

    return rules.View(
        signals=strat.signals, coin=window.coin, start=window.start, end=window.end, now=window.clock,
        up_bid=None if bid is None else float(bid), up_ask=None if ask is None else float(ask),
        usdc=float(window.rows["U"].get("order_size_usdc") or 0.0),
        filled={"U": filled("U"), "D": filled("D")}, paid={tok: paid(tok) for tok in "UD"},
        state=window.state, up_bid_size=sizes[0], up_ask_size=sizes[1],
        peer=strat._peer(window) if "peer" in inputs else None,
    )


def _bits(x):
    if isinstance(x, dict):
        return {k: _bits(v) for k, v in x.items()}
    if isinstance(x, rules.Peer):
        return tuple(_bits(getattr(x, f)) for f in ("up_bid", "up_ask", "k_outer", "k_inner"))
    return type(x).__name__, repr(x)


def _fields(view):
    return {f: _bits(getattr(view, f)) for f in ("coin", "start", "end", "now", "up_bid", "up_ask", "usdc", "filled",
                                                  "paid", "up_bid_size", "up_ask_size", "peer", "_cache")}


def _random_book(rng):
    book = Book()
    for side in (book.bids, book.asks):
        if rng.random() < 0.1:
            continue                                            # one-sided book
        for _ in range(rng.randrange(0, 40)):
            price = round(rng.randrange(1, 10000) / 10000, 4)
            side[price] = rng.choice([0.0, 0.0, round(rng.uniform(0.01, 900), 2), 5.0])   # snapshots keep size 0
    return book


def _run(seed, steps=400):
    rng = random.Random(seed)
    names = list(rules.TAKER_RULES) + list(rules.MAKER_RULES)
    books = OrderBookState()
    start = 1_700_000_100
    active = {}
    windows = []
    monitor = SimpleNamespace(active_orders=active, websocket_service=SimpleNamespace(order_books=books),
                              _as_utc=lambda dt: dt)
    old, new = LabStrategy(monitor), LabStrategy(monitor)
    new.signals = old.signals = Signals()
    for i in range(12):
        minutes = rng.choice([5, 15])
        end = start + 60 * minutes
        name = f"btc_lab_{rng.choice(names)}_{minutes}m"
        rows = {}
        for tok, outcome in (("U", "up"), ("D", "down")):
            rows[tok] = {"id": f"{i}{tok}", "token_id": f"t{i}{tok}", "outcome": outcome, "strat_name": name,
                         "market_slug": f"btc-updown-{minutes}m-{start}", "order_size_usdc": rng.choice([5.0, None, 7]),
                         "expires_at": datetime.fromtimestamp(end, timezone.utc)}
        books.link_pair(rows["U"]["token_id"], rows["D"]["token_id"])
        if rng.random() < 0.7:
            window = new._make_window(start, end, "btc", rows)
        else:                                                  # built by hand: no fixed view inputs
            rule = rules.rule_name(name, "_lab_")
            window = _Window(start=start, end=end, coin="btc", rows=rows, rule=rule,
                             taker=rules.TAKER_RULES.get(rule), maker=rules.MAKER_RULES.get(rule))
        windows.append(window)
        if minutes == 5 and rng.random() < 0.5:                  # a peer market for the nested 15m rules
            peer_start = start - 300 + 900 - 300
            for tok, outcome in (("U", "up"), ("D", "down")):
                row = {"id": f"p{i}{tok}", "token_id": f"p{i}{tok}", "outcome": outcome,
                       "market_slug": f"btc-updown-5m-{peer_start}"}
                active.setdefault(f"pc{i}", {}).setdefault(row["token_id"], []).append(row)
    checked = 0
    for _ in range(steps):
        window = rng.choice(windows)
        up, down = window.rows["U"]["token_id"], window.rows["D"]["token_id"]
        r = rng.random()
        if r < 0.3:
            books.books[rng.choice([up, down])] = _random_book(rng)
        elif r < 0.4:
            books.books.pop(rng.choice([up, down]), None)
        elif r < 0.55:
            quote = (rng.choice([None, 0.45, "0.47", 0.5]), rng.choice([None, 0.52, 0.55]))
            tok = rng.choice([up, down])
            for strat in (old, new):
                strat._quotes[tok] = quote
        elif r < 0.6:
            for strat in (old, new):
                strat._quotes.pop(up, None)
                strat._quotes.pop(down, None)
        elif r < 0.8:
            window.placements.append(Placement(key=f"k{rng.random()}", tok=rng.choice("UD"),
                                               price=rng.randrange(1, 99) / 100, shares=10.0,
                                               filled=rng.choice([0.0, 5.0, round(rng.uniform(0, 10), 2)])))
        elif window.placements:
            rng.choice(window.placements).filled = round(rng.uniform(0, 10), 2)
        window.clock = start + rng.uniform(0, 900)
        if window.taker is None and window.maker is None:
            continue
        a, b = _old_view(old, window), new._view(window)
        assert _fields(b) == _fields(a) and b.state is window.state and b.signals is old.signals
        assert new._peer_tokens == old._peer_tokens
        checked += 1
    return checked


def test_view_matches_the_old_view():
    for seed in range(6):
        assert _run(seed) > 300


def test_book_top_matches_the_sorted_levels():
    """Best levels without sorting: own and mirrored books, off-grid prices that tie once mirrored, equal sizes."""
    rng = random.Random(11)
    books = OrderBookState()
    books.link_pair("UP", "DN")
    strat = LabStrategy(SimpleNamespace(websocket_service=SimpleNamespace(order_books=books)))
    sizes = [0.0, -1.0, float("nan"), 5.0, 5.0, 12.5, 900.0, 0.01, 1e-12]
    checked = 0
    for _ in range(4000):
        books.books.clear()
        for token in rng.choice([["UP"], ["DN"], ["UP", "DN"], []]):
            book = Book()
            for side in (book.bids, book.asks):
                cluster = rng.uniform(0, 1) if rng.random() < 0.4 else None   # every price near the best
                for _ in range(rng.choice([0, 1, 2, 5, 40])):
                    grid = rng.choice([4, 4, 5, 6])                    # off the 4-decimal grid: mirrored ties
                    if cluster is not None:
                        price = round(cluster + rng.uniform(0, 0.0012), rng.choice([5, 6]))
                    else:
                        price = round(rng.choice([rng.uniform(0, 1), 0.5, 0.12345, 0.12346, 0.12354, 1.0, 0.0]), grid)
                    side[price] = rng.choice(sizes)
            books.books[token] = book
        fallback = rng.choice([(None, None), (0.4, 0.6), ("0.4", None)])
        new, old = strat._book_top("UP", fallback), _old_book_top(strat, "UP", fallback)
        assert repr(new) == repr(old) and _bits(new[0]) == _bits(old[0]) and _bits(new[1]) == _bits(old[1])
        assert [_bits(x) for x in new[2]] == [_bits(x) for x in old[2]]
        checked += new[2] != (None, None)
    assert checked > 1000


def test_scratch_rules_change_neither_the_state_nor_the_view():
    """The quote reuses the view a scratch rule just read, which is exact only if scratch rules write nothing."""
    rng = random.Random(3)
    signals = Signals()
    for i in range(400):
        signals.record("btc", {"stream": "spot", "value": 60000 + rng.gauss(0, 20), "received_timestamp": (1000 + i * 0.5) * 1000})
    scratch_rules = [s for s in rules.SCRATCHES.values() if s is not None]
    assert len(scratch_rules) >= 2
    for _ in range(2000):
        filled = {"U": rng.choice([0.0, 0.0, 6.0, 12.0]), "D": rng.choice([0.0, 0.0, 6.0])}
        paid = {tok: (rng.uniform(0.2, 0.8) if filled[tok] > 0 else None) for tok in "UD"}
        bid = round(rng.uniform(0.05, 0.9), 2)
        view = rules.View(signals=signals, coin="btc", start=1000, end=1300, now=1000 + rng.uniform(0, 200),
                          up_bid=bid, up_ask=round(bid + 0.01, 2), filled=filled, paid=paid,
                          state=rng.choice([{}, {"x": 1}]))
        before = (repr(view.state), repr(view._cache), _fields(view))
        for scratch in scratch_rules:
            scratch(view)
            assert (repr(view.state), repr(view._cache), _fields(view)) == before
