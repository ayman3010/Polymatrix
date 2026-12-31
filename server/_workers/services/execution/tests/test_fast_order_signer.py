"""The fast order signer gives the SDK signer's bytes for every wallet type, and the client parts around it."""
import dataclasses
import os
import random
import sys
from decimal import Decimal

import httpx
import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from eth_account import Account  # noqa: E402
from eth_account.messages import _hash_eip191_message, encode_typed_data  # noqa: E402
from polymarket import PRODUCTION  # noqa: E402
from polymarket._internal.actions.orders import orders as sdk_orders  # noqa: E402
from polymarket._internal.actions.orders.typed_data import _build_standard_typed_data  # noqa: E402
from polymarket._internal.actions.orders.types import UnsignedOrder  # noqa: E402
from polymarket._internal.environment import get_environment_config  # noqa: E402
from polymarket._internal.wallet import (  # noqa: E402
    derive_beacon_deposit_wallet_address,
    derive_proxy_wallet_address,
    derive_safe_wallet_address,
    derive_uups_deposit_wallet_address,
    signature_type_for,
)
from polymarket.errors import UserInputError  # noqa: E402

from _clients import clob_trading_client, fast_order_signer, order_http_timing  # noqa: E402
from _clients.clob_trading_client import TradingClient  # noqa: E402

CONDITION = "0x" + "ab" * 32
V1_TOKEN = "27035778824930863744846420414904970620525867716845633200270451995621339535697"
KEY = "0x" + "11" * 32
SIGNER = Account.from_key(KEY).address
DERIVATION = get_environment_config(PRODUCTION).wallet_derivation
WALLETS = {
    "EOA": (None, "EOA", "OWNER"),
    "POLY_PROXY": (derive_proxy_wallet_address(SIGNER, DERIVATION), "POLY_PROXY", "OWNER"),
    "GNOSIS_SAFE": (derive_safe_wallet_address(SIGNER, DERIVATION), "GNOSIS_SAFE", "OWNER"),
    "DEPOSIT_WALLET_UUPS": (derive_uups_deposit_wallet_address(SIGNER, DERIVATION), "DEPOSIT_WALLET", "OWNER"),
    "DEPOSIT_WALLET_BEACON": (derive_beacon_deposit_wallet_address(SIGNER, DERIVATION), "DEPOSIT_WALLET", "OWNER"),
    "DEPOSIT_WALLET_SESSION_KEY": ("0x" + "5e" * 20, "DEPOSIT_WALLET", "SESSION_KEY"),
}
TICKS = (Decimal("0.1"), Decimal("0.01"), Decimal("0.005"), Decimal("0.001"), Decimal("0.0001"))
ORDERS_PER_WALLET = 70


def _client(wallet=None, handler=None):
    client = TradingClient.offline(private_key=KEY, wallet=wallet)
    handler = handler or (lambda request: httpx.Response(404, json={"error": "not stubbed"}))
    for name in ("secure_clob", "clob"):
        getattr(client.sdk._ctx, name)._client = httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://clob.polymarket.com")
    return client


def _random_order(rng):
    tick = rng.choice(TICKS)
    steps = int((1 - tick) / tick) - 1
    cap = tick * rng.randint(1, steps)
    side = rng.choice(("BUY", "SELL"))
    amount = Decimal(rng.randint(100, 50_000)) / 100
    max_spend = amount + Decimal(rng.randint(0, 2_000)) / 100 if side == "BUY" and rng.random() < 0.3 else None
    v2 = rng.random() < 0.3
    token = str(rng.randrange(1, 1 << 40)) if v2 else str(rng.randrange(1 << 200, 1 << 256))
    return dict(tick=tick, neg_risk=rng.random() < 0.5, token=token, side=side, amount=float(amount),
                cap_price=float(cap), max_spend=float(max_spend) if max_spend is not None else None)


def _sign(client, monkeypatch, order, *, fast, salt, timestamp):
    monkeypatch.setattr(clob_trading_client, "FAST_SIGNER", fast)
    monkeypatch.setattr(sdk_orders, "_generate_salt", lambda: salt)
    monkeypatch.setattr(sdk_orders, "_current_timestamp_ms", lambda: timestamp)
    try:
        return client.create_market_order(asset_id=order["token"], side=order["side"], amount=order["amount"],
                                          cap_price=order["cap_price"], max_spend=order["max_spend"])
    except UserInputError as error:
        return error


