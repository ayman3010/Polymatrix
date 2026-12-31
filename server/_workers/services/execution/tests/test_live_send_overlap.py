"""The live send with one DB round trip: the checked claim runs while the order is signed, the post waits for its
go, a dropped order is never sent, one bot's orders in flight hold its stop headroom, the tick retry signs again
for a one-shot order, the send line is written after the post with the times of the send, and the live calls
after the send run on their own threads."""
import asyncio
import json
import os
import sys
import threading
import time

from polymarket.errors import RequestRejectedError, UserInputError

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import order_execution_service as oes  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.tests.test_live_staleask_path import (  # noqa: E402
    _Client, _Orders, _executor, _row, _stop_view)

FILL = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}


class _SlowClaim(_Orders):
    """A claim that takes `claim_s` in its thread and records when it ran."""

    def __init__(self, claim_s=0.05, **kwargs):
        super().__init__(**kwargs)
        self.claim_s, self.claim_span = claim_s, None

    def claim_live_order_checked(self, order_id, strat_id):
        started = time.perf_counter()
        time.sleep(self.claim_s)
        result = super().claim_live_order_checked(order_id, strat_id)
        self.claim_span = (started, time.perf_counter())
        return result


class _TimedClient(_Client):
    def __init__(self, answers, **kwargs):
        super().__init__(answers, **kwargs)
        self.signed_at, self.posted_at, self.post_threads = [], [], []

    def create_market_order(self, **kwargs):
        self.signed_at.append(time.perf_counter())
        return super().create_market_order(**kwargs)

    def post_order(self, signed):
        self.posted_at.append(time.perf_counter())
        self.post_threads.append(threading.current_thread().name)
        return super().post_order(signed)


def test_the_order_is_signed_while_the_claim_runs_and_posted_after_it():
    client, orders = _TimedClient([dict(FILL)]), _SlowClaim()
    result = asyncio.run(_executor(client, orders).execute_future_order("o1", _row(), {}))
    assert result["success"] and orders.claims == ["o1"]
    claim_started, claim_done = orders.claim_span
    assert client.signed_at[0] < claim_done                 # the sign did not wait for the claim
    assert client.posted_at[0] >= claim_done                # the post did
    assert client.post_threads[0].startswith("live-order")


def test_a_row_that_was_not_claimed_drops_its_signed_order_and_reads_the_mode_once():
    """The signed order never goes out. A bot that left live trading takes the paper path, as before."""
    client, orders = _TimedClient([dict(FILL)]), _SlowClaim(claim_s=0.02, claimable=False)
    executor = _executor(client, orders)
    modes = []

    async def mode(order):
        modes.append(order["id"])
        return False

    executor._order_is_paper = mode
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["not_sent"] is True and client.posts == [] and modes == ["o1"]
    assert orders.statuses == [] and orders.releases == []           # the row was never ours: nothing written

    paper_runs = []

    async def paper(order_id, order, price_data, active_orders):
        paper_runs.append(order_id)
        return {"success": True}

    async def is_paper(order):
        return True

    orders.paper = True
    executor._order_is_paper, executor._execute_paper_order = is_paper, paper
    result = asyncio.run(executor.execute_future_order("o2", _row(id="o2"), {}))
    assert result == {"success": True} and paper_runs == ["o2"] and client.posts == []
    assert list(executor._live_stake.values()) == [0.0]               # no live stake for the paper fill


def test_a_bot_that_is_unknown_to_the_claim_gives_the_row_back():
    class Unknown(_Orders):
        def claim_live_order_checked(self, order_id, strat_id):
            self.claims.append(order_id)
            return {"claimed": True, "live_trading": None, "is_active": False, "stop_loss": None,
                    "strat_pnl": 0.0, "positions": []}

    client, orders = _Client([dict(FILL)]), Unknown()
    result = asyncio.run(_executor(client, orders).execute_future_order("o1", _row(), {}))
    assert result["success"] is False and "Trading mode unavailable" in result["error"]
    assert client.posts == [] and orders.releases == ["o1"]


