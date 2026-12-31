"""Order-path fixes (2026-11-18): live cancels on their own threads with the queue time in cancel_ms, one batch cancel
per account when a bot stops, the user-WebSocket cancel confirm with the fill identity rules, and the bounded
execution queue of book-triggered orders (the market-data consumer never awaits an order)."""
import asyncio
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import fill_latency_stream as fls  # noqa: E402
from _workers.services.execution import order_execution_service as oes  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402


def _bid(oid="o1", strat="s1", user="u1"):
    return {"id": oid, "side": "BUY", "token_id": "T", "strat_id": strat, "user_id": user, "condition_id": "c1"}


class _Client:
    """Cancels answer from `answers` (default: canceled); `batch` answers cancel_orders (or raises an exception)."""

    def __init__(self, answers=None, batch=None, records=None, cancel_wait=0.0):
        self.answers, self.batch, self.records = answers or {}, batch, records or {}
        self.cancels, self.batches, self.reads = [], [], []
        self.cancel_wait = cancel_wait

    def cancel_order(self, key):
        self.cancels.append(key)
        time.sleep(self.cancel_wait)
        return self.answers.get(key, {"canceled": [key], "not_canceled": {}})

    def cancel_orders(self, keys):
        self.batches.append(list(keys))
        if isinstance(self.batch, BaseException):
            raise self.batch
        return self.batch if self.batch is not None else {"canceled": list(keys), "not_canceled": {}}

    def get_order(self, key):
        self.reads.append(key)
        return self.records.get(key, {"status": "CANCELED", "size_matched": "0", "price": "0.4"})


def _executor(client, events=None):
    executor = OrderExecutionService()

    async def get_client(user_id):
        return client

    executor._get_authenticated_client = get_client
    if events is not None:
        executor._log_order_event = lambda event, order, mode, **f: events.append((event, f))
    return executor


@pytest.fixture(autouse=True)
def no_stream(monkeypatch):
    """Each test gets its own stream (the module singleton keeps no state between tests)."""
    stream = fls.FillLatencyStream()
    monkeypatch.setattr(oes, "fill_latency_stream", stream)
    monkeypatch.setattr(OrderExecutionService, "STOP_CANCEL_RETRY_S", 0.0)
    return stream


# --- 1. cancels ------------------------------------------------------------------------------------------------------

def test_a_cancel_does_not_queue_behind_live_io_reads_and_logs_its_queue_time():
    """All 4 live-io threads are held by slow reads (keep-warm pings, fill reads): the cancel still goes at once on
    its own thread. cancel_ms counts from the request (queue time in it), cancel_http_ms is the request alone."""
    events = []
    client = _Client()
    executor = _executor(client, events)
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        blockers = [loop.run_in_executor(executor._live_io_executor, release.wait, 5.0)
                    for _ in range(executor.LIVE_IO_THREADS * 2)]
        started = time.perf_counter()
        task = asyncio.ensure_future(executor.cancel_resting_order(_bid(), "K1"))
        # The cancel request itself went out while the live-io threads are all busy.
        for _ in range(200):
            if client.cancels:
                break
            await asyncio.sleep(0.005)
        sent_after = time.perf_counter() - started
        release.set()
        await task
        await asyncio.gather(*blockers)
        return sent_after

    sent_after = asyncio.run(run())
    assert client.cancels == ["K1"] and sent_after < 0.5
    cancel = [f for e, f in events if e == "cancel"][0]
    assert cancel["status"] == "canceled"
    assert cancel["cancel_queue_ms"] < 200
    assert cancel["cancel_ms"] >= cancel["cancel_http_ms"] >= 0
    assert cancel["cancel_ms"] == pytest.approx(cancel["cancel_queue_ms"] + cancel["cancel_http_ms"], abs=0.01)


