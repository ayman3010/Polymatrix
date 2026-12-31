"""TradingClient on the unified SDK: order payloads, answers, tick size refresh and the SDK internals it uses."""
import json
import os
import sys
import time

import httpx
import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from polymarket.errors import RequestRejectedError  # noqa: E402

from _clients.clob_trading_client import TradingClient  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402

TOKEN = "27035778824930863744846420414904970620525867716845633200270451995621339535697"
CONDITION = "0x" + "ab" * 32
MARKET = {"t": [{"t": TOKEN, "o": "Up"}, {"t": "2", "o": "Down"}], "c": CONDITION, "mos": 5, "mts": 0.01,
          "nr": False, "fd": {"r": 0.07, "e": 1, "to": True}}


def _client(handler):
    client = TradingClient.offline(private_key="0x" + "11" * 32)
    for name in ("secure_clob", "clob"):
        getattr(client.sdk._ctx, name)._client = httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://clob.polymarket.com")
    return client


def test_warm_market_fills_the_sdk_cache_and_tick_size_overrides_it():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == f"/clob-markets/{CONDITION}":
            return httpx.Response(200, json=MARKET)
        if request.url.path == "/tick-size":
            return httpx.Response(200, json={"minimum_tick_size": 0.001})
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler)
    info = client.warm_market(CONDITION)
    assert float(info.tick_size) == 0.01 and TOKEN in info.asset_ids
    # A 0.995 bid fits the 0.001 tick near the edge; the cached market record still says 0.01.
    assert client.tick_size(TOKEN) == 0.001
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.995)
    assert signed.order_type == "FAK" and calls == [f"/clob-markets/{CONDITION}", "/tick-size"]


def test_fee_terms_come_from_the_market_record_and_a_market_without_fd_has_no_fee():
    markets = {CONDITION: MARKET, "0x" + "cd" * 32: {**{k: v for k, v in MARKET.items() if k != "fd"},
                                                     "t": [{"t": "3", "o": "Up"}, {"t": "4", "o": "Down"}]}}

    def handler(request):
        if request.url.path.startswith("/clob-markets/"):
            return httpx.Response(200, json=markets[request.url.path.rsplit("/", 1)[1]])
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler)
    client.warm_market(CONDITION)
    client.warm_market("0x" + "cd" * 32)
    assert client.fee_terms(TOKEN) == (0.07, 1.0)
    assert client.fee_terms("3")[0] == 0.0


def test_the_order_hash_is_the_digest_the_order_is_signed_over():
    """The hash is the EIP-712 digest of the SDK's own typed data (an EOA signs exactly it), so it is the
    exchange's order hash: the id the CLOB answers, known before the post."""
    from eth_account import Account
    from eth_account.messages import _hash_eip191_message, encode_typed_data
    from polymarket._internal.actions.orders.context import resolve_order_exchange_address
    from polymarket._internal.actions.orders.typed_data import build_order_typed_data
    from polymarket._internal.actions.orders.types import UnsignedOrder

    client = _client(lambda request: httpx.Response(404, json={"error": "not stubbed"}))
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.59)
    order_hash = client.order_hash(signed)
    ctx = client.sdk._ctx
    fields = {k: getattr(signed, k) for k in ("builder", "expiration", "maker", "maker_amount", "metadata",
                                              "order_type", "salt", "side", "signature_type", "signer",
                                              "taker_amount", "timestamp")}
    unsigned = UnsignedOrder(chain_id=ctx.environment_config.chain_id, token_id=TOKEN, **fields,
                             exchange_address=resolve_order_exchange_address(ctx.environment_config,
                                                                             asset_id=TOKEN, neg_risk=False))
    digest = _hash_eip191_message(encode_typed_data(full_message=build_order_typed_data(unsigned)))
    assert order_hash == "0x" + digest.hex() and len(order_hash) == 66
    assert Account._recover_hash(digest, signature=signed.signature) == signed.signer
    other = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.59)
    assert client.order_hash(other) != order_hash                   # each order has its own salt


def test_a_post_only_bid_is_signed_before_its_post_so_its_hash_is_known():
    """A resting bid whose post answer is lost is read back by this hash: it is the digest the bid is signed over."""
    from eth_account import Account

    client = _client(lambda request: httpx.Response(404, json={"error": "not stubbed"}))
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.sign_post_only_buy(asset_id=TOKEN, price=0.49, size=10, expiration=int(time.time()) + 400)
    order_hash = client.order_hash(signed)
    assert order_hash.startswith("0x") and len(order_hash) == 66
    assert Account._recover_hash(bytes.fromhex(order_hash[2:]), signature=signed.signature) == signed.signer


def test_the_order_hash_reads_no_market_record_after_the_signing(monkeypatch):
    """The market record expires 10 minutes after it is read, and a failed post can cross that time: the hash then
    uses the neg_risk kept at the signing, with no network read while the CLOB fails."""
    client = _client(lambda request: httpx.Response(404, json={"error": "not stubbed"}))
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.59)
    expected = client.order_hash(signed)
    meta = client.sdk._ctx.order_metadata

    def expired(ctx, *, token_id):
        raise AssertionError("the market record was read again")

    monkeypatch.setattr(meta, "resolve_market", expired)
    assert client.order_hash(signed) == expected


