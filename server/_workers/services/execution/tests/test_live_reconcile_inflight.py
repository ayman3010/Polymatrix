"""The live path after review: the startup reconcile never reads an older, ended order of a row for a newer one,
sets the in-flight stake before it returns and runs its checks in the background; a gate timeout gives a claimed
row back; a booked fill ends its in-flight entry under the bot's lock; an order with no opposing book still has
its decision line; the tick is read again after an exchange tick refusal and at each market refresh; and a
fifth live order in flight does not wait for the exchange hold of the first four."""
import asyncio
import datetime
import json
import os
import sys
import time

from polymarket.errors import RequestRejectedError

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import order_execution_service as oes  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.tests.test_live_robustness import _Restart, _restart_row, _run  # noqa: E402
from _workers.services.execution.tests.test_live_send_overlap import (  # noqa: E402
    _SlowClaim, _WarmClient, _warm_executor)
from _workers.services.execution.tests.test_live_staleask_path import (  # noqa: E402
    _Client, _Orders, _executor, _row)

FILL = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}


def _write_log(tmp_path, monkeypatch, lines):
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    with open(tmp_path / f"{day}.jsonl", "w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps({"mode": "live", "order_id": "r", **line}) + "\n")
    monkeypatch.setattr(oes.order_event_log, "directory", str(tmp_path))


def test_a_killed_order_of_a_row_gives_no_hash_for_its_next_order(tmp_path, monkeypatch):
    """H1 was killed (the row went back to 'started'); the next order of the row has no line (a crash in its
    hold, before this change): no hash, never H1. With its 'signed' line, the next order is read by H2."""
    killed = [{"event": "signed", "send_seq": 1, "order_hash": "0xh1"},
              {"event": "ack", "send_seq": 1, "status": "killed", "order_hash": "0xh1"},
              {"event": "no_fill", "send_seq": 1, "reason": "killed", "order_hash": "0xh1"},
              {"event": "no_fill", "reason": "not_claimed"}]
    _write_log(tmp_path, monkeypatch, killed)
    assert OrderExecutionService()._logged_order_hashes(["r"]) == {}
    _write_log(tmp_path, monkeypatch, killed + [{"event": "signed", "send_seq": 2, "order_hash": "0xh2"},
                                                {"event": "no_fill", "reason": "not_claimed"}])
    assert OrderExecutionService()._logged_order_hashes(["r"]) == {"r": "0xh2"}
    # A lost answer (the error line) keeps its hash; a kill of another send of the row does not end it.
    _write_log(tmp_path, monkeypatch, [{"event": "signed", "send_seq": 3, "order_hash": "0xh3"},
                                       {"event": "error", "send_seq": 3, "order_hash": "0xh3"},
                                       {"event": "no_fill", "send_seq": 9, "reason": "killed"}])
    assert OrderExecutionService()._logged_order_hashes(["r"]) == {"r": "0xh3"}


def test_the_signed_line_carries_the_order_hash_before_the_post(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))

    class Client(_Client):
        def post_order(self, signed):
            events.append(("post", {}))
            return super().post_order(signed)

    result = asyncio.run(_executor(Client([dict(FILL)]), _Orders()).execute_future_order("o1", _row(), {}))
    assert result["success"]
    names = [event for event, _ in events]
    assert names.index("signed") < names.index("post")
    signed = dict(events)["signed"]
    assert signed["order_hash"] == "0xo" and signed["order_id"] == "o1" and signed["send_seq"]


def test_the_startup_reconcile_holds_the_stake_in_flight_before_it_returns():
    """The in-flight entry is set when the call returns (the first order after the restart counts it); the log
    scan and the check run in the background."""
    orders = _Restart([_restart_row("a", "executing", "0xa")])
    executor = _executor(_Client([], {"status": "MATCHED", "size_matched": "8", "price": "0.6"}), orders)

    async def run():
        count = await executor.reconcile_live_rows_at_startup({})
        held = executor._inflight_stake("s1")
        booked = list(orders.statuses)
        while any(not task.done() for task in executor._background_tasks):
            await asyncio.sleep(0.001)
        return count, held, booked

    count, held, booked = asyncio.run(run())
    assert count == 1 and held == 5.0 and booked == []
    assert [status for _, status, _, _ in orders.statuses] == ["filled"] and executor._inflight_stake("s1") == 0.0


def test_the_startup_reconcile_runs_a_few_checks_at_one_time(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "RECONCILE_CONCURRENCY", 2)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_RECONCILE_S", 0.05)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_POLL_S", 0.0)
    rows = [_restart_row(f"r{n}", "executing", f"0x{n}") for n in range(6)]
    executor = _executor(_Client([], {"status": "CANCELED", "size_matched": "0"}), _Restart(rows))
    running, most = [0], [0]
    check = executor._reconcile_unresolved_order

    async def counted(*args, **kwargs):
        running[0] += 1
        most[0] = max(most[0], running[0])
        try:
            await asyncio.sleep(0.01)
            await check(*args, **kwargs)
        finally:
            running[0] -= 1

    executor._reconcile_unresolved_order = counted
    assert _run(executor, lambda: executor.reconcile_live_rows_at_startup({})) == 6
    assert most[0] == 2