def test_the_stop_counts_the_bots_orders_in_flight(monkeypatch):
    """Settled -46, stop 50: one 5 USDC order may go. While it is in flight (held by the exchange), a second
    order of the same bot is refused (-46 - 5 is past -50) and the bot is not stopped; the row is given back.
    Another bot is not held by this bot's lock or stake. After the first order's answer the headroom is back."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    release = threading.Event()

    class Held(_Client):
        def post_order(self, signed):
            if signed["n"] == 0:
                release.wait(5)
            return super().post_order(signed)

    orders = _Orders()
    orders.stop_view = _stop_view(50.0, -46.0, [])
    client = Held([dict(FILL), dict(FILL), dict(FILL)])
    executor = _executor(client, orders)
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))

    async def run():
        first = asyncio.ensure_future(executor.execute_future_order("o1", _row(), {}))
        while not executor._live_inflight:
            await asyncio.sleep(0.001)
        second = await executor.execute_future_order("o2", _row(id="o2"), {})
        other = await executor.execute_future_order("o3", _row(id="o3", strat_id="s2"), {})
        release.set()
        return await first, second, other

    first, second, other = asyncio.run(run())
    assert first["success"] and other["success"]
    assert second["not_sent"] is True and "in flight" in second["error"]
    assert not getattr(orders, "stopped", []) and orders.releases == ["o2"]
    refusal = [f for e, f in events if e == "no_fill" and f.get("reason") == "stop_loss_inflight"]
    assert len(refusal) == 1 and refusal[0]["inflight_stake"] == 5.0 and refusal[0]["total_pnl"] == -46.0
    assert executor._live_inflight == {}


def test_a_local_tick_refusal_signs_again_for_a_one_shot_order(monkeypatch):
    """fak_attempts 1: the SDK refuses the price before the post (stale tick). Nothing was sent, so the tick is
    read again and the order is signed again and posted once."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))

    class StaleTick(_Client):
        def create_market_order(self, **kwargs):
            if not self.creates:
                self.creates.append(kwargs)
                raise UserInputError("max_price 0.595 must be a multiple of tick size 0.01.")
            return super().create_market_order(**kwargs)

    client, orders = StaleTick([dict(FILL)]), _Orders()
    executor = _executor(client, orders)
    ticks = []

    async def tick(token_id, client, force_refresh=False):
        ticks.append(force_refresh)
        return 0.01

    executor._get_tick_size = tick
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] and len(client.creates) == 2 and len(client.posts) == 1
    assert ticks == [False, True]
    assert [f["reason"] for e, f in events if e == "no_fill"] == ["tick_size_retry"]
    assert [f["attempt"] for e, f in events if e == "send"] == [1, 1]


def test_an_exchange_tick_rejection_is_not_sent_again():
    rejected = RequestRejectedError(status=400, code=None,
                                    message="order 0x1 is invalid. Price (0.595) breaks minimum tick size rule: 0.01")
    client, orders = _Client([rejected]), _Orders()
    result = asyncio.run(_executor(client, orders).execute_future_order("o1", _row(), {}))
    assert result["rejected"] is True and len(client.posts) == 1
    assert orders.statuses == [("o1", "failed", None, None)]