@pytest.mark.parametrize("name", sorted(WALLETS))
def test_the_fast_signer_gives_the_sdk_signed_order_bytes_for_random_orders(name, monkeypatch):
    """BUY and SELL, every tick grid, many prices and amounts, both neg_risk values, V1 and V2 position ids:
    the fast path and the SDK path give the same SignedOrder (all fields, signature bytes included), and the
    kept order hash is the SDK's order hash and the EIP-712 digest of the standard Order."""
    wallet, wallet_type, signer_type = WALLETS[name]
    client = _client(wallet)
    ctx = client.sdk._ctx
    assert (client.wallet_type, ctx.signer_type) == (wallet_type, signer_type)
    assert client.fast_signer
    rng = random.Random(name)
    signed_count = 0
    for _ in range(ORDERS_PER_WALLET):
        order = _random_order(rng)
        client.preload_market(condition_id=CONDITION, asset_ids=[order["token"], "1"], tick_size=float(order["tick"]),
                              neg_risk=order["neg_risk"])
        client._neg_risk.clear()
        salt, timestamp = rng.randrange(1 << 53), rng.randrange(1_700_000_000_000, 1_900_000_000_000)
        fast = _sign(client, monkeypatch, order, fast=True, salt=salt, timestamp=timestamp)
        sdk = _sign(client, monkeypatch, order, fast=False, salt=salt, timestamp=timestamp)
        if isinstance(sdk, UserInputError):
            assert isinstance(fast, UserInputError) and str(fast) == str(sdk)
            continue
        assert dataclasses.asdict(fast) == dataclasses.asdict(sdk)
        assert fast.signature == sdk.signature and fast.salt == salt and fast.timestamp == timestamp
        kept = client.order_hash(fast)
        assert kept == client.order_hash(sdk)                      # the SDK object is not kept: SDK formula
        config = ctx.environment_config
        v2 = int(order["token"]) < 1 << 40
        exchange = (config.exchange_v3 if v2 else config.neg_risk_exchange if order["neg_risk"]
                    else config.standard_exchange)
        unsigned = UnsignedOrder(chain_id=config.chain_id, exchange_address=exchange, protocol_version="3" if v2 else "2",
                                 **{f: getattr(fast, f) for f in ("builder", "expiration", "maker", "maker_amount",
                                                                  "metadata", "order_type", "salt", "side",
                                                                  "signature_type", "signer", "taker_amount",
                                                                  "timestamp", "token_id")})
        typed = _build_standard_typed_data(unsigned, protocol_version=unsigned.protocol_version)
        assert kept == "0x" + _hash_eip191_message(encode_typed_data(full_message=typed)).hex()
        assert kept == fast_order_signer.order_hash(unsigned)
        signed_count += 1
    assert signed_count >= 60                                      # 6 wallet types: at least 360 orders in all


@pytest.mark.parametrize("name", sorted(WALLETS))
def test_unsigned_orders_with_any_fields_sign_to_the_sdk_bytes(name):
    """Random builder codes, metadata, signature types and both exchanges, signed directly."""
    wallet, _, _ = WALLETS[name]
    client = _client(wallet)
    ctx = client.sdk._ctx
    config = ctx.environment_config
    rng = random.Random("unsigned" + name)
    for _ in range(20):
        v2 = rng.random() < 0.3
        order = UnsignedOrder(
            chain_id=config.chain_id, builder="0x" + rng.randbytes(32).hex(),
            exchange_address=config.exchange_v3 if v2 else rng.choice((config.standard_exchange,
                                                                        config.neg_risk_exchange)),
            expiration=0, maker=ctx.wallet, maker_amount=rng.randrange(1, 10 ** 12), metadata="0x" + rng.randbytes(32).hex(),
            order_type=rng.choice(("FAK", "FOK")), salt=rng.randrange(1 << 53), side=rng.choice(("BUY", "SELL")),
            signature_type=signature_type_for(ctx.wallet_type),
            signer=ctx.wallet if ctx.wallet_type == "DEPOSIT_WALLET" else ctx.signer.address,
            taker_amount=rng.randrange(1, 10 ** 12), timestamp=rng.randrange(1 << 45),
            token_id=str(rng.randrange(1, 1 << 40)) if v2 else str(rng.randrange(1 << 200, 1 << 256)),
            protocol_version="3" if v2 else "2",
        )
        signature, digest = client._fast.sign_unsigned(order)
        assert signature == fast_order_signer.sdk_signature(ctx, order)
        assert digest == fast_order_signer.sdk_order_hash(order)


