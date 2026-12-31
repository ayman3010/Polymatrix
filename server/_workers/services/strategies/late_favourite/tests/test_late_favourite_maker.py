import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.paper_resting_orders import PaperRestingOrders  # noqa: E402
from _workers.services.strategies.late_favourite import rule  # noqa: E402
from _workers.services.strategies.late_favourite.twap_lock import ChainBuffer, z_at  # noqa: E402
from _workers.services.strategies.late_favourite_maker_strategy import LateFavouriteMakerStrategy  # noqa: E402
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402


def _book(asset, bid, ask, bid_size=300.0, ask_size=50.0):
    return {"event_type": "book", "asset_id": asset, "bids": [{"price": str(bid), "size": str(bid_size)}],
            "asks": [{"price": str(ask), "size": str(ask_size)}]}


def test_candidate_picks_favourite_and_gates_on_lock():
    c = rule.candidate(10, 0.980, 0.981, 4.0)
    assert (c.tok, c.touch, c.price, c.passes) == ("U", 980, 980, True)
    assert not rule.candidate(10, 0.980, 0.981, 3.4).passes          # lock too weak
    assert not rule.candidate(10, 0.996, 0.997, 9.0).passes          # touch 996 is outside [970, 996)
    d = rule.candidate(10, 0.024, 0.025, -5.0)                       # Down bid = 1 - Up ask = 0.975
    assert (d.tok, d.touch, d.passes) == ("D", 975, True)
    assert rule.candidate(10, None, 0.5, 5.0) is None
    assert not rule.candidate(10, 0.980, 0.981, float("nan")).passes


def test_step_repegs_up_and_holds_when_touch_falls():
    rest = rule.Resting("U", 980)
    assert rule.step(rest, rule.candidate(9, 0.981, 0.982, 5.0), 0, 5) == (True, rule.Resting("U", 981))
    assert rule.step(rest, rule.candidate(9, 0.979, 0.980, 5.0), 0, 5) == (False, None)
    assert rule.step(rest, rule.candidate(9, 0.980, 0.981, 1.0), 0, 5) == (True, None)
    assert rule.step(None, rule.candidate(9, 0.980, 0.981, 5.0), 5, 5) == (False, None)


def test_z_is_strongly_positive_when_spot_runs_away_above_the_strike():
    buf = ChainBuffer()
    start, end = 1_700_000_100, 1_700_000_400
    price = 60000.0
    for s in range(start - 1200, end - 30):
        price += 1.0
        buf.add_spot(s, price, s + 1.0)
    buf.add_twap(start, buf.snapshot().own_twap(start), start + 1.5)
    z, _, src = z_at(buf.snapshot(), start, end, 10)
    assert src == "official" and z > 3.5


def test_order_books_mirror_the_paired_token():
    books = OrderBookState()
    books.link_pair("UP", "DN")
    books.apply(_book("UP", 0.97, 0.98, bid_size=100, ask_size=40))
    books.apply({"event_type": "price_change", "price_changes": [
        {"asset_id": "UP", "price": "0.975", "size": "20", "side": "BUY"}]})
    assert books.top("UP") == (0.975, 0.98)
    assert books.top("DN") == (0.02, 0.025)
    assert books.bid_depth("UP", 0.97) == 100 and books.bid_depth("DN", 0.02) == 40
    assert books.bid_depth("XX", 0.5) is None
    trade = books.apply({"event_type": "last_trade_price", "asset_id": "UP", "side": "SELL", "price": "0.97",
                         "size": "3"})
    assert trade == {"asset_id": "UP", "side": "SELL", "price": 0.97, "size": 3.0}


def test_paper_resting_orders_wait_for_the_queue_ahead():
    books = OrderBookState()
    books.link_pair("UP", "DN")
    books.apply(_book("UP", 0.98, 0.99, bid_size=100))
    paper = PaperRestingOrders(books)
    paper.place("o", "UP", 0.98, 5)
    paper.on_trade({"asset_id": "UP", "side": "SELL", "price": 0.98, "size": 90})
    assert paper.matched("o") == 0
    paper.on_trade({"asset_id": "DN", "side": "BUY", "price": 0.02, "size": 12})   # mirrored seller at 0.98
    assert paper.matched("o") == 2
    paper.on_trade({"asset_id": "UP", "side": "SELL", "price": 0.97, "size": 1})   # through our price: capped at 1
    assert paper.matched("o") == 3
    paper.on_trade({"asset_id": "UP", "side": "SELL", "price": 0.97, "size": 4})
    assert paper.cancel("o") == 5 and paper.matched("o") == 0


def test_paper_window_end_to_end():
    """One window on the monitor's clock: quote the locked favourite, re-peg up, fill, book it at k = 3."""
    start = 1_700_000_100
    end = start + 300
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

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": "btc_late_favourite_maker_5m", "order_size_usdc": 5.0, "live_trading": False,
                "market_slug": "btc-updown-5m-x", "expires_at": datetime.fromtimestamp(end, timezone.utc)}

    up, down = row("u1", "up", "UP"), row("d1", "down", "DN")
    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [up], "DN": [down]}},
        websocket_service=SimpleNamespace(order_books=books),
        resting_order_executor=executor,
        _as_utc=lambda dt: dt,
    )
    strat = LateFavouriteMakerStrategy(monitor)
    price = 60000.0
    for s in range(start - 1200, end - 30):
        price += 1.0
        strat.record_crypto_price({"stream": "chainlink_spot", "symbol": "btcusdt", "timestamp": s * 1000,
                                   "value": price, "received_timestamp": (s + 1) * 1000})
    twap = strat._chains["btc"].snapshot().own_twap(start)
    strat.record_crypto_price({"stream": "chainlink_twap", "window_seconds": 60, "symbol": "btcusdt",
                               "timestamp": start * 1000, "value": twap, "received_timestamp": start * 1000 + 1500})

    async def run():
        for k in list(rule.TICKS) + [rule.CANCEL_K]:
            bid = 0.980 if k > 8 else 0.983
            books.apply(_book("UP", bid, round(bid + 0.001, 3)))
            await strat.on_clock(end - k + 0.01)
            await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])
            if k == 6:   # a seller through our re-pegged bid
                executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.982, "size": 10})

    asyncio.run(run())
    window = strat._windows[("s1", "c")]
    assert window.done and window.clip == 5.10
    assert [(p.price, p.filled) for p in window.placements] == [(0.98, 0.0), (0.983, 5.10)]
    assert [oid for oid, _ in booked] == ["u1"]
    response = booked[0][1]
    assert response["orderID"].startswith("paper-u1-") and response["takingAmount"] == "5.100000"
    assert abs(response["fillPrice"] - 0.983) < 1e-12


