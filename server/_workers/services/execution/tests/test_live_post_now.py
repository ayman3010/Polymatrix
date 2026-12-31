"""A live FAK order is saved on the exchange's first answer; its settlement hash is stored after the fill."""
import asyncio
import json
import os
import sys

import httpx
import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _clients.clob_trading_client import TradingClient  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402

ANSWER = {"success": True, "errorMsg": "", "orderID": "0xorder", "status": "matched", "tradeIDs": ["t1"],
          "takingAmount": "10", "makingAmount": "5.5"}
TOKEN = "27035778824930863744846420414904970620525867716845633200270451995621339535697"


def _client(polls, posts):
    """An offline TradingClient whose CLOB is a stub: the order post answers with trade ids and no hash, and
    the trade has its settlement hash on the third poll."""
    client = TradingClient.offline(private_key="0x" + "11" * 32)
    client.preload_market(condition_id="0x" + "ab" * 32, asset_ids=[TOKEN, "2"], tick_size=0.01)

    def handler(request):
        if request.method == "POST" and request.url.path == "/order":
            posts.append(json.loads(request.content))
            return httpx.Response(200, json=ANSWER)
        if request.url.path == "/data/trades":
            trade_id = request.url.params["id"]
            polls.append(trade_id)
            row = {"id": trade_id, "status": "MATCHED", "transaction_hash": ""}
            if len(polls) >= 3:
                row = {"id": trade_id, "status": "MINED", "transaction_hash": "0xhash"}
            return httpx.Response(200, json={"data": [row], "next_cursor": "LTE="})
        return httpx.Response(404, json={"error": "not stubbed"})

    client.sdk._ctx.secure_clob._client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://clob.polymarket.com")
    return client


def test_post_order_returns_the_first_answer_in_the_clob_shape():
    polls, posts = [], []
    client = _client(polls, posts)
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.55)
    answer = client.post_order(signed)
    assert answer == {**ANSWER, "transactionsHashes": [], "takingAmount": "10", "makingAmount": "5.5"}
    assert polls == []
    assert posts[0]["orderType"] == "FAK" and posts[0]["order"]["tokenId"] == TOKEN
    assert "postOnly" not in posts[0]


def test_settlement_hashes_poll_until_the_trade_is_mined():
    polls, posts = [], []
    client = _client(polls, posts)
    assert client.settlement_hashes(dict(ANSWER), poll_s=0.0) == ["0xhash"] and polls == ["t1", "t1", "t1"]


class _Orders:
    def __init__(self):
        self.fills, self.hashes = [], []

    def update_future_order_status(self, order_id, status, **fields):
        self.fills.append((order_id, status, fields["trade_hash"], fields["taking_amount"]))
        return True

    def set_trade_hash(self, order_id, trade_hash):
        self.hashes.append((order_id, trade_hash))
        return True

    def claim_live_order(self, order_id):
        return True


def test_live_fill_is_saved_before_the_hash_and_the_hash_follows(monkeypatch):
    """The hash wait is an async loop of short trade reads on the live-io threads (no thread sleeps 30 s)."""
    import threading

    monkeypatch.setattr(OrderExecutionService, "SETTLEMENT_POLL_S", 0.0)
    polls, posts = [], []
    client = _client(polls, posts)
    executor = OrderExecutionService()
    executor.future_orders_service = orders = _Orders()

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def post(**kwargs):
        signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.55)
        return await asyncio.get_running_loop().run_in_executor(None, client.post_order, signed)

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._execute_market_order_with_retries = post
    readers = []
    real_trades = client.get_trades

    def get_trades(params):
        readers.append(threading.current_thread().name)
        return real_trades(params)

    client.get_trades = get_trades
    client.settlement_hashes = None                     # never called: the service runs its own loop

    async def run():
        result = await executor.execute_future_order("o1", {"id": "o1", "user_id": "u", "side": "BUY", "token_id": TOKEN})
        saved_at_return, polls_at_return = list(orders.fills), list(polls)
        await asyncio.gather(*executor._background_tasks)
        return result, saved_at_return, polls_at_return

    result, saved_at_return, polls_at_return = asyncio.run(run())
    fee = 10 * 0.07 * 0.55 * 0.45          # the trade has no legs: priced at the answer's average, fee on top
    assert result == {"success": True, "order_id_clob": "0xorder", "trade_hash": None, "shares": 10.0,
                      "spent": pytest.approx(5.5 + fee), "fee": pytest.approx(fee)}
    # One trades read prices the fill before the save; the wait for the hash comes after the save.
    assert saved_at_return == [("o1", "filled", None, "10.000000")] and polls_at_return == ["t1"]
    assert orders.hashes == [("o1", "0xhash")] and polls == ["t1", "t1", "t1"]
    assert readers and all(name.startswith("live-io") for name in readers)
