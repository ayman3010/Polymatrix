"""The order event log writes one JSON line per order step, paper and live, without changing fills."""
import asyncio
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import order_event_log as log_module  # noqa: E402
from _workers.services.execution.order_event_log import OrderEventLog  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.paper_resting_orders import PaperRestingOrders  # noqa: E402


def _rows(directory):
    rows = []
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), encoding="utf-8") as fh:
            rows.extend(json.loads(line) for line in fh if line.strip())
    return rows


def test_emit_writes_one_line_per_event(tmp_path):
    log = OrderEventLog(str(tmp_path))
    log.emit("place", "paper", order_id="o1", price=0.4, ignored=None)
    log.emit("cancel", "paper", order_id="o1", filled=0.0)
    log.flush()
    rows = _rows(tmp_path)
    assert [r["event"] for r in rows] == ["place", "cancel"]
    assert rows[0]["mode"] == "paper" and rows[0]["price"] == 0.4
    assert "ignored" not in rows[0]
    assert rows[0]["ts_us"] <= rows[1]["ts_us"]


def test_paper_resting_events_do_not_change_fills():
    events = []
    plain, logged = PaperRestingOrders(), PaperRestingOrders(on_event=lambda e, k, o, **f: events.append((e, f)))
    for book in (plain, logged):
        book.order_books.bid_depth = lambda token_id, price: 10.0
        book.place("paper-o1-1", "T", 0.40, 5.0)
    trades = [
        {"asset_id": "T", "side": "SELL", "price": "0.40", "size": "4"},   # queue 10 -> 6
        {"asset_id": "T", "side": "SELL", "price": "0.41", "size": "50"},  # above our price: nothing
        {"asset_id": "T", "side": "SELL", "price": "0.40", "size": "8"},   # queue 6 -> 0, fill 2
        {"asset_id": "T", "side": "SELL", "price": "0.39", "size": "3"},   # trade-through: fill to 5 (capped by the print)
    ]
    for trade in trades:
        plain.on_trade(trade)
        logged.on_trade(trade)
    assert plain.matched("paper-o1-1") == logged.matched("paper-o1-1") == 5.0
    assert [e for e, _ in events] == ["queue", "fill", "fill"]
    assert events[0][1]["ahead_before"] == 10.0
    assert events[1][1]["shares"] == 2.0 and not events[1][1]["through"]
    assert events[2][1]["shares"] == 3.0 and events[2][1]["through"]


def test_a_failing_callback_never_stops_a_fill():
    def boom(*args, **kwargs):
        raise RuntimeError("log down")

    book = PaperRestingOrders(on_event=boom)
    book.order_books.bid_depth = lambda token_id, price: 0.0
    book.place("paper-o1-1", "T", 0.40, 5.0)
    book.on_trade({"asset_id": "T", "side": "SELL", "price": "0.40", "size": "5"})
    assert book.matched("paper-o1-1") == 5.0


def test_paper_order_steps_reach_the_log(tmp_path, monkeypatch):
    log = OrderEventLog(str(tmp_path))
    monkeypatch.setattr(log_module, "order_event_log", log)
    import _workers.services.execution.order_execution_service as service_module
    monkeypatch.setattr(service_module, "order_event_log", log)

    executor = OrderExecutionService()

    async def handle_success(order_id, order, response, active_orders=None):
        return {"success": True}

    async def top(token_id, side, price_data):
        return 0.39, 0.40, None

    async def depth(token_id, side):
        return [(0.40, 100.0)]

    executor._handle_successful_execution = handle_success
    executor._paper_top_of_book = top
    executor._paper_depth_levels = depth
    executor._compute_market_price_cap = lambda **kw: 0.99
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)
    order = {"id": "o-1", "side": "BUY", "token_id": "T", "order_size_usdc": 5.0, "condition_id": "c",
             "expires_at": datetime.now(timezone.utc) + timedelta(minutes=5)}
    asyncio.run(executor._fill_claimed_paper_order("o-1", order, None, None))

    executor._paper_resting.order_books.bid_depth = lambda token_id, price: None
    executor._order_is_paper = lambda order: asyncio.sleep(0, result=True)
    key = asyncio.run(executor.place_resting_order(order, 0.40, 5.0))
    asyncio.run(executor.cancel_resting_order(order, key))
    log.flush()

    rows = _rows(tmp_path)
    assert [r["event"] for r in rows] == ["fill", "place", "cancel"]
    fill, place, cancel = rows
    assert fill["liquidity"] == "taker" and math.isclose(fill["price"], 0.40) and fill["order_id"] == "o-1"
    assert place["key"] == key and place["order_id"] == "o-1"
    assert "queue_ahead" not in place  # unknown depth (infinite) is logged as missing, not as Infinity
    assert cancel["filled"] == 0.0


