"""CLOB trading through the unified Polymarket SDK (`polymarket-client`), with the answer shapes the bots use.

py-clob-client-v2 is deprecated (1.2.1, 2026-10-15). `TradingClient` wraps the SDK's synchronous
`SecureClient` and returns the CLOB's own dict shapes (`orderID`, `takingAmount`, `size_matched`, ...),
so the order path keeps its fill and event logging. `PublicClob` covers the public CLOB reads.

The SDK finds the wallet type (EOA, Proxy, Safe or Deposit Wallet) from the signer and the wallet
address, so no signature type is set here. A Relayer API key is optional: the SDK uses it for
gas-free wallet actions (token approvals, redeem), never for orders.

Some calls use SDK internals (`_ctx`, the order metadata cache, the order draft): the SDK version is pinned
in requirements.txt, and test_trading_client.py checks these calls. Market orders are signed by
fast_order_signer.py (the SDK's draft, a faster signature with the same bytes; test_fast_order_signer.py).
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import os

import requests
from eth_account import Account
from polymarket import PRODUCTION, ApiKeyCreds, RelayerApiKey, SecureClient
from polymarket._internal.actions.orders.context import resolve_order_exchange_address
from polymarket._internal.actions.orders.market import (
    _build_protected_market_order_draft,
    _has_protected_price,
    prepare_market_order_draft_sync,
    validate_market_order_params,
)
from polymarket._internal.actions.orders.market_data import MarketInfo, PlatformFeeInfo
from polymarket._internal.actions.orders.types import UnsignedOrder
from polymarket._internal.environment import get_environment_config
from polymarket._internal.protocol import is_v2_position_id
from polymarket._internal.wallet import classify_account
from polymarket._internal.actions.orders.post import build_post_order_request, parse_order_response
from polymarket.errors import RateLimitError, RequestRejectedError, UserInputError

from .fast_order_signer import FastOrderSigner, sdk_order_hash
from .order_http_timing import capture_order_http, install_order_http_hooks

try:
    from .native_order_sender import NativeOrderSender
    _NATIVE_IMPORT_ERROR = None
except ImportError as _error:  # pycurl not installed: the SDK posts
    NativeOrderSender = None
    _NATIVE_IMPORT_ERROR = _error

logger = logging.getLogger(__name__)

CLOB_HOST = "https://clob.polymarket.com"
SETTLEMENT_POLL_S = 0.25
# Sign orders with the fast signer (same bytes as the SDK signer; see fast_order_signer.py). Off: the SDK signs.
FAST_SIGNER = True
# Post orders over libcurl (native_order_sender.py; same body, headers and errors as the SDK). NATIVE_ORDER_SENDER=0,
# or no pycurl: the SDK posts.
NATIVE_ORDER_SENDER = os.getenv("NATIVE_ORDER_SENDER", "1").strip().lower() not in ("0", "false", "no")
_KEPT_ORDER_HASHES = 64
_WARM_ANSWER = SimpleNamespace(ok=True, order_id="0x0", status="warm", making_amount=Decimal(1),
                               taking_amount=Decimal(2), trade_ids=(), transactions_hashes=())


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _price(value: Any) -> Decimal:
    """A price as a short decimal: 0.30000000000000004 becomes 0.3, so the SDK's tick check sees 0.3."""
    return Decimal(str(round(float(value), 6)))


def _amount(value: Any) -> str:
    """An order amount as the CLOB writes it (plain decimal string)."""
    return format(value, "f") if isinstance(value, Decimal) else str(value)


def error_status(error: BaseException) -> Optional[int]:
    """HTTP status of a rejected CLOB request, from the SDK or from requests."""
    if isinstance(error, RequestRejectedError):
        return error.status
    if isinstance(error, RateLimitError):
        return 429
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None)


