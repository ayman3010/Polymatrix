import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.monitoring.order_controller import OrderController  # noqa: E402
from _workers.services.strategies.updown_maker import quote  # noqa: E402
from _workers.services.strategies.updown_maker_strategy import UpDownMakerStrategy  # noqa: E402
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402


def _book(asset, bid, ask, bid_size=100.0, ask_size=100.0):
    return {"event_type": "book", "asset_id": asset, "bids": [{"price": str(bid), "size": str(bid_size)}],
            "asks": [{"price": str(ask), "size": str(ask_size)}]}


def test_quotes_join_only_the_side_the_book_leans_toward():
    # Heavy bid queue: the microprice sits near the ask, so Up joins the bid and Down rests one tick back.
    assert quote.targets(quote.Book(0.50, 0.51, 300, 50), 0, 0, 10) == (0.50, 0.48)
    # Heavy ask queue: the reverse.
    assert quote.targets(quote.Book(0.50, 0.51, 50, 300), 0, 0, 10) == (0.49, 0.49)
    # Unknown sizes use the mid: both sides join the touch.
    assert quote.targets(quote.Book(0.50, 0.51), 0, 0, 10) == (0.50, 0.49)
    # A 2c spread: both sides rest inside the touch band, never crossing it.
    assert quote.targets(quote.Book(0.50, 0.52), 0, 0, 10) == (0.50, 0.48)


def test_no_quotes_outside_the_calm_undecided_book():
    assert quote.targets(quote.Book(0.85, 0.86), 0, 0, 10) == (None, None)     # near-decided
    assert quote.targets(quote.Book(0.10, 0.11), 0, 0, 10) == (None, None)
    assert quote.targets(quote.Book(0.48, 0.52), 0, 0, 10) == (None, None)     # spread 4c
    assert quote.targets(quote.Book(None, 0.52), 0, 0, 10) == (None, None)


def test_inventory_cap_keeps_only_the_completing_side():
    book = quote.Book(0.50, 0.51)
    assert quote.targets(book, 10, 0, 10) == (None, 0.49)      # one open Up clip: only Down quotes
    assert quote.targets(book, 0, 10, 10) == (0.50, None)
    assert quote.targets(book, 10, 10, 10) == (0.50, 0.49)     # paired: both quote again
    assert quote.targets(book, 100, 95, 10) == (None, 0.49)    # Up hit its per-window total
    # The completing side joins its touch even when the book leans the other way.
    assert quote.targets(quote.Book(0.50, 0.51, 50, 300), 10, 0, 10) == (None, 0.49)
    assert quote.targets(quote.Book(0.50, 0.51, 300, 50), 0, 10, 10) == (0.50, None)
    assert quote.targets(quote.Book(0.50, 0.51, 300, 50), 10, 0, 10) == (None, 0.49)


def test_completing_bid_keeps_the_pair_under_one_dollar():
    book = quote.Book(0.50, 0.51)
    # 10 Up at 0.60: Down may pay at most 0.39 so the pair costs 0.99.
    assert quote.targets(book, 10, 0, 10, cost_up=6.0) == (None, 0.39)
    # 5 Down already at 0.45: the last 5 must average 0.33 to keep the whole window at 0.99.
    assert quote.targets(book, 10, 5, 20, cost_up=6.0, cost_down=2.25) == (0.50, 0.33)
    # Up bought at 0.99: no Down price completes a pair under $1.
    assert quote.targets(book, 10, 0, 10, cost_up=9.9) == (None, None)
    # The cap only lowers a bid; a cheap open leg keeps the normal quote.
    assert quote.targets(book, 0, 10, 10, cost_down=3.0) == (0.50, None)


def test_binance_pull_removes_the_hurt_side():
    assert quote.binance_pull(3.5) == (False, True)     # rise: Down bids are stale
    assert quote.binance_pull(-4.0) == (True, False)
    assert quote.binance_pull(1.0) == (False, False)
    assert quote.binance_pull(None) == (False, False)
    assert quote.binance_pull(1.0, 6.0) == (False, True)     # a slower 10 s rise also pulls Down
    assert quote.binance_pull(None, -5.0) == (True, False)
    assert quote.targets(quote.Book(0.50, 0.51), 0, 0, 10, pull_down=True) == (0.50, None)