def test_fills_get_markouts_from_the_book(tmp_path, monkeypatch):
    log = OrderEventLog(str(tmp_path))
    import _workers.services.execution.order_execution_service as service_module
    monkeypatch.setattr(service_module, "order_event_log", log)
    executor = OrderExecutionService()
    executor.MARKOUT_HORIZONS_S = (0.01, 0.02)
    tops = iter([(0.38, 0.40), (0.30, 0.32), (0.36, 0.38)])  # at the fill, then at each horizon

    class Books:
        def top(self, token_id):
            return next(tops)

    executor._order_books = Books()

    async def run():
        executor._log_order_event("fill", {"id": "o-1", "token_id": "T", "side": "BUY"}, "paper",
                                  liquidity="maker", price=0.39)
        await asyncio.gather(*executor._markout_tasks)

    asyncio.run(run())
    log.flush()
    fill, m1, m2 = _rows(tmp_path)
    assert fill["event"] == "fill" and m1["event"] == m2["event"] == "markout"
    assert (m1["horizon_s"], m2["horizon_s"]) == (0.01, 0.02)
    assert math.isclose(m1["markout_c"], -8.0) and math.isclose(m2["markout_c"], -2.0)
    assert m1["order_id"] == "o-1" and m1["liquidity"] == "maker" and m1["fill_price"] == 0.39


def test_live_fill_price_is_usdc_over_shares():
    executor = OrderExecutionService()
    assert math.isclose(executor._live_fill_price("BUY", {"makingAmount": "2", "takingAmount": "5"}), 0.4)
    assert math.isclose(executor._live_fill_price("SELL", {"makingAmount": "5", "takingAmount": "2"}), 0.4)
    assert executor._live_fill_price("BUY", {}) is None


def test_live_cancel_logs_its_send_and_answer_times_and_status(tmp_path, monkeypatch):
    """The live maker probe measures the cancel's trip to the exchange: send and answer µs, ms and the status."""
    log = OrderEventLog(str(tmp_path))
    import _workers.services.execution.order_execution_service as service_module
    monkeypatch.setattr(service_module, "order_event_log", log)
    executor = OrderExecutionService()
    answers = iter([{"canceled": ["K1"], "not_canceled": {}}, {"canceled": [], "not_canceled": {"K2": "matched"}}])

    class Client:
        def cancel_order(self, key):
            return next(answers)

        def get_order(self, key):
            return {"size_matched": "0", "price": "0.40"}

    async def client(user_id):
        return Client()

    executor._get_authenticated_client = client
    order = {"id": "o-1", "side": "BUY", "token_id": "T", "strat_id": "s1", "user_id": "u"}
    asyncio.run(executor.cancel_resting_order(order, "K1"))
    asyncio.run(executor.cancel_resting_order(order, "K2"))
    log.flush()
    first, second = [r for r in _rows(tmp_path) if r["event"] == "cancel"]
    assert first["mode"] == "live" and first["status"] == "canceled" and first["key"] == "K1"
    assert first["cancel_send_us"] <= first["cancel_recv_us"] and first["cancel_ms"] >= 0
    assert second["status"] == "not_canceled"


def test_a_failed_matched_read_keeps_the_last_matched_size_and_the_sdk_cancel_answer_is_read():
    """A live fill seen once is never set back to 0 by a read error; the SDK's CancelOrdersResponse is parsed."""
    executor = OrderExecutionService()
    reads = iter([{"size_matched": "3", "price": "0.40"}, RuntimeError("timeout"), {"size_matched": "0"}, {}])

    class Client:
        def get_order(self, key):
            value = next(reads)
            if isinstance(value, Exception):
                raise value
            return value

    async def client(user_id):
        return Client()

    executor._get_authenticated_client = client
    order = {"id": "o-1", "token_id": "T", "user_id": "u"}
    assert asyncio.run(executor.resting_order_matched(order, "K")) == 3.0
    assert asyncio.run(executor.resting_order_matched(order, "K")) == 3.0
    assert asyncio.run(executor.resting_order_matched(order, "K")) == 3.0      # a stale lower read
    assert executor.matched_read_ok("K")
    assert asyncio.run(executor.resting_order_matched(order, "K")) == 3.0      # an empty record
    assert not executor.matched_read_ok("K")
    from polymarket.models.clob.cancel import CancelOrdersResponse
    answer = CancelOrdersResponse(canceled=["K"], not_canceled={})
    assert OrderExecutionService._cancel_status(answer, "K") == "canceled"
    answer = CancelOrdersResponse(canceled=[], not_canceled={"K": "order matched"})
    assert OrderExecutionService._cancel_status(answer, "K") == "not_canceled"
    assert executor.cancel_confirmed("paper-x") and not executor.cancel_confirmed("K")