def test_a_row_with_no_hash_does_not_hold_the_stop_headroom(tmp_path, monkeypatch):
    monkeypatch.setattr(oes.order_event_log, "directory", str(tmp_path))
    executor = _executor(_Client([]), _Restart([_restart_row("a", "executing")]))
    assert _run(executor, lambda: executor.reconcile_live_rows_at_startup({})) == 1
    assert executor._inflight_stake("s1") == 0.0


def test_a_gate_timeout_gives_the_claimed_row_back(monkeypatch):
    """The claim takes longer than the gate wait: the signed order is dropped, and the claim that took the row
    after the timeout is given back (never left 'executing')."""
    monkeypatch.setattr(OrderExecutionService, "SEND_GATE_TIMEOUT_S", 0.01)
    client, orders = _Client([dict(FILL)]), _SlowClaim(claim_s=0.1)
    executor = _executor(client, orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["not_sent"] is True and client.posts == []
    assert orders.claims == ["o1"] and orders.releases == ["o1"]
    assert executor._inflight_stake("s1") == 0.0 and list(executor._live_stake.values()) == [0.0]


def test_a_booked_fill_ends_its_inflight_entry_under_the_bot_lock():
    """An order of the bot that holds the lock may have read its positions before the fill was written: the entry
    stays until that order's decision gives the lock back."""
    executor = OrderExecutionService()
    executor._live_inflight = {"s1": {"o1": 5.0}}

    async def run():
        lock = executor._bot_lock("s1")
        await lock.acquire()
        task = asyncio.ensure_future(executor._end_inflight_booked("s1", "o1"))
        await asyncio.sleep(0.01)
        during = executor._inflight_stake("s1")
        lock.release()
        await task
        return during

    assert asyncio.run(run()) == 5.0 and executor._inflight_stake("s1") == 0.0


def test_an_order_with_no_opposing_book_has_its_decision_line(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append(event))
    client, orders = _Client([dict(FILL)]), _Orders()
    result = asyncio.run(_executor(client, orders).execute_future_order(
        "o1", _row(current_price_snapshot=None), {"best_bid": 0.5, "best_ask": None}))
    assert result["success"] is False and client.posts == []
    assert events.count("decision") == 1


def test_an_exchange_tick_refusal_reads_the_tick_again_for_the_next_order():
    rejected = RequestRejectedError(status=400, code=None,
                                    message="order 0x1 is invalid. Price (0.595) breaks minimum tick size rule: 0.01")
    client, orders = _Client([rejected]), _Orders()
    executor = _executor(client, orders)
    ticks = []

    async def tick(token_id, client, force_refresh=False):
        ticks.append(force_refresh)
        return 0.01

    executor._get_tick_size = tick
    result = _run(executor, lambda: executor.execute_future_order("o1", _row(), {}))
    assert result["rejected"] is True and len(client.posts) == 1          # not sent again
    assert ticks == [False, True]


def test_the_market_refresh_reads_the_tick_again(monkeypatch):
    class Client(_WarmClient):
        def refresh_market_tick(self, condition_id):
            return 0.001, ("A1", "A2")

    client = Client()
    executor = _warm_executor(client, monkeypatch)
    executor._tick_size_cache = {"A1": 0.01, "A2": 0.01}
    asyncio.run(executor._refresh_live_markets(client, "u", {"c4h"}))
    assert client.refreshed == ["c4h"] and executor._tick_size_cache == {"A1": 0.001, "A2": 0.001}


def test_a_fifth_live_order_does_not_wait_for_the_exchange_hold_of_four(monkeypatch):
    """Six bots send at one time and each post is held 0.3 s: every claim starts at once (with 4 live threads,
    the fifth and sixth claims waited for a hold to end)."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    claim_started = {}

    class Orders(_Orders):
        def claim_live_order_checked(self, order_id, strat_id):
            claim_started[order_id] = time.perf_counter()
            return super().claim_live_order_checked(order_id, strat_id)

    class Held(_Client):
        def post_order(self, signed):
            time.sleep(0.3)
            return super().post_order(signed)

    executor = _executor(Held([dict(FILL) for _ in range(6)]), Orders())

    async def run():
        launched = {}
        tasks = []
        for n in range(6):
            launched[f"o{n}"] = time.perf_counter()
            tasks.append(asyncio.ensure_future(
                executor.execute_future_order(f"o{n}", _row(id=f"o{n}", strat_id=f"s{n}"), {})))
            await asyncio.sleep(0.01)
        results = await asyncio.gather(*tasks)
        return launched, results

    launched, results = asyncio.run(run())
    assert all(result["success"] for result in results)
    waits = [claim_started[order_id] - launched[order_id] for order_id in launched]
    assert max(waits) < 0.1, waits