class TradingClient:
    """One account's authenticated CLOB client."""

    def __init__(self, sdk: SecureClient):
        self.sdk = sdk
        # neg_risk per asset, kept when an order is signed: the order hash then needs no market read.
        self._neg_risk: Dict[str, bool] = {}
        # The fast signer, after its self-test against the SDK signer; None: the SDK signs.
        self._fast: Optional[FastOrderSigner] = FastOrderSigner.create(sdk._ctx)
        # Order hashes of the last signed orders, by id() of the signed order (the entry keeps the order alive).
        self._order_hashes: Dict[int, Tuple[Any, str]] = {}
        self._order_hashes_lock = threading.Lock()
        # The order sender over libcurl; None: the SDK posts.
        self._native: Optional[Any] = None
        if NATIVE_ORDER_SENDER and NativeOrderSender is None:
            logger.warning("Native order sender is on but cannot load (%s); the SDK posts orders "
                           "(install pycurl from server/requirements.txt)", _NATIVE_IMPORT_ERROR)
        elif NATIVE_ORDER_SENDER:
            try:
                self._native = NativeOrderSender(sdk._ctx.secure_clob)
            except Exception:
                logger.exception("Native order sender not available; the SDK posts orders")

    @property
    def native_sender(self) -> bool:
        return self._native is not None

    @classmethod
    def create(
        cls,
        *,
        private_key: str,
        wallet: Optional[str] = None,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        api_passphrase: Optional[str] = None,
        relayer_api_key: Optional[str] = None,
        relayer_api_key_address: Optional[str] = None,
    ) -> "TradingClient":
        """Sign in: derive (or reuse) the CLOB API key with the private key and resolve the wallet.

        `wallet` is the Polymarket account wallet (the old `funder` address). Without it, the signer
        trades as an EOA.
        """
        credentials = None
        if api_key and api_secret and api_passphrase:
            credentials = ApiKeyCreds.model_validate(
                {"apiKey": api_key, "secret": api_secret, "passphrase": api_passphrase}
            )
        relayer = None
        if relayer_api_key and relayer_api_key_address:
            relayer = RelayerApiKey(key=relayer_api_key, address=relayer_api_key_address)
        if not wallet:
            # No account wallet: trade from the signer itself (EOA), as before. The SDK would otherwise
            # deploy a new Deposit Wallet through the relayer.
            wallet = Account.from_key(private_key).address
        sdk = SecureClient.create(
            private_key=private_key,
            wallet=wallet,
            credentials=credentials,
            api_key=relayer,
            logger=logger,
        )
        return cls(sdk)

    @classmethod
    def offline(cls, *, private_key: str, wallet: Optional[str] = None) -> "TradingClient":
        """A client that signs without any sign-in request (tests and signing benchmarks; posts fail)."""
        config = get_environment_config(PRODUCTION)
        signer = Account.from_key(private_key)
        wallet = wallet or signer.address
        account = classify_account(signer=signer.address, wallet=wallet, config=config.wallet_derivation)
        credentials = ApiKeyCreds.model_validate({"apiKey": "offline", "secret": "b2ZmbGluZQ==", "passphrase": "offline"})
        sdk = SecureClient._construct_for_wallet(
            signer=signer, wallet=wallet, wallet_type=account.wallet_type, signer_type=account.signer_type,
            environment=PRODUCTION, config=config, credentials=credentials, api_key=None, logger=logger,
            on_rate_limit_update=None,
        )
        return cls(sdk)

    def preload_market(self, *, condition_id: str, asset_ids: Sequence[str], tick_size: float,
                       fee_rate: float = 0.07, fee_exponent: float = 1.0, neg_risk: bool = False) -> None:
        """Put a market's order metadata into the SDK cache without a request."""
        ctx = self.sdk._ctx
        info = MarketInfo(
            fee_info=PlatformFeeInfo(rate=_decimal(fee_rate), exponent=_decimal(fee_exponent)),
            neg_risk=neg_risk, tick_size=_decimal(tick_size), token_ids=frozenset(str(a) for a in asset_ids),
        )
        ctx.order_metadata._markets.set(condition_id, info)
        for asset_id in asset_ids:
            ctx.order_metadata._conditions.set(str(asset_id), condition_id)

    @property
    def fast_signer(self) -> bool:
        """True when orders are signed by the fast signer (its self-test passed and FAST_SIGNER is on)."""
        return FAST_SIGNER and self._fast is not None

    @property
    def wallet(self) -> str:
        return str(self.sdk.wallet)

    @property
    def wallet_type(self) -> str:
        return str(self.sdk.wallet_type)

    # --- Market metadata (the SDK's cache: tick size, fee terms, neg risk, assets) ---

    def warm_market(self, condition_id: str) -> Any:
        """Load a market's order metadata into the SDK cache, so the first order skips two lookups."""
        ctx = self.sdk._ctx
        meta = ctx.order_metadata
        info = meta._load_market(ctx, condition_id=condition_id)
        meta._markets.set(condition_id, info)
        return info

    def refresh_market_cache(self, condition_id: str) -> bool:
        """Set the cached market record again with a fresh 10-minute TTL, from the record in the cache (no request).

        The SDK reloads an expired record inside `create_market_order` (a blocking `GET /clob-markets` before
        the sign). Call this at each window open and every few minutes. False: the market is not cached."""
        cached = self._cached_market(condition_id)
        if cached is None:
            return False
        self.sdk._ctx.order_metadata._markets.set(condition_id, cached)
        return True

    def refresh_market_tick(self, condition_id: str) -> Optional[Tuple[float, Tuple[str, ...]]]:
        """Read the tick size of a cached market now (`GET /tick-size` for one of its assets) and write it into
        the record, with a fresh TTL: refresh_market_cache alone would keep an old tick for the life of the
        record. (tick, asset ids); None when the market is not cached."""
        cached = self._cached_market(condition_id)
        if cached is None or not cached.token_ids:
            return None
        asset_ids = tuple(sorted(str(asset_id) for asset_id in cached.token_ids))
        return self.tick_size(asset_ids[0]), asset_ids

    def set_tick_size(self, asset_id: str, tick_size: float) -> bool:
        """Write a tick size from the market socket (`tick_size_change`) into the SDK cache (no request).

        False: the asset's market is not cached."""
        meta = self.sdk._ctx.order_metadata
        condition_id = self._cached_condition(str(asset_id))
        cached = self._cached_market(condition_id) if condition_id is not None else None
        if cached is None:
            return False
        meta._markets.set(condition_id, dataclasses.replace(cached, tick_size=_decimal(tick_size)))
        return True

    def _cached_market(self, condition_id: str) -> Optional[MarketInfo]:
        """The cached market record, also after its TTL (the SDK would load it again)."""
        entry = self.sdk._ctx.order_metadata._markets._values.get(condition_id)
        return entry.value if entry is not None else None

    def _cached_condition(self, asset_id: str) -> Optional[str]:
        """The cached condition id of an asset (no request; `_conditions.get` would cache a None)."""
        entry = self.sdk._ctx.order_metadata._conditions._values.get(asset_id)
        return entry.value if entry is not None else None

    def fee_terms(self, asset_id: str) -> Tuple[float, float]:
        """(rate, exponent) of the asset's taker fee, from the SDK's market record (`/clob-markets` fd, cached).

        The fee per share is rate x (p x (1 - p)) ** exponent; a market with no fd has rate 0 (no fee)."""
        ctx = self.sdk._ctx
        info = ctx.order_metadata.resolve_market(ctx, token_id=str(asset_id)).fee_info
        return float(info.rate), float(info.exponent)

    def tick_size(self, asset_id: str) -> float:
        """The asset's tick size now (`GET /tick-size`), also written into the SDK's market cache.

        The tick shrinks to 0.001 near 0 and 1 during a market; the market record (`/clob-markets`, which
        the SDK caches for 10 minutes) can still show 0.01 then, and the SDK would refuse a 0.995 price.
        """
        ctx = self.sdk._ctx
        meta = ctx.order_metadata
        asset_id = str(asset_id)
        tick = _decimal((ctx.clob.get_json("/tick-size", params={"token_id": asset_id}) or {})["minimum_tick_size"])
        condition_id = self._cached_condition(asset_id)
        info = self._cached_market(condition_id) if condition_id is not None else None
        if info is None:
            info = meta.resolve_market(ctx, token_id=asset_id)
            condition_id = self._cached_condition(asset_id)
        if condition_id is not None:                # also a fresh TTL: the sign after this reads no market record
            meta._markets.set(condition_id, dataclasses.replace(info, tick_size=tick))
        return float(tick)

    # --- Orders ---

    def create_market_order(
        self,
        *,
        asset_id: str,
        side: str,
        amount: float,
        cap_price: float,
        max_spend: Optional[float] = None,
        order_type: str = "FAK",
    ) -> Any:
        """Sign a market order. BUY: `amount` USDC at most `cap_price`. SELL: `amount` shares at least `cap_price`."""
        signed = self._with_fresh_tick(asset_id, lambda: self._sign_market_order(
            asset_id=asset_id, side=side, amount=amount, cap_price=cap_price, max_spend=max_spend,
            order_type=order_type,
        ))
        self._keep_neg_risk(str(asset_id))
        return signed

    def _keep_neg_risk(self, asset_id: str) -> None:
        """Keep the market's neg_risk once, while its record is fresh from the signing (a cache hit): the SDK's
        record expires after 10 minutes, and order_hash must not read the network after a failed post."""
        if is_v2_position_id(asset_id) or asset_id in self._neg_risk:
            return                                  # a V2 position id has one exchange, whatever neg_risk is
        ctx = self.sdk._ctx
        self._neg_risk[asset_id] = bool(ctx.order_metadata.resolve_market(ctx, token_id=asset_id).neg_risk)

    def _sign_market_order(self, *, asset_id, side, amount, cap_price, max_spend, order_type) -> Any:
        if FAST_SIGNER and self._fast is not None:
            return self._fast_sign_market_order(asset_id=asset_id, side=side, amount=amount, cap_price=cap_price,
                                                max_spend=max_spend, order_type=order_type)
        if side == "BUY":
            return self.sdk.create_market_order(
                asset_id=str(asset_id), side="BUY", amount=_decimal(amount),
                max_price=_price(cap_price),
                max_spend=_decimal(max_spend) if max_spend is not None else None,
                order_type=order_type,
            )
        return self.sdk.create_market_order(
            asset_id=str(asset_id), side="SELL", shares=_decimal(amount),
            min_price=_price(cap_price), order_type=order_type,
        )

    def _fast_sign_market_order(self, *, asset_id, side, amount, cap_price, max_spend, order_type) -> Any:
        """The SDK's validation and order draft (amounts, rounding, price checks), signed by the fast signer."""
        if side == "BUY":
            params = validate_market_order_params(
                asset_id=str(asset_id), side="BUY", amount=_decimal(amount), max_price=_price(cap_price),
                max_spend=_decimal(max_spend) if max_spend is not None else None, order_type=order_type,
            )
        else:
            params = validate_market_order_params(
                asset_id=str(asset_id), side="SELL", shares=_decimal(amount), min_price=_price(cap_price),
                order_type=order_type,
            )
        draft = self._market_order_draft(params)
        try:
            signed, digest = self._fast.sign(draft)
        except Exception:
            logger.exception("Fast order signer failed; the SDK signs this order")
            return self.sdk._sign_order(draft, post_only=False)
        with self._order_hashes_lock:
            self._order_hashes[id(signed)] = (signed, digest)
            while len(self._order_hashes) > _KEPT_ORDER_HASHES:
                self._order_hashes.pop(next(iter(self._order_hashes)))
        return signed

    def _market_order_draft(self, params: Any) -> Any:
        """The SDK's market order draft, without its forced market record read on a tick error.

        On a tick error the SDK reads `/clob-markets` again, which can still show the old tick; the caller
        (`_with_fresh_tick`) reads `GET /tick-size` in its place. Any other error takes the SDK's own path."""
        ctx = self.sdk._ctx
        if not _has_protected_price(params):
            return prepare_market_order_draft_sync(ctx, params)
        meta = ctx.order_metadata
        metadata = meta.resolve_market(ctx, token_id=params.asset_id)
        builder_rate = (meta.resolve_builder_taker_fee_rate(ctx, builder_code=params.builder_code)
                        if params.side == "BUY" and params.max_spend is not None else Decimal(0))
        try:
            return _build_protected_market_order_draft(ctx, params, metadata=metadata,
                                                       builder_taker_fee_rate=builder_rate)
        except UserInputError as error:
            if "tick size" in str(error).lower():
                raise
        return prepare_market_order_draft_sync(ctx, params)

    def order_hash(self, signed_order: Any) -> str:
        """The exchange's EIP-712 hash of a signed order (the CTF Exchange order hash, which the CLOB answers as
        `orderID`). Known before the post, so an order whose answer is lost can still be read back by its id."""
        kept = self._order_hashes.get(id(signed_order))
        if kept is not None and kept[0] is signed_order:
            return kept[1]                          # computed by the fast signer when it signed the order
        ctx = self.sdk._ctx
        asset_id = str(signed_order.token_id)
        v2 = is_v2_position_id(asset_id)
        version = "3" if v2 else "2"
        neg_risk = False if v2 else self._neg_risk.get(asset_id)
        if neg_risk is None:                        # signed elsewhere: read the market record
            neg_risk = ctx.order_metadata.resolve_market(ctx, token_id=asset_id).neg_risk
        order = UnsignedOrder(
            chain_id=ctx.environment_config.chain_id, builder=signed_order.builder,
            exchange_address=resolve_order_exchange_address(ctx.environment_config, asset_id=asset_id,
                                                            neg_risk=neg_risk),
            expiration=signed_order.expiration, maker=signed_order.maker, maker_amount=signed_order.maker_amount,
            metadata=signed_order.metadata, order_type=signed_order.order_type, salt=signed_order.salt,
            side=signed_order.side, signature_type=signed_order.signature_type, signer=signed_order.signer,
            taker_amount=signed_order.taker_amount, timestamp=signed_order.timestamp, token_id=asset_id,
            protocol_version=version,
        )
        return sdk_order_hash(order)

    def post_order(self, signed_order: Any, *, http_timings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Post a signed order; return the CLOB answer at once (no wait for the settlement hashes)."""
        if self._native is not None:
            # The SDK's post_order, with the send on libcurl: its request body, its answer parser.
            path, payload = build_post_order_request(signed_order, owner_api_key=self.sdk._ctx.credentials.key)
            timings = http_timings          # takers and post-only makers alike (resting posts since 2026-11-15)
            return self._answer(parse_order_response(self._native.post_json(path, payload, http_timings=timings)))
        if http_timings is not None and signed_order.order_type in ("FAK", "FOK"):
            try:
                with capture_order_http(self.sdk, http_timings):
                    return self._answer(self.sdk.post_order(signed_order))
            finally:
                http_timings["sender"] = "sdk"
        return self._answer(self.sdk.post_order(signed_order))

    def place_post_only_buy(self, *, asset_id: str, price: float, size: float, expiration: Optional[int]) -> Dict[str, Any]:
        """Rest a post-only BUY (GTD with `expiration`, else GTC)."""
        return self.post_order(self.sign_post_only_buy(asset_id=asset_id, price=price, size=size,
                                                       expiration=expiration))

    def sign_post_only_buy(self, *, asset_id: str, price: float, size: float, expiration: Optional[int]) -> Any:
        """The signed post-only BUY of place_post_only_buy, not posted: its order_hash is known before the post."""
        return self._with_fresh_tick(asset_id, lambda: self.sdk.create_limit_order(
            asset_id=str(asset_id), price=_price(price), size=_decimal(size), side="BUY",
            post_only=True, expiration=expiration or None,
        ))

    def _with_fresh_tick(self, asset_id: str, sign: Any) -> Any:
        """Sign; if the SDK's cached tick size refuses the price, read the tick size once and sign again."""
        try:
            return sign()
        except UserInputError as error:
            if "tick size" not in str(error).lower():
                raise
            self.tick_size(asset_id)
            return sign()

    def get_order(self, order_id: str) -> Dict[str, Any]:
        """The CLOB's order record (`size_matched`, `price`, `status`, ...), also for a filled order."""
        return self.sdk._ctx.secure_clob.get_json(f"/data/order/{order_id}") or {}

    def cancel_order(self, order_id: str) -> Any:
        return self.sdk.cancel_order(order_id=str(order_id))

    # The SDK refuses a cancel-multiple request of more ids than this (polymarket-client 0.14, DELETE /orders).
    CANCEL_BATCH_MAX = 3000

    def cancel_orders(self, order_ids: Sequence[str]) -> Any:
        """Cancel several open orders in ONE request (DELETE /orders). The answer names each id in `canceled` or
        `not_canceled`, as cancel_order."""
        ids = [str(i) for i in order_ids]
        if len(ids) > self.CANCEL_BATCH_MAX:
            raise ValueError(f"cancel_orders: {len(ids)} ids, max {self.CANCEL_BATCH_MAX} per request")
        return self.sdk.cancel_orders(order_ids=ids)

    def settlement_hashes(self, response: Dict[str, Any], *, timeout_s: float = 30.0,
                          poll_s: float = SETTLEMENT_POLL_S) -> List[str]:
        """Settlement hashes of the fills in a post answer: poll each trade until it has a hash.

        A hash counts once the trade is MINED (the SDK's own wait holds on until CONFIRMED). A FAILED trade
        gives no hash. Returns the hashes found by the timeout.
        """
        hashes = [str(h) for h in response.get("transactionsHashes") or []]
        pending = [str(t) for t in dict.fromkeys(response.get("tradeIDs") or [])]
        deadline = time.monotonic() + timeout_s
        while pending:
            for trade_id in list(pending):
                page = self.sdk._ctx.secure_clob.get_json("/data/trades", params={"id": trade_id}) or {}
                for row in page.get("data") or []:
                    if str(row.get("id")) != trade_id:
                        continue
                    if row.get("status") == "FAILED":
                        pending.remove(trade_id)
                    elif row.get("transaction_hash"):
                        hashes.append(str(row["transaction_hash"]))
                        pending.remove(trade_id)
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(poll_s)
        return list(dict.fromkeys(hashes))

    # --- Account ---

    def collateral_balance(self) -> float:
        """pUSD balance in USD."""
        return self.sdk.get_balance_allowance(asset_type="COLLATERAL").balance / 1_000_000

    def get_trades(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """All of the account's CLOB trades that match `params` (raw CLOB rows)."""
        clean = {k: str(v) for k, v in params.items() if v is not None}
        rows: List[Dict[str, Any]] = []
        cursor = "MA=="
        while cursor and cursor != "LTE=":
            page = self.sdk._ctx.secure_clob.get_json("/data/trades", params={**clean, "next_cursor": cursor}) or {}
            rows.extend(page.get("data") or [])
            cursor = page.get("next_cursor")
        return rows

    @property
    def relays(self) -> bool:
        """True when the SDK can send gas-free wallet actions (a Proxy or Deposit Wallet with a Relayer API key)."""
        return self.wallet_type in ("POLY_PROXY", "DEPOSIT_WALLET") and self.sdk._ctx.api_key is not None

    def redeem(self, condition_id: str) -> str:
        """Redeem a resolved market's positions through the relayer; waits for the outcome, returns the tx hash."""
        outcome = self.sdk.redeem_positions(condition_id=condition_id).wait()
        return str(outcome.transaction_hash)

    def ping(self) -> Any:
        """One light request on the order connection (`GET /time`), to keep it open."""
        return self.sdk._ctx.secure_clob.get_json("/time")

    def ping_all(self) -> None:
        """`GET /time` on the order connection and on the SDK's public CLOB connection (market record and tick
        reads), so a record reload never opens a new TLS connection. Raises the first error, after both."""
        ctx = self.sdk._ctx
        first_error: Optional[BaseException] = None
        for transport in (ctx.secure_clob, ctx.clob):
            try:
                transport.get_json("/time")
            except Exception as error:
                first_error = first_error or error
        if self._native is not None:
            self._native.warm()                     # the order connections themselves
        if first_error is not None:
            raise first_error

    def warm_signer(self, asset_id: str) -> float:
        """Sign one BUY that is never posted, hash it and parse one answer: the first live order then runs warm
        code. Uses the cached market record of `asset_id` (preload or warm the market first). Returns ms."""
        started = time.perf_counter()
        signed = self.create_market_order(asset_id=str(asset_id), side="BUY", amount=1, cap_price=0.5)
        self.order_hash(signed)
        with self._order_hashes_lock:
            self._order_hashes.pop(id(signed), None)
        self._answer(_WARM_ANSWER)
        install_order_http_hooks(self.sdk)
        return (time.perf_counter() - started) * 1000

    def close(self) -> None:
        if self._native is not None:
            self._native.close()
        self.sdk.close()

    @staticmethod
    def _answer(response: Any) -> Dict[str, Any]:
        if getattr(response, "ok", False):
            return {
                "success": True,
                "orderID": str(response.order_id),
                "status": response.status,
                "makingAmount": _amount(response.making_amount),
                "takingAmount": _amount(response.taking_amount),
                "tradeIDs": list(response.trade_ids),
                "transactionsHashes": [str(h) for h in response.transactions_hashes],
                "errorMsg": "",
            }
        return {"success": False, "errorMsg": getattr(response, "message", ""), "code": getattr(response, "code", None)}


class PublicClob:
    """Public CLOB reads over one keep-alive HTTP session."""

    def __init__(self, host: str = CLOB_HOST, timeout: float = 10.0, session: Optional[requests.Session] = None):
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": "polymarket-profiler/0.1"})

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        r = self.http.get(f"{self.host}{path}", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def get_server_time(self) -> Any:
        return self._get("/time")

    def get_clob_market_info(self, condition_id: str) -> Dict[str, Any]:
        return self._get(f"/clob-markets/{condition_id}") or {}

    def get_tick_size(self, asset_id: str) -> float:
        return float((self._get("/tick-size", {"token_id": asset_id}) or {}).get("minimum_tick_size", 0.01))

    def get_book(self, asset_id: str) -> Dict[str, Any]:
        return self._get("/book", {"token_id": asset_id}) or {}

    def get_markets(self, next_cursor: Optional[str] = None) -> Dict[str, Any]:
        return self._get("/markets", {"next_cursor": next_cursor} if next_cursor else None) or {}


__all__: Sequence[str] = ["CLOB_HOST", "PublicClob", "TradingClient", "error_status"]
