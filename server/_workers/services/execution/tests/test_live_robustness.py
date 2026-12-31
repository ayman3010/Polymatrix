"""The live path when something breaks: a matched order is never 'failed' (the fill write is tried again, then
the row stays 'executing' for the reconcile), the reconcile after a restart, the shutdown waits for the orders in
flight, a resting post whose answer is lost is read back by its hash, the stop cancels the live resting bids, the
stop marks of a live bot fail closed, and a refusal gives its stake back."""
import asyncio
import datetime
import json
import os
import sys
import time

import httpx
import pytest
from polymarket.errors import TransportError

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import order_execution_service as oes  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.tests.test_live_staleask_path import (  # noqa: E402
    _Client, _Orders, _executor, _row, _stop_view)

FILL = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "LIVE_WRITE_BACKOFF_S", (0.0, 0.0))
    monkeypatch.setattr(OrderExecutionService, "UNBOOKED_FILL_RETRY_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "UNBOOKED_FILL_RETRY_FOR_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "DELAYED_ORDER_POLL_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_RECONCILE_S", 0.05)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_POLL_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "RESTING_READ_BACK_POLL_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "STOP_CANCEL_RETRY_S", 0.0)
    from _services import bot_twins
    monkeypatch.setattr(bot_twins, "pair_ids", lambda strat_id, user_id=None, create=True: [strat_id])


class _FlakyFills(_Orders):
    """The 'filled' write raises for its first `fails` calls (a DB blip); other writes work."""

    def __init__(self, fails, **kwargs):
        super().__init__(**kwargs)
        self.fails, self.fill_tries, self.from_failed = fails, 0, []

    def update_future_order_status(self, order_id, status, **fields):
        if status == "filled":
            self.fill_tries += 1
            self.from_failed.append(fields.get("from_failed", False))
            if self.fill_tries <= self.fails:
                raise RuntimeError("server closed the connection unexpectedly")
        return super().update_future_order_status(order_id, status, **fields)


def _run(executor, coro_factory):
    async def run():
        result = await coro_factory()
        while True:
            await asyncio.sleep(0)          # let finished tasks leave the set
            pending = [task for task in executor._background_tasks if not task.done()]
            if not pending:
                return result
            await asyncio.gather(*pending)
    return asyncio.run(run())