def test_an_eoa_fast_signature_recovers_to_the_signer():
    client = _client()
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.59)
    digest = bytes.fromhex(client.order_hash(signed)[2:])
    assert Account._recover_hash(digest, signature=signed.signature) == signed.signer == SIGNER


def test_the_fixed_vector_hash_is_the_eip712_digest():
    order = UnsignedOrder(**fast_order_signer._KNOWN_ORDER)
    typed = _build_standard_typed_data(order, protocol_version="2")
    digest = "0x" + _hash_eip191_message(encode_typed_data(full_message=typed)).hex()
    assert digest == fast_order_signer.KNOWN_ORDER_HASH == fast_order_signer.order_hash(order)


def test_a_failed_self_test_turns_the_fast_signer_off_and_the_sdk_signs(monkeypatch, caplog):
    monkeypatch.setattr(fast_order_signer, "KNOWN_ORDER_HASH", "0x" + "00" * 32)
    client = _client()
    assert client._fast is None and not client.fast_signer
    assert "Fast order signer is off" in caplog.text
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.59)
    assert signed.order_type == "FAK" and id(signed) not in client._order_hashes


def test_a_fast_sign_error_falls_back_to_the_sdk_signer(monkeypatch):
    client = _client()
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)

    def broken(draft, post_only=False):
        raise RuntimeError("broken")

    monkeypatch.setattr(client._fast, "sign", broken)
    signed = client.create_market_order(asset_id=V1_TOKEN, side="SELL", amount=10, cap_price=0.3)
    assert signed.maker_amount == 10_000_000 and signed.taker_amount == 3_000_000


def test_the_order_hash_of_a_fast_signed_order_is_kept_and_not_computed_again(monkeypatch):
    client = _client()
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.59)
    expected = fast_order_signer.order_hash(UnsignedOrder(
        chain_id=137, exchange_address=client.sdk._ctx.environment_config.standard_exchange,
        **{f: getattr(signed, f) for f in ("builder", "expiration", "maker", "maker_amount", "metadata", "order_type",
                                           "salt", "side", "signature_type", "signer", "taker_amount", "timestamp",
                                           "token_id")}))

    def recomputed(order):
        raise AssertionError("the order hash was computed again")

    monkeypatch.setattr(clob_trading_client, "sdk_order_hash", recomputed)
    assert client.order_hash(signed) == expected
    for _ in range(clob_trading_client._KEPT_ORDER_HASHES + 5):
        client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.59)
    assert len(client._order_hashes) == clob_trading_client._KEPT_ORDER_HASHES


def test_a_stale_tick_reads_only_the_tick_size_before_the_second_sign():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/tick-size":
            return httpx.Response(200, json={"minimum_tick_size": 0.001})
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler=handler)
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.995)
    assert signed.taker_amount == 5025120 and calls == ["/tick-size"]


def _expire(client, condition_id):
    values = client.sdk._ctx.order_metadata._markets._values
    values[condition_id] = dataclasses.replace(values[condition_id], expires_at=0.0)


def test_refresh_market_cache_gives_an_expired_record_a_fresh_ttl_with_no_request():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler=handler)
    assert client.refresh_market_cache(CONDITION) is False
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01, neg_risk=True)
    _expire(client, CONDITION)
    assert client.refresh_market_cache(CONDITION) is True
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.59)
    assert signed.order_type == "FAK" and calls == []
    assert client.sdk._ctx.order_metadata._markets._values[CONDITION].value.neg_risk is True


def test_refresh_market_tick_reads_the_tick_into_the_record_with_a_fresh_ttl():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/tick-size":
            return httpx.Response(200, json={"minimum_tick_size": 0.001})
        return httpx.Response(404, json={"error": "not stubbed"})

    client = _client(handler=handler)
    assert client.refresh_market_tick(CONDITION) is None and calls == []
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    _expire(client, CONDITION)
    tick, asset_ids = client.refresh_market_tick(CONDITION)
    assert tick == 0.001 and set(asset_ids) == {V1_TOKEN, "2"} and calls == ["/tick-size"]
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.995)
    assert signed.taker_amount == 5025120 and calls == ["/tick-size"]       # no record read in the sign