def test_the_send_line_is_written_after_the_post_with_the_time_of_the_send(tmp_path, monkeypatch):
    """Only the 'signed' line (with the order hash, for the reconcile after a crash in the hold) is queued
    before the post. The decision and send lines come after it, in that order, with the wall clock and the
    signal ages of the moment the send was decided; their fields stay."""
    from _workers.services.execution.order_event_log import OrderEventLog

    log = OrderEventLog(str(tmp_path))
    monkeypatch.setattr(oes, "order_event_log", log)
    posted, emitted = {}, []
    emit = log.emit

    def counted(event, mode=None, **fields):
        emitted.append(event)
        emit(event, mode, **fields)

    monkeypatch.setattr(log, "emit", counted)

    class Client(_Client):
        def post_order(self, signed):
            posted["us"] = time.time_ns() // 1000
            posted["lines"] = list(emitted)
            return super().post_order(signed)

    executor = _executor(Client([dict(FILL)]), _SlowClaim(claim_s=0.01))
    price = {"best_bid": 0.55, "best_ask": 0.58, "_timing": {"ws_message_parsed_at": time.perf_counter()}}
    asyncio.run(executor.execute_future_order("o1", _row(), price))
    log.flush()
    rows = [json.loads(line) for f in tmp_path.iterdir() for line in f.read_text().splitlines()]
    assert posted["lines"] == ["signed"]                          # only the signed line before the post
    events = [r["event"] for r in rows]
    assert events[:5] == ["signed", "decision", "send", "post_timing", "ack"]
    signed, decision, send = rows[0], rows[1], rows[2]
    assert signed["order_hash"] and signed["send_seq"] == send["send_seq"] and signed["ts_us"] <= posted["us"]
    assert send["ts_us"] <= posted["us"] and decision["ts_us"] <= send["ts_us"]
    for key in ("order_id", "strat_id", "send_seq", "token_id", "side", "market_slug", "liquidity", "attempt",
                "cap_price", "size_usdc", "trigger_bid", "trigger_ask", "ages_ms"):
        assert key in send, key
    assert "claim_thread_started_at" in send["ages_ms"] and "execution_after_post_order_at" not in send["ages_ms"]
    assert send["ages_ms"]["ws_message_parsed_at"] >= send["ages_ms"]["claim_thread_started_at"]
    for key in ("size_usdc", "trigger_price", "trigger_bid", "trigger_ask", "ages_ms"):
        assert key in decision, key


def test_the_live_calls_after_the_send_run_on_the_live_io_threads(monkeypatch):
    """The delayed answer's polls, its trades read and the fill write never queue on the shared pool."""
    monkeypatch.setattr(OrderExecutionService, "DELAYED_ORDER_POLL_S", 0.0)
    names = []

    class Client(_Client):
        def get_order(self, order_id):
            names.append(("get_order", threading.current_thread().name))
            return super().get_order(order_id)

        def get_trades(self, params):
            names.append(("get_trades", threading.current_thread().name))
            return super().get_trades(params)

    class Orders(_Orders):
        def update_future_order_status(self, order_id, status, **fields):
            names.append(("write", threading.current_thread().name))
            return super().update_future_order_status(order_id, status, **fields)

    record = {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo", "maker_orders": [
        {"matched_amount": "4", "price": "0.58", "asset_id": "T"}]}
    delayed = {"success": True, "orderID": "0xo", "status": "delayed", "takingAmount": "0", "makingAmount": "0"}
    executor = _executor(Client([delayed], record, {"t1": trade}), Orders())
    executor._fee_info_cache["T"] = (0.07, 1.0)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"]
    assert {kind for kind, _ in names} == {"get_order", "get_trades", "write"}
    assert all(name.startswith("live-io") for _, name in names)


def test_the_send_threads_and_the_live_io_threads():
    executor = OrderExecutionService()
    assert executor.LIVE_EXECUTOR_THREADS == 16 and executor._live_executor._max_workers == 16
    assert executor._live_io_executor._max_workers == executor.LIVE_IO_THREADS == 4


def test_a_dropped_order_that_waited_too_long_is_never_sent(monkeypatch):
    """The go must come within SEND_GATE_TIMEOUT_S; a late go finds the order dropped for good."""
    gate = oes._SendGate()
    assert gate.wait(0.0) is False and gate.event.is_set()
    gate.open(True)
    assert gate.go is False
    gate = oes._SendGate()
    gate.open(True)
    assert gate.wait(0.0) is True and gate.opened_us is not None


# --- keep-warm and warm-up ---

class _WarmClient:
    def __init__(self):
        self.pings, self.refreshed, self.signs = 0, [], []

    def ping_all(self):
        self.pings += 1

    def refresh_market_cache(self, condition_id):
        self.refreshed.append(condition_id)
        return True

    def warm_market(self, condition_id):
        return type("Info", (), {"asset_ids": ["A1", "A2"], "tick_size": 0.01})()

    def warm_signer(self, asset_id):
        self.signs.append(asset_id)
        return 0.1