def test_live_resting_order_is_post_only_gtd_at_a_fresh_tick():
    executor = OrderExecutionService()
    executor._tick_size_cache["UP"] = 0.01          # cached before the price reached 0.96+
    calls = {}

    class FakeClient:
        def tick_size(self, token_id):
            return 0.001

        def place_post_only_buy(self, *, asset_id, price, size, expiration):
            calls.update(asset_id=asset_id, price=price, size=size, expiration=expiration)
            return {"success": True, "orderID": "0xabc"}

        def cancel_order(self, order_id):
            calls["cancelled"] = order_id

        def get_order(self, order_id):
            return {"size_matched": "2.5"}

    async def client(user_id):
        return FakeClient()

    executor._get_authenticated_client = client
    end = datetime.fromtimestamp(int(time.time()) + 3600, timezone.utc)
    order = {"id": "u1", "token_id": "UP", "user_id": "x", "live_trading": True, "expires_at": end}

    async def run():
        key = await executor.place_resting_order(order, 0.983, 5.1)
        return key, await executor.cancel_resting_order(order, key)

    key, matched = asyncio.run(run())
    assert (key, matched, calls["cancelled"]) == ("0xabc", 2.5, "0xabc")
    # 0.983 is off the cached 0.01 grid, so the tick is read again (0.001) and the price kept.
    assert calls["asset_id"] == "UP" and calls["price"] == 0.983 and calls["size"] == 5.1
    assert calls["expiration"] == int(end.timestamp()) + executor.RESTING_ORDER_EXPIRY_GRACE_SECONDS


def test_top_of_book_prefers_the_quote_feed_and_mirrors_down():
    books = OrderBookState()
    books.link_pair("UP", "DN")
    books.apply(_book("UP", 0.99, 0.995))
    monitor = SimpleNamespace(active_orders={}, websocket_service=SimpleNamespace(order_books=books))
    strat = LateFavouriteMakerStrategy(monitor)
    assert strat._top("UP", "DN") == (0.99, 0.995)                        # book fallback
    strat.record_price_update({}, {"asset_id": "DN", "best_bid": 0.005, "best_ask": 0.01}, 0.0)
    assert strat._top("UP", "DN") == (0.99, 0.995)                        # Down quote mirrored
    strat.record_price_update({}, {"asset_id": "UP", "best_bid": 0.98, "best_ask": 0.999}, 0.0)
    assert strat._top("UP", "DN") == (0.98, 0.999)


def _starting_monitor(started_in_db):
    """A monitor with the real start queue; the database marks the ids in `started_in_db` and records each write."""
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService

    monitor = object.__new__(OrderBookMonitorService)
    monitor.active_orders = {}
    monitor.websocket_service = SimpleNamespace(order_books=OrderBookState())
    monitor._as_utc = lambda dt: dt
    monitor._loaded_orders_count = 2
    monitor._start_queue, monitor._starting, monitor._start_task = {}, set(), None
    monitor.writes = []

    def write(rows):
        monitor.writes.append(rows)
        return {oid for oid, _ in rows if oid in started_in_db}

    monitor._mark_orders_started = write
    return monitor


def _loaded(order_id, token):
    return {"id": order_id, "token_id": token, "side": "BUY", "status": "loaded", "monitor_interval": 60,
            "expires_at": datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + 30, timezone.utc)}


def test_loaded_row_starts_when_the_side_has_no_ask():
    monitor = _starting_monitor({"u1"})
    strat = LateFavouriteMakerStrategy(monitor)
    order = _loaded("u1", "UP")

    async def run():
        await strat.promote_loaded_order(order, {"asset_id": "UP", "best_bid": 0.99, "best_ask": 1.0})
        await monitor._start_task

    asyncio.run(run())
    assert monitor.writes == [[("u1", None)]] and order["status"] == "started" and monitor._loaded_orders_count == 1


def test_rows_of_one_pass_start_in_one_write_off_the_loop():
    monitor = _starting_monitor({"a"})               # "b" is no longer loaded in the database
    strat = LateFavouriteMakerStrategy(monitor)
    a, b = _loaded("a", "UP"), _loaded("b", "UP")
    prices = {"asset_id": "UP", "best_bid": 0.4, "best_ask": 0.42}

    async def run():
        for order in (a, b, a):                       # a again: already queued, not written twice
            await strat.promote_loaded_order(order, prices)
        assert a["status"] == "loaded" and monitor.writes == []    # nothing written on the loop
        await monitor._start_task

    asyncio.run(run())
    assert monitor.writes == [[("a", 0.42), ("b", 0.42)]]
    assert (a["status"], b["status"]) == ("started", "loaded") and a["current_price_snapshot"] == 0.42
    assert monitor._loaded_orders_count == 1 and monitor._starting == set()