def test_set_tick_size_writes_the_socket_tick_into_the_cache_with_no_request():
    calls = []
    client = _client(handler=lambda request: calls.append(request.url.path) or httpx.Response(404))
    assert client.set_tick_size(V1_TOKEN, 0.001) is False
    assert V1_TOKEN not in client.sdk._ctx.order_metadata._conditions._values  # no None was cached
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    assert client.set_tick_size(V1_TOKEN, 0.001) is True
    signed = client.create_market_order(asset_id=V1_TOKEN, side="BUY", amount=5, cap_price=0.995)
    assert signed.taker_amount == 5025120 and calls == []


def test_ping_all_reaches_the_order_connection_and_the_public_clob_connection():
    client = TradingClient.offline(private_key=KEY)
    seen = []
    for name in ("secure_clob", "clob"):
        def handler(request, name=name):
            seen.append((name, request.url.path))
            return httpx.Response(200, json=1_761_955_200)
        getattr(client.sdk._ctx, name)._client = httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://clob.polymarket.com")
    client.ping_all()
    assert seen == [("secure_clob", "/time"), ("clob", "/time")]


def test_ping_all_tries_both_connections_before_it_raises():
    client = TradingClient.offline(private_key=KEY)
    seen = []

    def failing(request):
        seen.append("secure_clob")
        raise httpx.ConnectError("refused")

    def answering(request):
        seen.append("clob")
        return httpx.Response(200, json=1)

    client.sdk._ctx.secure_clob._client = httpx.Client(transport=httpx.MockTransport(failing),
                                                       base_url="https://clob.polymarket.com")
    client.sdk._ctx.clob._client = httpx.Client(transport=httpx.MockTransport(answering),
                                                base_url="https://clob.polymarket.com")
    with pytest.raises(Exception):
        client.ping_all()
    assert seen == ["secure_clob", "clob"]


def test_warm_signer_signs_without_a_request_and_keeps_no_order():
    calls = []
    client = _client(handler=lambda request: calls.append(request.url.path) or httpx.Response(404))
    client.preload_market(condition_id=CONDITION, asset_ids=[V1_TOKEN, "2"], tick_size=0.01)
    elapsed_ms = client.warm_signer(V1_TOKEN)
    assert elapsed_ms > 0 and calls == [] and client._order_hashes == {}
    hooks = client.sdk._ctx.secure_clob._client.event_hooks
    assert order_http_timing._request_hook in hooks["request"]
    assert order_http_timing._response_hook in hooks["response"]


def _timing(events, error_type):
    timing = order_http_timing._Timing()
    timing.marks["request_started_at"] = timing.started
    for event in events:
        timing.trace(event, {})
    output = {}
    timing.finish(output, error_type)
    return output


HTTP_EVENTS = ["http11.send_request_headers.started", "http11.send_request_headers.complete",
               "http11.send_request_body.started", "http11.send_request_body.complete",
               "http11.receive_response_headers.started", "http11.receive_response_headers.complete"]


def test_a_rejected_post_with_a_whole_answer_is_not_a_partial_download():
    """A killed FAK: the SDK raises on the status code after the whole body came in."""
    output = _timing(HTTP_EVENTS + ["http11.receive_response_body.started",
                                    "http11.receive_response_body.complete"], "RequestRejectedError")
    assert output["response_download_parse_complete"] is True and "partial_stage" not in output
    assert output["post_complete"] is False and "parse_complete_at" in output


def test_a_cut_answer_download_is_still_a_partial_download():
    output = _timing(HTTP_EVENTS + ["http11.receive_response_body.started", "http11.receive_response_body.failed"],
                     "ReadError")
    assert output["partial_stage"] == "response_download_parse"
    assert output["response_download_parse_complete"] is False


def test_a_good_post_has_its_parse_complete_mark():
    output = _timing(HTTP_EVENTS + ["http11.receive_response_body.started",
                                    "http11.receive_response_body.complete"], None)
    assert output["response_download_parse_complete"] is True and output["parse_complete_at"] >= output[
        "response_headers_at"]