@pytest.mark.parametrize("answer, may_have_landed", [
    (httpx.ReadTimeout("timed out"), True), (httpx.RemoteProtocolError("server disconnected"), True),
    (httpx.Response(504, text="Gateway Timeout"), True), (httpx.Response(200, text="<html>"), True),
    (httpx.ConnectError("connection refused"), False), (httpx.ConnectTimeout("connect timed out"), False),
    (httpx.Response(429, json={"error": "rate limited"}), False),
    (httpx.Response(400, json={"error": "invalid signature"}), False)])
def test_the_errors_a_post_raises_are_read_as_landed_or_surely_refused(answer, may_have_landed):
    """The SDK's own errors for each failed post: only a sure refusal (no connection, a 429, a 4xx) says the
    exchange has no order; the order of any other is read back by its hash."""
    def handler(request):
        if request.url.path == "/order":
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler)
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.59)
    with pytest.raises(Exception) as raised:
        client.post_order(signed)
    assert OrderExecutionService._post_may_have_landed(raised.value) is may_have_landed


def test_a_stale_cached_tick_is_refreshed_once_before_signing():
    def handler(request):
        if request.url.path == f"/clob-markets/{CONDITION}":
            return httpx.Response(200, json=MARKET)  # the SDK's own refresh: the record still says 0.01
        if request.url.path == "/tick-size":
            return httpx.Response(200, json={"minimum_tick_size": 0.001})
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler)
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=TOKEN, side="BUY", amount=5, cap_price=0.995)
    assert signed.taker_amount == 5025120  # 5 / 0.995 shares on the 0.001 tick grid


def test_post_only_buy_payload_and_answers():
    posts = []
    answers = [
        httpx.Response(200, json={"success": True, "errorMsg": "", "orderID": "0xk", "status": "live",
                                  "takingAmount": "", "makingAmount": "", "tradeIDs": []}),
        httpx.Response(200, json={"success": False, "errorMsg": "invalid post-only order: order crosses book",
                                  "orderID": "", "status": "", "takingAmount": "", "makingAmount": ""}),
        httpx.Response(425, json={"error": "too early"}, headers={"Retry-After": "2"}),
    ]

    def handler(request):
        posts.append(json.loads(request.content))
        return answers.pop(0)

    client = _client(handler)
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    expiration = int(time.time()) + 400
    live = client.place_post_only_buy(asset_id=TOKEN, price=0.49, size=10, expiration=expiration)
    assert live["success"] and live["orderID"] == "0xk" and live["status"] == "live"
    assert posts[0]["postOnly"] is True and posts[0]["orderType"] == "GTD"
    assert posts[0]["order"]["expiration"] == str(expiration) and posts[0]["order"]["side"] == "BUY"
    crossed = client.place_post_only_buy(asset_id=TOKEN, price=0.49, size=10, expiration=expiration)
    assert crossed == {"success": False, "errorMsg": "invalid post-only order: order crosses book",
                       "code": "post_only_would_cross"}
    with pytest.raises(RequestRejectedError) as raised:
        client.place_post_only_buy(asset_id=TOKEN, price=0.49, size=10, expiration=None)
    assert OrderExecutionService._venue_pause(raised.value) == ("engine_restart", 2.0)
    assert posts[2]["orderType"] == "GTC"


def test_sell_market_order_and_order_record():
    def handler(request):
        if request.url.path == "/data/order/0xk":
            return httpx.Response(200, json={"id": "0xk", "size_matched": "3", "price": "0.49", "status": "LIVE"})
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler)
    client.preload_market(condition_id=CONDITION, asset_ids=[TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=TOKEN, side="SELL", amount=10, cap_price=0.3)
    assert signed.side == "SELL" and signed.maker_amount == 10_000_000 and signed.taker_amount == 3_000_000
    assert client.get_order("0xk")["size_matched"] == "3"


def test_a_deposit_wallet_redeems_through_the_relayer_and_needs_a_relayer_key():
    from types import SimpleNamespace
    from _clients.polymarket_api_service import PolymarketAPIService

    redeemed = []
    wallet = SimpleNamespace(wallet="0xdw", wallet_type="DEPOSIT_WALLET", relays=True,
                             redeem=lambda cid: redeemed.append(cid) or f"0xtx{len(redeemed)}")
    api = object.__new__(PolymarketAPIService)
    api._load_redeem_user_context = lambda user_id: {"private_key": "0x" + "11" * 32, "holder_address": "0xdw"}
    api._get_redeemable_condition_ids = lambda holder, timeout: ["0xc1", "0xc2"]
    api.get_authenticated_clob_client = lambda user_id: wallet

    result = api.redeem_all_positions("u1")
    assert redeemed == ["0xc1", "0xc2"] and result["transactions"] == ["0xtx1", "0xtx2"]
    assert result["success"] and result["total_redeemed"] == 2 and not result["errors"]

    wallet.relays = False
    result = api.redeem_all_positions("u1")
    assert not result["success"] and "Relayer API key" in result["errors"][0] and redeemed == ["0xc1", "0xc2"]

    client = TradingClient.offline(private_key="0x" + "11" * 32)
    assert client.wallet_type == "EOA" and not client.relays