def _warm_executor(client, monkeypatch):
    executor = OrderExecutionService()
    monkeypatch.setattr(OrderExecutionService, "CLOB_KEEP_WARM_INTERVAL_S", 0.001)
    monkeypatch.setattr(OrderExecutionService, "CLOB_KEEP_WARM_FOR_S", 0.0)       # the old rule would stop at once
    monkeypatch.setattr(OrderExecutionService, "CLOB_MARKET_REFRESH_S", 0.0)

    class Api:
        def get_cached_authenticated_clob_client(self, user_id):
            return client

    async def authenticated(user_id):
        return client

    executor.polymarket_api = Api()
    executor._get_authenticated_client = authenticated
    return executor


def test_the_keep_warm_runs_while_a_live_row_is_open_and_refreshes_its_market(monkeypatch):
    client = _WarmClient()
    executor = _warm_executor(client, monkeypatch)
    pairs = {("c4h", "u")}
    executor.set_live_pairs_source(lambda: pairs)

    async def run():
        task = asyncio.ensure_future(executor.keep_clob_connection_warm())
        await asyncio.sleep(0.1)
        pings = client.pings
        pairs.clear()                       # the live window ended: after CLOB_KEEP_WARM_FOR_S, no more pings
        await asyncio.sleep(0.05)
        after = client.pings
        await asyncio.sleep(0.05)
        task.cancel()
        return pings, after

    pings, after = asyncio.run(run())
    assert pings >= 3 and "c4h" in client.refreshed
    assert client.pings == after                         # no pings once no live row is open
    assert client.signs == ["A1"]                       # the market was warmed and the signer warmed once


def test_the_signer_is_warmed_once_per_client(monkeypatch):
    client = _WarmClient()
    executor = _warm_executor(client, monkeypatch)

    async def run():
        executor.warm_live_order_path({("c1", "u"), ("c2", "u")})
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert client.signs == ["A1"] and executor._tick_size_cache["A1"] == 0.01


# --- the client cache ---

def test_concurrent_cache_misses_sign_in_once(monkeypatch):
    from _clients import polymarket_api_service as pas

    service = pas.PolymarketAPIService.__new__(pas.PolymarketAPIService)
    service._user_clob_clients, service._clients_lock = {}, threading.Lock()
    service._client_build_locks = {}
    built = []

    def build(user_id):
        time.sleep(0.05)
        client = object()
        built.append(client)
        with service._clients_lock:
            service._user_clob_clients[user_id] = client
        return client

    service._build_authenticated_clob_client = build
    results = []
    threads = [threading.Thread(target=lambda: results.append(service.get_authenticated_clob_client("u")))
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1 and results == [built[0]] * 4


def test_the_claims_thread_gives_the_go_only_when_the_stop_is_surely_clear():
    executor = OrderExecutionService()
    claimed = {"claimed": True, "live_trading": True, "is_active": True, "stop_loss": 50.0, "strat_pnl": -40.0,
               "positions": [{"token_id": "A", "shares": 10.0, "cost": 5.0}]}
    assert executor._surely_clear(claimed, "s1", 5.0)                      # -45 even with the position at 0
    executor._live_inflight["s1"] = {"o9": 5.0}
    assert not executor._surely_clear(claimed, "s1", 5.0)                  # -50 with the order in flight: the loop
    assert executor._surely_clear({**claimed, "stop_loss": None}, "s1", 5.0)
    assert not executor._surely_clear({**claimed, "claimed": False}, "s1", 5.0)
    assert not executor._surely_clear({**claimed, "live_trading": None}, "s1", 5.0)
    assert not executor._surely_clear(None, "s1", 5.0)


def test_the_signer_warms_when_the_market_gives_a_frozenset_of_asset_ids(monkeypatch):
    """The live client returns asset_ids as a frozenset; indexing it raised 'not subscriptable' at each arm."""
    client = _WarmClient()
    client.warm_market = lambda condition_id: type("Info", (), {"asset_ids": frozenset({"A2", "A1"}), "tick_size": 0.01})()
    executor = _warm_executor(client, monkeypatch)
    asyncio.run(executor._warm_live_market("c1", "u"))
    assert client.signs == ["A1"]