def test_the_cancel_queue_time_counts_the_wait_for_a_cancel_thread(monkeypatch):
    events = []
    client = _Client(cancel_wait=0.15)
    executor = _executor(client, events)
    executor._cancel_executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)

    async def run():
        await asyncio.gather(executor.cancel_resting_order(_bid(), "K1"), executor.cancel_resting_order(_bid(), "K2"))

    asyncio.run(run())
    lines = sorted((f for e, f in events if e == "cancel"), key=lambda f: f["cancel_queue_ms"])
    assert lines[0]["cancel_queue_ms"] < 50 and lines[1]["cancel_queue_ms"] >= 100      # waited for the first one
    assert lines[1]["cancel_ms"] >= 250


def test_a_stop_cancels_all_bids_in_one_batch_per_account_and_retries_the_ones_not_cancelled():
    """3 bids of one account and 1 of another: one batch request per account. The exchange cancels 2 and refuses
    1 (still LIVE): only that one is cancelled again on its own, until it is off the book."""
    client = _Client(batch={"canceled": ["A", "B"], "not_canceled": {"C": "busy"}},
                     records={"C": {"status": "LIVE", "size_matched": "0", "price": "0.4"}})
    executor = _executor(client)
    bids = {"A": _bid("oa"), "B": _bid("ob"), "C": _bid("oc"), "X": _bid("ox", user="u2")}
    asyncio.run(executor._cancel_bids_of_stopped_bot("s1", bids))
    assert sorted(map(sorted, client.batches)) == [["A", "B", "C"], ["X"]]
    assert client.cancels == ["C"]                       # the one the batch did not confirm, on its own
    for key in "ABCX":
        assert executor.cancel_confirmed(key)


def test_a_failed_batch_request_falls_back_to_single_cancels():
    client = _Client(batch=RuntimeError("502"))
    executor = _executor(client)
    bids = {"A": _bid("oa"), "B": _bid("ob")}
    statuses = asyncio.run(executor.cancel_bids_batch(bids, reason="stop"))
    assert client.batches == [["A", "B"]] and sorted(client.cancels) == ["A", "B"]
    assert statuses == {"A": "canceled", "B": "canceled"}


def test_a_paused_bot_has_its_live_bids_cancelled_once_per_pause():
    client = _Client()
    executor = _executor(client)

    async def run():
        executor._live_resting["s1"] = {"A": (_bid("oa"), 0.0), "B": (_bid("ob"), 0.0)}
        executor._sweep_paused_bot("s1", "paused")
        executor._sweep_paused_bot("s1", "paused")       # the gate sees the pause again: no second sweep
        await asyncio.gather(*list(executor._background_tasks))

    asyncio.run(run())
    assert client.batches == [["A", "B"]] and client.cancels == []
    assert executor._live_resting["s1"] == {}


# --- 2. the user-WebSocket cancel confirm -----------------------------------------------------------------------------

def _live_stream(stream, user="u1", connected_ago=10.0):
    now = time.perf_counter()
    account = fls._Account(user_id=user, url="wss://x", auth={})
    account.state, account.connected_at, account.last_pong = "user_event_seen", now - connected_ago, now
    stream._accounts[user] = account
    return account


def _order_event(key, kind="CANCELLATION", matched="0"):
    return {"event_type": "order", "id": key, "type": kind, "size_matched": matched, "original_size": "5"}


def _trade(key, trade_id, status, size="2"):
    return {"event_type": "trade", "id": trade_id, "status": status, "side": "SELL", "asset_id": "T",
            "taker_order_id": "0xother", "price": "0.4", "size": size,
            "maker_orders": [{"order_id": key, "matched_amount": size, "price": "0.4", "asset_id": "T"}]}