def test_controller_routes_the_maker_by_name():
    key = OrderController.registry_key_for_strategy_name("btc_updown_maker_15m")
    assert key == OrderController.UPDOWN_MAKER_KEY
    assert OrderController.registry_key_for_strategy_name("btc_crypto_updown_5m") == OrderController.CRYPTO_UPDOWN_KEY


def _setup(live=False, minutes=15):
    start = 1_700_000_100
    end = start + 60 * minutes
    books = OrderBookState()
    executor = OrderExecutionService()
    executor.set_order_books(books)
    booked = []

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append((order_id, response))
        return {"success": True}

    executor._handle_successful_execution = handle_success
    executor.future_orders_service = SimpleNamespace(
        claim_paper_order=lambda order_id, require_unexpired=True: {"id": order_id},
        stop_loss_view=lambda strat_id: None,           # no bot row: no stop loss
    )
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": f"btc_updown_maker_{minutes}m", "order_size_usdc": 5.0, "live_trading": live,
                "market_slug": "btc-updown-15m-x", "expires_at": datetime.fromtimestamp(end, timezone.utc)}

    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [row("u1", "up", "UP")], "DN": [row("d1", "down", "DN")]}},
        websocket_service=SimpleNamespace(order_books=books),
        resting_order_executor=executor,
        _as_utc=lambda dt: dt,
    )
    return UpDownMakerStrategy(monitor), books, executor, booked, start, end


async def _turn(strat, now):
    await strat.on_clock(now)
    await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])


def test_paper_window_end_to_end():
    """Quote both sides, fill Up, stop adding Up, complete the pair with Down, book both rows at the stop."""
    strat, books, executor, booked, start, end = _setup()

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 5)                       # before the open delay: nothing
        window = strat._windows[("s1", "c")]
        assert window.placements == [] and window.stop == end - 300
        await _turn(strat, start + 30)
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.50, "D": 0.49}
        assert window.clip == 9.9
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.49, "size": 20})   # through Up
        await _turn(strat, start + 31)
        assert set(window.resting) == {"D"} and window.filled("U") == 9.9
        executor.record_market_trade({"asset_id": "UP", "side": "BUY", "price": 0.52, "size": 20})    # through Down
        await _turn(strat, start + 32)
        assert window.filled("D") == 9.9 and {t: p.price for t, p in window.resting.items()} == {"U": 0.50, "D": 0.49}
        await _turn(strat, end - 300)
        assert window.done and window.resting == {}

    asyncio.run(run())
    assert sorted(oid for oid, _ in booked) == ["d1", "u1"]
    by_id = dict(booked)
    rebate = 9.9 * 0.2 * 0.07 * 0.5 * 0.5
    assert abs(float(by_id["u1"]["makingAmount"]) - (9.9 * 0.50 - rebate)) < 1e-6
    assert by_id["u1"]["takingAmount"] == "9.900000"


def test_binance_move_pulls_the_resting_side():
    strat, books, executor, booked, start, end = _setup()

    def spot(t, price):
        strat.record_crypto_price({"stream": "spot", "symbol": "btcusdt", "value": price,
                                   "received_timestamp": int(t * 1000)})

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        spot(start + 27, 60000.0)
        spot(start + 29.5, 60000.0)
        await _turn(strat, start + 30)
        window = strat._windows[("s1", "c")]
        assert set(window.resting) == {"U", "D"}
        spot(start + 30.4, 60000.0 * (1 + 4e-4))            # +4 bp in under 2 s
        await _turn(strat, start + 30.5)
        assert set(window.resting) == {"U"}
        await _turn(strat, start + 34)                      # still cooling off
        assert set(window.resting) == {"U"}
        spot(start + 35.8, 60000.0 * (1 + 4e-4))
        await _turn(strat, start + 36)
        assert set(window.resting) == {"U", "D"}

    asyncio.run(run())


def test_live_rows_are_skipped():
    strat, books, executor, booked, start, end = _setup(live=True)

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 30)

    asyncio.run(run())
    window = strat._windows[("s1", "c")]
    assert window.done and window.placements == [] and booked == []