def test_a_db_blip_on_the_fill_write_is_tried_again():
    orders = _FlakyFills(fails=2)
    executor = _executor(_Client([dict(FILL)]), orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is True and orders.fill_tries == 3
    assert [status for _, status, _, _ in orders.statuses] == ["filled"]


def test_a_matched_order_whose_fill_cannot_be_written_is_never_failed():
    """Three tries raise: the row stays 'executing' with its CLOB id, the stake is the fill's, the stop still
    counts the order in flight, and the background booking that also fails leaves the row for the reconcile."""
    events = []
    orders = _FlakyFills(fails=99)
    executor = _executor(_Client([dict(FILL)]), orders)
    original = oes.order_event_log.emit
    oes.order_event_log.emit = lambda event, mode, **row: events.append((event, row))
    try:
        result = _run(executor, lambda: executor.execute_future_order("o1", _row(), {}))
    finally:
        oes.order_event_log.emit = original
    assert result["success"] is False and result["unresolved"] is True and result["fill_unsaved"] is True
    assert result["order_id_clob"] == "0xo"
    statuses = [status for _, status, _, _ in orders.statuses]
    assert "failed" not in statuses and statuses == ["executing"] and orders.clob_ids == ["0xo"]
    assert orders.fill_tries == 6                   # 3 tries on the send, 3 on the background booking
    assert list(executor._live_stake.values()) == [5.0] and executor._inflight_stake("s1") == 5.0
    unbooked = [row for event, row in events if event == "unbooked"]
    assert unbooked and unbooked[0]["clob_order_id"] == "0xo" and unbooked[0]["making"] == "5.131250"


def test_the_background_booking_saves_the_fill_later():
    orders = _FlakyFills(fails=3)
    executor = _executor(_Client([dict(FILL)]), orders)
    result = _run(executor, lambda: executor.execute_future_order("o1", _row(), {}))
    assert result["unresolved"] is True
    assert [status for _, status, _, _ in orders.statuses] == ["executing", "filled"]
    assert executor._inflight_stake("s1") == 0.0 and list(executor._live_stake.values()) == [5.0]


def test_a_refused_answer_gives_the_stake_back(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    answer = {"success": False, "errorMsg": "not enough balance / allowance", "code": "not_enough_balance"}
    orders = _Orders()
    executor = _executor(_Client([answer]), orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["rejected"] is True
    assert list(executor._live_stake.values()) == [0.0]
    assert orders.statuses == [("o1", "failed", None, None)]


def test_an_error_after_the_answer_is_read_back_by_its_clob_id():
    """The answer had its id, then the pricing raised: the background check reads the order by that id and books
    the fill on the 'executing' row."""
    orders = _Orders()
    record = {"status": "MATCHED", "size_matched": "8", "price": "0.625"}
    client = _Client([dict(FILL)], record)
    executor = _executor(client, orders)

    async def broken(*args, **kwargs):
        raise RuntimeError("pricing failed")

    executor._price_matched_answer = broken
    result = _run(executor, lambda: executor.execute_future_order("o1", _row(), {}))
    assert result["unresolved"] is True and set(client.read_ids) == {"0xo"}
    assert [status for _, status, _, _ in orders.statuses] == ["executing", "filled"]


class _Restart(_FlakyFills):
    def __init__(self, rows, **kwargs):
        super().__init__(fails=0, **kwargs)
        self.rows = rows

    def live_rows_to_reconcile(self):
        return [dict(row) for row in self.rows]


def _restart_row(row_id, status, clob_id=None, **extra):
    now = datetime.datetime.now(datetime.timezone.utc)
    return {**_row(), "id": row_id, "status": status, "clob_order_id": clob_id, "live_trading": True,
            "triggered_at": None, "updated_at": now, **extra}


def test_the_startup_reconcile_reads_every_unknown_live_row(monkeypatch, tmp_path, caplog):
    """Row a: 'executing' with its CLOB id, filled. Row b: 'executing' with no id: the hash from the order log,
    matched nothing. Row c: 'failed' with an id, filled: booked on the failed row. Row d: no id and nothing in the
    log: left for a person."""
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    with open(tmp_path / f"{day}.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "send", "mode": "live", "order_id": "b"}) + "\n")
        fh.write(json.dumps({"event": "error", "mode": "live", "order_id": "b", "order_hash": "0xb"}) + "\n")
        fh.write(json.dumps({"event": "ack", "mode": "paper", "order_id": "d", "order_hash": "0xpaper"}) + "\n")
    monkeypatch.setattr(oes.order_event_log, "directory", str(tmp_path))
    filled = {"status": "MATCHED", "size_matched": "8", "price": "0.6"}
    nothing = {"status": "CANCELED", "size_matched": "0", "price": "0.6"}

    class Client(_Client):
        def get_order(self, order_id):
            self.read_ids.append(order_id)
            return {"0xa": filled, "0xb": nothing, "0xc": filled}[order_id]

    rows = [_restart_row("a", "executing", "0xa"), _restart_row("b", "executing"),
            _restart_row("c", "failed", "0xc"), _restart_row("d", "executing")]
    orders = _Restart(rows)
    client = Client([])
    executor = _executor(client, orders)
    started = _run(executor, lambda: executor.reconcile_live_rows_at_startup({}))
    assert started == 4 and sorted(client.read_ids) == ["0xa", "0xb", "0xc"]
    booked = {row_id: status for row_id, status, _, _ in orders.statuses}
    assert booked == {"a": "filled", "b": "cancelled", "c": "filled"}
    assert orders.from_failed == [False, True]                  # row a, then row c on its failed status
    assert "Live row d" in caplog.text and "check it by hand" in caplog.text
    assert executor._inflight_stake("s1") == 0.0                 # every check ended


def test_the_startup_reconcile_cancels_an_ended_row_that_matched_nothing():
    """A row whose window ended long ago and whose order matched nothing is written 'cancelled' (no trigger
    deletes it on that write; the expiry job removes it later)."""
    ended = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)
    orders = _Restart([_restart_row("a", "executing", "0xa", expires_at=ended)])
    executor = _executor(_Client([], {"status": "CANCELED", "size_matched": "0"}), orders)
    assert _run(executor, lambda: executor.reconcile_live_rows_at_startup({})) == 1
    assert [(row_id, status) for row_id, status, _, _ in orders.statuses] == [("a", "cancelled")]


def test_the_shutdown_waits_for_the_live_order_in_flight_and_sends_no_new_one():
    orders = _Orders()
    executor = _executor(_Client([dict(FILL)]), orders)

    async def run():
        task = asyncio.create_task(executor.execute_future_order("o1", _row(), {}))
        await asyncio.sleep(0)
        left = await executor.drain(5.0)
        late = await executor.execute_future_order("o2", _row(id="o2"), {})
        return task.done() and task.result(), left, late

    result, left, late = asyncio.run(run())
    assert result["success"] is True and left == 0
    assert late["not_sent"] is True and "stopping" in late["error"]


def test_the_shutdown_gives_up_after_its_timeout():
    executor = OrderExecutionService()

    async def run():
        executor._spawn_background(asyncio.sleep(5))
        started = time.monotonic()
        left = await executor.drain(0.05)
        return left, time.monotonic() - started

    left, waited = asyncio.run(run())
    assert left == 1 and waited < 1.0


class _RestingClient:
    """A signed post-only BUY with a known hash; the post raises `post_error` (or answers), reads give `record`."""

    def __init__(self, post_error=None, record=None, cancel=None):
        self.post_error, self.record, self.cancel = post_error, record, cancel
        self.posts, self.reads, self.cancels = [], [], []

    def sign_post_only_buy(self, **kwargs):
        return {"signed": kwargs}

    def order_hash(self, signed):
        return "0xhash"

    def post_order(self, signed, http_timings=None):
        self.posts.append(signed)
        if self.post_error is not None:
            raise self.post_error
        return {"success": True, "orderID": "0xhash", "status": "live"}

    def get_order(self, order_id):
        self.reads.append(order_id)
        return self.record if self.record is not None else {}

    def cancel_order(self, order_id):
        self.cancels.append(order_id)
        return self.cancel if self.cancel is not None else {"canceled": [order_id], "not_canceled": {}}


class _RestingOrders(_Orders):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.placements = []

    def mark_resting_placement(self, order_id, clob_order_id):
        self.placements.append((order_id, clob_order_id))
        return True


def _resting_executor(client, orders):
    executor = _executor(client, orders)
    return executor


def _lost():
    return TransportError("read timeout")


def test_a_resting_post_with_a_lost_answer_is_found_by_its_hash():
    orders = _RestingOrders()
    client = _RestingClient(_lost(), record={"status": "LIVE", "size_matched": "0", "price": "0.4"})
    executor = _resting_executor(client, orders)
    key = _run(executor, lambda: executor.place_resting_order(_row(), 0.40, 10.0))
    assert key == "0xhash" and client.reads == ["0xhash"] and client.cancels == []
    assert executor.matched_read_ok("0xhash") and "0xhash" in executor._live_resting["s1"]
    assert orders.placements == [("o1", "0xhash")]


def test_a_resting_post_not_found_after_a_lost_answer_is_cancelled_and_keeps_the_side_blocked():
    orders = _RestingOrders()
    client = _RestingClient(_lost(), record={}, cancel={"canceled": [], "not_canceled": {"0xhash": "not found"}})
    executor = _resting_executor(client, orders)
    key = _run(executor, lambda: executor.place_resting_order(_row(), 0.40, 10.0))
    assert key == "0xhash"                          # tracked: the strategy keeps the side blocked and cancels again
    assert len(client.reads) == executor.RESTING_READ_BACK_TRIES + 1 and client.cancels == ["0xhash"]
    assert not executor.cancel_confirmed("0xhash")


def test_a_resting_post_that_surely_did_not_land_is_not_tracked():
    error = TransportError("connect failed")
    error.__cause__ = httpx.ConnectError("refused")
    client = _RestingClient(error)
    executor = _resting_executor(client, _RestingOrders())
    assert asyncio.run(executor.place_resting_order(_row(), 0.40, 10.0)) is None
    assert client.reads == [] and executor._live_resting == {}


def test_the_stop_cancels_the_live_resting_bids_of_the_bot_and_its_twin(monkeypatch):
    """A live bid placed by this process (bot s1) and one the rows show (twin s2): the stop cancels both on the
    exchange, and a later cancel by the strategy sends nothing."""
    from _services import bot_twins
    monkeypatch.setattr(bot_twins, "pair_ids", lambda strat_id, user_id=None, create=True: ["s1", "s2"])
    orders = _RestingOrders()
    client = _RestingClient()
    executor = _resting_executor(client, orders)
    row = _row()
    assert _run(executor, lambda: executor.place_resting_order(row, 0.40, 10.0)) == "0xhash"
    orders.stop_view = _stop_view(10.0, -10.0, [])
    orders.live_resting = [{"row_id": "t1", "clob_order_id": "0xtwin"}]
    result = _run(executor, lambda: executor.execute_future_order("o2", _row(id="o2"), {}))
    assert result["stop_loss"] is True and orders.stopped == ["s1"]
    assert sorted(client.cancels) == ["0xhash", "0xtwin"]
    assert executor.cancel_confirmed("0xhash") and executor._live_resting.get("s1") in (None, {})
    asyncio.run(executor.cancel_resting_order(row, "0xhash"))
    assert sorted(client.cancels) == ["0xhash", "0xtwin"]           # no second cancel request


class _Books:
    def __init__(self, bids, broken=False):
        self.bids, self.broken = bids, broken

    def levels(self, token_id, side):
        if self.broken:
            raise RuntimeError("book state locked")
        return self.bids.get(token_id)


def test_a_book_read_error_refuses_a_live_order(caplog):
    """Near the stop (settled -30, 5 USDC open, stop 34: not clear with the position at 0) the positions are
    marked at the bids, and a book read that raises refuses the order (no post), logged as a warning."""
    orders = _Orders()
    orders.stop_view = _stop_view(34.0, -30.0, [{"token_id": "A", "shares": 10.0, "cost": 5.0, "ends_at": None}])
    client = _Client([dict(FILL)])
    executor = _executor(client, orders)
    executor._order_books = _Books({}, broken=True)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["not_sent"] is True and "stop loss check failed" in result["error"]
    assert client.posts == [] and orders.releases == ["o1"]
    assert any(r.levelname == "WARNING" and "book read" in r.getMessage() for r in caplog.records)


def test_an_ended_window_with_no_bids_counts_at_zero_for_a_live_stop():
    """Settled -30, one open buy for 5 USDC in a window that ended, its book empty: live counts it at 0 (total
    -35, the stop of 35 is reached); a window still running with no bids counts at its cost."""
    ended = time.time() - 30
    orders = _Orders()
    executor = _executor(_Client([dict(FILL)]), orders)
    executor._order_books = _Books({"A": []})
    position = {"token_id": "A", "shares": 10.0, "cost": 5.0, "ends_at": ended}
    assert executor._mark_position(position, live=True) == (0.0, True)
    assert executor._mark_position(position, live=False) == (5.0, False)          # paper: as before
    assert executor._mark_position({**position, "ends_at": time.time() + 60}, live=True) == (5.0, False)
    orders.stop_view = _stop_view(35.0, -30.0, [position])
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["stop_loss"] is True and orders.stopped == ["s1"]


class _ReplaceClient(_RestingClient):
    """A new order id per post; per-id order records and cancel answers (thinmk churn, 2026-11-14)."""

    def __init__(self):
        super().__init__()
        self.seq, self.records, self.answers = 0, {}, {}

    def order_hash(self, signed):
        return f"0xk{self.seq + 1}"

    def post_order(self, signed, http_timings=None):
        self.seq += 1
        self.posts.append(signed)
        return {"success": True, "orderID": f"0xk{self.seq}", "status": "live"}

    def get_order(self, order_id):
        self.reads.append(order_id)
        return self.records.get(order_id, {"status": "LIVE", "size_matched": "0", "price": "0.5"})

    def cancel_order(self, order_id):
        self.cancels.append(order_id)
        return self.answers.get(order_id, {"canceled": [order_id], "not_canceled": {}})


def _staked_live(stop_loss=3.0):
    orders = _RestingOrders()
    orders.stop_view = _stop_view(stop_loss, 0.0, [])
    client = _ReplaceClient()
    executor = _resting_executor(client, orders)
    return executor, client


def _bid_row(oid="u1", token="T"):
    return _row(id=oid, token_id=token, condition_id="c1")


def test_replaced_live_bids_hold_one_stake_not_the_sum():
    """Each cancel confirmed: the stake in flight is the one open bid (5 x price), however many replaces came
    before; a 60c bid (3.00 at a 3 USD stop) is refused by the stake check and says so."""
    executor, client = _staked_live()

    async def run():
        stakes, key = [], None
        for price in (0.56, 0.57, 0.58, 0.59):
            if key is not None:
                await executor.cancel_resting_order(_bid_row(), key)
            key = await executor.place_resting_order(_bid_row(), price, 5.0, stake_in_flight=True)
            stakes.append(round(executor._stake_in_flight("s1"), 4))
        await executor.cancel_resting_order(_bid_row(), key)
        refused = await executor.place_resting_order(_bid_row(), 0.60, 5.0, stake_in_flight=True)
        return stakes, refused

    stakes, refused = _run(executor, run)
    assert stakes == [2.8, 2.85, 2.9, 2.95]
    assert refused is None and executor.resting_refusal("u1") == "stake"
    assert executor._stake_in_flight("s1") == 0.0 and executor._live_resting.get("s1", {}) == {}


def test_a_cancel_not_confirmed_frees_the_stake_when_the_order_reads_as_gone():
    """The cancel answers not_canceled (the order already left: expired or cancelled by the stop), and the order
    record reads CANCELED with nothing matched: the bid no longer rests, so its stake and its side are free. Before
    v1.2 the stake stayed for RESTING_STAKE_KEEP_S (1 h) and blocked every bid over 3 USD - 2.80."""
    events = []
    executor, client = _staked_live()
    executor._log_order_event = lambda event, order, mode, **f: events.append((event, f))

    async def run():
        key = await executor.place_resting_order(_bid_row(), 0.56, 5.0, stake_in_flight=True)
        client.answers[key] = {"canceled": [], "not_canceled": {key: "order can't be found"}}
        client.records[key] = {"status": "CANCELED", "size_matched": "0", "price": "0.56"}
        await executor.cancel_resting_order(_bid_row(), key)
        return key, await executor.place_resting_order(_bid_row(), 0.57, 5.0, stake_in_flight=True)

    key, again = _run(executor, run)
    assert executor.cancel_confirmed(key) and again is not None
    assert executor._stake_in_flight("s1") == pytest.approx(2.85)
    assert key not in executor._live_resting.get("s1", {})
    assert ("cancel_gone", ) == tuple(e for e, f in events if e == "cancel_gone")


def test_a_cancel_not_confirmed_with_the_order_still_live_keeps_the_stake():
    executor, client = _staked_live()

    async def run():
        key = await executor.place_resting_order(_bid_row(), 0.56, 5.0, stake_in_flight=True)
        client.answers[key] = {"canceled": [], "not_canceled": {key: "busy"}}
        await executor.cancel_resting_order(_bid_row(), key)
        return key, await executor.place_resting_order(_bid_row("d1", "T2"), 0.45, 5.0, stake_in_flight=True)

    key, other = _run(executor, run)
    assert not executor.cancel_confirmed(key)
    assert executor._stake_in_flight("s1") == pytest.approx(2.8)      # the worst of the pair: the 0.56 bid stays
    assert other is not None