def _feed(stream, account, *events):
    for event in events:
        stream._observe(account, event, time.perf_counter(), time.time_ns() // 1000)


def test_the_stream_gives_the_final_matched_size_of_a_cancelled_bid(no_stream):
    account = _live_stream(no_stream)
    no_stream.note_resting("u1", "0xK", time.perf_counter() - 1.0)
    assert no_stream.resting_final("u1", "0xK") == (None, "open")
    _feed(no_stream, account, _order_event("0xK"))
    assert no_stream.resting_final("u1", "0xK") == (0.0, "ws")


def test_a_repeated_trade_event_is_one_fill_and_a_failed_one_sends_the_read_to_rest(no_stream):
    """MATCHED, MINED, CONFIRMED and a reconnect replay of the same trade: one fill of 2 shares (key trade id, our
    order id); the size is the order's cumulative size_matched, never a sum. A FAILED trade: the stream says no."""
    account = _live_stream(no_stream)
    no_stream.note_resting("u1", "0xK", time.perf_counter() - 1.0)
    _feed(no_stream, account, _trade("0xK", "t1", "MATCHED"), _order_event("0xK", "UPDATE", "2"),
          _trade("0xK", "t1", "MINED"), _trade("0xK", "t1", "MATCHED"), _trade("0xK", "t1", "CONFIRMED"),
          _order_event("0xK", "CANCELLATION", "2"), _trade("0xK", "t1", "CONFIRMED"))
    assert no_stream.resting_final("u1", "0xK") == (2.0, "ws")
    assert len(no_stream._legs_of(account, "0xk")) == 1
    no_stream.note_resting("u1", "0xF", time.perf_counter() - 1.0)
    _feed(no_stream, account, _trade("0xF", "t2", "MATCHED"), _trade("0xF", "t2", "FAILED"),
          _order_event("0xF", "CANCELLATION", "2"))
    assert no_stream.resting_final("u1", "0xF") == (None, "failed_fill")


def test_a_trade_not_seen_yet_is_ambiguous_and_an_event_before_the_post_answer_counts(no_stream):
    account = _live_stream(no_stream)
    _feed(no_stream, account, _order_event("0xE", "CANCELLATION", "1"))      # comes before note_resting
    no_stream.note_resting("u1", "0xE", time.perf_counter() - 1.0)
    assert no_stream.resting_final("u1", "0xE") == (None, "ambiguous")     # 1 share matched, no trade leg yet
    _feed(no_stream, account, _trade("0xE", "t3", "MATCHED", size="1"))
    assert no_stream.resting_final("u1", "0xE") == (1.0, "ws")


def test_a_gap_or_a_stale_socket_sends_the_read_to_rest(no_stream):
    account = _live_stream(no_stream, connected_ago=0.5)
    no_stream.note_resting("u1", "0xG", time.perf_counter() - 5.0)        # posted before the last reconnect
    _feed(no_stream, account, _order_event("0xG"))
    assert no_stream.resting_final("u1", "0xG") == (None, "gap")
    account.connected_at = time.perf_counter() - 60.0
    account.last_pong = time.perf_counter() - 31.0                          # no PONG within 30 s
    assert no_stream.resting_final("u1", "0xG") == (None, "stale")
    account.last_pong = time.perf_counter()
    assert no_stream.resting_final("u1", "0xG") == (0.0, "ws")
    assert no_stream.resting_final("u1", "0xUNKNOWN") == (None, "not_noted")


def test_a_ws_confirmed_cancel_needs_no_rest_read_and_frees_the_side(no_stream):
    events = []
    client = _Client()
    executor = _executor(client, events)
    account = _live_stream(no_stream)

    async def run():
        no_stream.note_resting("u1", "0xK", time.perf_counter() - 1.0)
        # The CANCELLATION event comes 30 ms after the cancel answer: the executor waits for it.
        asyncio.get_running_loop().call_later(0.03, _feed, no_stream, account, _order_event("0xK"))
        return await executor.cancel_resting_order(_bid(), "0xK")

    matched = asyncio.run(run())
    assert matched == 0.0 and client.reads == []
    assert executor.cancel_confirmed("0xK") and executor.cancel_final("0xK")
    confirm = [f for e, f in events if e == "cancel_confirm"][0]
    assert confirm["source"] == "ws" and confirm["wait_ms"] < executor.WS_CANCEL_CONFIRM_S * 1000


def test_with_a_stream_gap_the_cancel_falls_back_to_the_rest_read(no_stream):
    events = []
    client = _Client()
    executor = _executor(client, events)
    _live_stream(no_stream, connected_ago=0.1)

    async def run():
        no_stream.note_resting("u1", "0xK", time.perf_counter() - 1.0)     # posted before the reconnect
        started = time.perf_counter()
        matched = await executor.cancel_resting_order(_bid(), "0xK")
        return matched, time.perf_counter() - started

    matched, took = asyncio.run(run())
    assert matched == 0.0 and client.reads == ["0xK"] and took < 0.2       # no wait on a stream that has a gap
    assert executor.cancel_confirmed("0xK") and not executor.cancel_final("0xK")
    assert [f["reason"] for e, f in events if e == "cancel_confirm"] == ["gap"]


def test_no_cancel_event_in_time_falls_back_to_rest(no_stream, monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "WS_CANCEL_CONFIRM_S", 0.05)
    client = _Client(records={"0xK": {"status": "CANCELED", "size_matched": "3", "price": "0.4"}})
    executor = _executor(client)
    _live_stream(no_stream)

    async def run():
        no_stream.note_resting("u1", "0xK", time.perf_counter() - 1.0)
        return await executor.cancel_resting_order(_bid(), "0xK")

    assert asyncio.run(run()) == 3.0 and client.reads == ["0xK"] and not executor.cancel_final("0xK")


# --- 3. the bounded execution queue of book-triggered orders ---------------------------------------------------------

def _monitor(callback):
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService
    monitor = OrderBookMonitorService.__new__(OrderBookMonitorService)
    monitor._orders_in_flight = set()
    monitor._v2_initial_reservations = set()
    monitor._exec_queue = None
    monitor._exec_workers = []
    monitor.exec_dropped = 0
    monitor.order_execution_callback = callback
    monitor._remove_order_from_index = lambda order_id, order: None
    return monitor


def test_a_slow_order_does_not_delay_the_update_of_another_market():
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService
    sent = []

    async def callback(order_id, order, price_data):
        sent.append(order_id)
        await asyncio.sleep(0.5)            # the exchange hold of a slow order

    monitor = _monitor(callback)

    async def run():
        started = time.perf_counter()
        monitor._dispatch_triggered("cA", {"id": "a1"}, 0.5, {})
        dispatched = time.perf_counter() - started
        await asyncio.sleep(0.01)
        # Market B's update is handled while a1 is still on its way.
        b_started = time.perf_counter()
        monitor._dispatch_triggered("cB", {"id": "b1"}, 0.5, {})
        b_took = time.perf_counter() - b_started
        await asyncio.sleep(0.01)
        in_flight = set(monitor._orders_in_flight)
        await monitor._exec_queue.join()
        await monitor._stop_exec_workers()
        return dispatched, b_took, in_flight

    dispatched, b_took, in_flight = asyncio.run(run())
    assert dispatched < 0.05 and b_took < 0.05
    assert sent == ["a1", "b1"] and in_flight == {"a1", "b1"}
    assert OrderBookMonitorService.EXECUTION_WORKERS >= 2


def test_a_full_queue_drops_the_trigger_and_never_posts_an_order_twice(monkeypatch):
    """A queue of 2 and one busy worker: the triggers that find the queue full are dropped and released; an order
    reserved (queued or on its way) is never queued again, so no order is posted twice at one time, and each order is
    posted exactly once per trigger that got a place."""
    from collections import Counter
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService
    monkeypatch.setattr(OrderBookMonitorService, "EXECUTION_QUEUE_MAX", 2)
    monkeypatch.setattr(OrderBookMonitorService, "EXECUTION_WORKERS", 1)
    sent, active, overlaps = [], set(), []

    async def run():
        release = asyncio.Event()

        async def callback(order_id, order, price_data):
            if order_id in active:
                overlaps.append(order_id)
            active.add(order_id)
            sent.append(order_id)
            await release.wait()
            active.discard(order_id)

        monitor = _monitor(callback)
        accepted = Counter()
        for _ in range(3):                  # the same 4 orders trigger on 3 updates while the worker is busy
            for oid in ("o1", "o2", "o3", "o4"):
                accepted[oid] += monitor._dispatch_triggered("c", {"id": oid}, 0.5, {})
            await asyncio.sleep(0.01)
        dropped_while_busy = monitor.exec_dropped
        release.set()
        await monitor._exec_queue.join()
        for oid in ("o1", "o2", "o3", "o4"):    # a dropped trigger was released: a later update queues it
            accepted[oid] += monitor._dispatch_triggered("c", {"id": oid}, 0.5, {})
            await monitor._exec_queue.join()
        await monitor._stop_exec_workers()
        return accepted, dropped_while_busy, monitor

    accepted, dropped, monitor = asyncio.run(run())
    assert dropped >= 1 and overlaps == []
    assert Counter(sent) == accepted                     # one post per accepted trigger, never one more
    assert all(accepted[oid] >= 1 for oid in ("o1", "o2", "o3", "o4"))
    assert monitor._orders_in_flight == set()


# --- review fixes ----------------------------------------------------------------------------------------------------

def test_a_second_cancel_of_a_gone_bid_never_lowers_canceled():
    client = _Client(answers={"K": {"canceled": [], "not_canceled": {"K": "order can't be found"}}},
                     records={"K": {}})
    executor = _executor(client)
    executor._live_cancel_status["K"] = "canceled"
    asyncio.run(executor._settle_cancel(_bid(), "K", "not_canceled", None, {}))
    assert executor.cancel_confirmed("K")


def test_a_cancel_event_with_no_size_is_not_final(no_stream):
    account = _live_stream(no_stream)
    no_stream.note_resting("u1", "0xN", time.perf_counter() - 1.0)
    _feed(no_stream, account, _order_event("0xN", "PLACEMENT", "0"),
          {"event_type": "order", "id": "0xN", "type": "CANCELLATION"})
    assert no_stream.resting_final("u1", "0xN") == (None, "no_size")    # the PLACEMENT 0 is not the final size
    _feed(no_stream, account, _order_event("0xN", "UPDATE", "0"))
    assert no_stream.resting_final("u1", "0xN") == (0.0, "ws")


def test_a_queued_trigger_that_waited_too_long_or_was_cancelled_is_dropped_and_released(monkeypatch):
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService
    monkeypatch.setattr(OrderBookMonitorService, "EXECUTION_WORKERS", 1)
    monkeypatch.setattr(OrderBookMonitorService, "EXECUTION_MAX_WAIT_S", 0.05)
    sent = []

    async def callback(order_id, order, price_data):
        sent.append(order_id)
        await asyncio.sleep(0.1)

    monitor = _monitor(callback)
    monitor._window_closed = lambda order, now: False

    async def run():
        monitor._dispatch_triggered("c", {"id": "a", "status": "started"}, 0.5, {})
        monitor._dispatch_triggered("c", {"id": "b", "status": "started"}, 0.5, {})     # waits 100 ms: too old
        monitor._dispatch_triggered("c", {"id": "c", "status": "cancelled"}, 0.5, {})
        await monitor._exec_queue.join()
        await monitor._stop_exec_workers()

    asyncio.run(run())
    assert sent == ["a"] and monitor._orders_in_flight == set() and monitor.exec_dropped == 2


def test_a_bid_that_lands_after_the_stop_sweep_is_cancelled_at_once():
    client = _Client()
    executor = _executor(client)

    async def run():
        executor._paused_swept.add("s1")
        executor._track_live_resting(_bid("o9"), "LATE", None)
        await asyncio.gather(*list(executor._background_tasks), return_exceptions=True)

    executor._mark_resting_placement = lambda row_id, key: asyncio.sleep(0)
    asyncio.run(run())
    assert client.batches == [["LATE"]] and executor.cancel_confirmed("LATE")
