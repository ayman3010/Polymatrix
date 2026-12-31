"""CLOB order rules of 2026: venue pauses (425, post-only mode), the tick size error text, Protocol V2 assets."""
import asyncio
import os
import sys

import httpx

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from polymarket.clients._transport import _raise_for_response_status  # noqa: E402
from polymarket.errors import RequestRejectedError  # noqa: E402

from _clients.market_assets import is_protocol_v2_market, outcome_asset_ids  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402


def _api_error(status, body, headers=None):
    """The SDK's own error for a CLOB answer with this status, body and headers."""
    response = httpx.Response(status, json=body, headers=headers,
                              request=httpx.Request("POST", "https://clob.polymarket.com/order"))
    try:
        _raise_for_response_status(response, path="/order")
    except RequestRejectedError as error:
        return error
    raise AssertionError("no error raised")


def test_venue_pause_reads_restart_post_only_and_cancel_only():
    pause = OrderExecutionService._venue_pause
    assert pause(_api_error(425, {"error": "too early"})) == ("engine_restart", 1.0)
    assert pause(_api_error(425, {}, headers={"Retry-After": "3"})) == ("engine_restart", 3.0)
    post_only = {"error": "post-only mode: only post-only orders and cancels are allowed",
                 "code": "post_only_mode", "retry_after_seconds": 79}
    assert pause(_api_error(503, post_only)) == ("post_only_mode", 79.0)
    cancel_only = {"error": "Trading is currently cancel-only. New orders are not accepted, but cancels are allowed."}
    assert pause(_api_error(503, cancel_only))[0] == "cancel_only"
    assert pause(_api_error(503, {"error": "Trading is disabled"}))[0] == "trading_disabled"
    assert pause(_api_error(500, {"error": "Trading is disabled"})) is None
    assert pause(_api_error(400, {"error": "not enough balance / allowance"})) is None
    assert pause(ValueError("x")) is None


def test_tick_size_error_matches_exchange_and_sdk_text():
    is_tick = OrderExecutionService._is_tick_size_error
    assert is_tick(Exception("order 0x1 is invalid. Price (0.995) breaks minimum tick size rule: 0.01"))
    assert is_tick(Exception("invalid tick size (0.01), minimum for the market is 0.001"))
    assert is_tick(Exception("max_price 0.995 must be a multiple of tick size 0.01."))
    assert not is_tick(Exception("Size (1) lower than the minimum: 5"))


def test_outcome_asset_ids_reads_ctf_and_protocol_v2_markets():
    ctf = {"clobTokenIds": '["1", "2"]', "positionIds": None, "version": "v1"}
    v2 = {"clobTokenIds": None, "positionIds": ["11", "22"], "version": "v2"}
    assert outcome_asset_ids(ctf) == ["1", "2"] and not is_protocol_v2_market(ctf)
    assert outcome_asset_ids(v2) == ["11", "22"] and is_protocol_v2_market(v2)
    assert outcome_asset_ids({"clobTokenIds": None, "positionIds": '["5", "6"]'}) == ["5", "6"]
    assert outcome_asset_ids({}) == []


class _Client:
    def __init__(self, errors):
        self.errors, self.calls, self.expirations = list(errors), 0, []

    def place_post_only_buy(self, *, asset_id, price, size, expiration):
        self.calls += 1
        self.expirations.append(expiration)
        if self.errors:
            raise self.errors.pop(0)
        return {"success": True, "orderID": "0xkey"}


def _place_live_resting(client, expires_at=None):
    executor = OrderExecutionService()

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return 0.01

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._get_tick_size = tick
    executor._log_order_event = lambda *args, **kwargs: None
    executor.RESTING_RESTART_MAX_WAIT_S = 0.0
    order = {"id": "o1", "user_id": "u", "token_id": "T", "expires_at": expires_at}
    return asyncio.run(executor.place_resting_order(order, 0.5, 10))


def test_resting_order_waits_out_an_engine_restart_but_not_other_errors():
    client = _Client([_api_error(425, {"error": "too early"})])
    assert _place_live_resting(client) == "0xkey" and client.calls == 2

    client = _Client([_api_error(425, {})] * 3)
    assert _place_live_resting(client) is None and client.calls == 3

    client = _Client([_api_error(400, {"error": "invalid post-only order: order crosses book"})])
    assert _place_live_resting(client) is None and client.calls == 1


def test_resting_order_expiration_is_at_least_the_sdk_minimum():
    import datetime
    import time

    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=20)
    client = _Client([])
    assert _place_live_resting(client, expires_at=soon) == "0xkey"
    assert client.expirations[0] >= int(time.time()) + 180

    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)
    client = _Client([])
    _place_live_resting(client, expires_at=later)
    assert client.expirations[0] == int(later.timestamp()) + OrderExecutionService.RESTING_ORDER_EXPIRY_GRACE_SECONDS


class _SigningClient(_Client):
    """A client with the sign and post steps apart (the path of the live bots)."""

    def __init__(self):
        super().__init__([])
        self.threads = []

    def sign_post_only_buy(self, *, asset_id, price, size, expiration):
        import threading
        self.threads.append(threading.current_thread().name)
        return {"signed": True}

    def order_hash(self, signed):
        return "0xhash"

    def post_order(self, signed, http_timings=None):
        self.calls += 1
        if http_timings is not None:
            http_timings.update(new_connections=0, connection_setup_ms=0.0, upload_to_response_headers_ms=12.5)
        return {"success": True, "orderID": "0xkey", "status": "live"}


def test_a_resting_post_runs_on_its_own_threads_and_logs_the_post_ms_split():
    client = _SigningClient()
    executor = OrderExecutionService()
    events = []

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return 0.01

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._get_tick_size = tick
    executor._log_order_event = lambda event, order, mode, **kw: events.append((event, kw))
    order = {"id": "o1", "user_id": "u", "token_id": "T", "expires_at": None}
    assert asyncio.run(executor.place_resting_order(order, 0.5, 5)) == "0xkey"
    assert executor._resting_post_executor._max_workers == executor.RESTING_POST_THREADS == 4
    assert client.threads and all(name.startswith("resting-post") for name in client.threads)
    ack = [kw for event, kw in events if event == "ack"][-1]
    assert {"post_ms", "queue_ms", "sign_ms", "http_ms"} <= set(ack)
    assert ack["queue_ms"] + ack["sign_ms"] + ack["http_ms"] <= ack["post_ms"] + 1e-6
    assert ack["new_connections"] == 0 and ack["upload_to_response_headers_ms"] == 12.5
