"""Fast EIP-712 order signing, with the same output as the SDK signer (polymarket-client 0.14.0).

The SDK signs each order with `eth_account.sign_typed_data`, which parses the types and encodes the domain
again for each order (most of the cost of `create_market_order`). This module uses the SDK's own unsigned
order (amounts, salt, timestamp), then hashes it with precomputed type hashes and domain separators, and
signs the 32-byte digest with libsecp256k1 (coincurve), else eth_keys. RFC 6979 makes the signature
deterministic, so the bytes are identical to the SDK signature (the tests check this).

Wallet types:
- EOA (0), POLY_PROXY (1), GNOSIS_SAFE (2): a signature over the Order digest.
- DEPOSIT_WALLET (3): a signature over the ERC-7739 `TypedDataSign` digest (the Order nested in the
  deposit wallet's domain), plus the SDK trailer (app domain separator, contents hash, contents type and
  its length). A session key also wraps that signature (signer id, zero word, ABI bytes, magic suffix).

The order hash (the CLOB `orderID`) is the standard Order digest for every wallet type.
`FastOrderSigner.create` runs a self-test against the SDK signer and a fixed vector, and gives None on a
mismatch: the caller then signs with the SDK.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

from eth_utils.crypto import keccak
from polymarket._internal.actions.orders.orders import create_signed_order, create_unsigned_order
from polymarket._internal.actions.orders.typed_data import (
    _ORDER_TYPE_STRING,
    _app_domain_separator,
    _order_contents_hash,
    build_order_signature,
    build_order_typed_data,
)
from polymarket._internal.actions.orders.types import BYTES32_ZERO, OrderDraft, UnsignedOrder
from polymarket._internal.wallet import wrap_deposit_wallet_signature
from polymarket.types import HexString

try:
    import coincurve
except ImportError:  # pragma: no cover - the pinned requirements install coincurve
    coincurve = None
    from eth_keys import keys as _eth_keys

logger = logging.getLogger(__name__)

_DOMAIN_TYPE_HASH = keccak(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
_PROTOCOL_NAME_HASH = keccak(b"Polymarket CTF Exchange")
_ORDER_TYPE_HASH = keccak(_ORDER_TYPE_STRING.encode("utf-8"))
_TYPED_DATA_SIGN_TYPE_HASH = keccak(
    b"TypedDataSign(Order contents,string name,string version,uint256 chainId,address verifyingContract,"
    b"bytes32 salt)" + _ORDER_TYPE_STRING.encode("utf-8")
)
_DEPOSIT_WALLET_NAME_HASH = keccak(b"DepositWallet")
_DEPOSIT_WALLET_VERSION_HASH = keccak(b"1")
_CONTENTS_TYPE_TRAILER = _ORDER_TYPE_STRING.encode("utf-8").hex() + f"{len(_ORDER_TYPE_STRING):04x}"
_SESSION_SIGNER_MAGIC = bytes.fromhex("64926492" * 8)
_ZERO_WORD = b"\x00" * 32
_SIDE_WORDS = {"BUY": (0).to_bytes(32, "big"), "SELL": (1).to_bytes(32, "big")}
_POLY_1271 = 3

# A fixed order and its exchange hash under polymarket-client 0.14.0. If the SDK hash of this order changes,
# the SDK internals changed: do not trust the fast path (or the local order hash) until it is checked again.
_KNOWN_ORDER = dict(
    chain_id=137, builder=BYTES32_ZERO, exchange_address="0xe111180000d2663c0091e4f400237545b87b996b",
    expiration=0, maker="0x19ab0ebcdc0a8e5dd9e2b8fd18d9d68e02e4c3b6", maker_amount=5_000_000,
    metadata=BYTES32_ZERO, order_type="FAK", salt=123_456_789, side="BUY", signature_type=3,
    signer="0x19ab0ebcdc0a8e5dd9e2b8fd18d9d68e02e4c3b6", taker_amount=8_474_576, timestamp=1_761_955_200_000,
    token_id="27035778824930863744846420414904970620525867716845633200270451995621339535697",
    protocol_version="2",
)
KNOWN_ORDER_HASH = "0x91d835e10824cf9d53f9803c1f40ada8307d6b9fd054e4762017505d594b3bbf"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _bytes32(value: str) -> bytes:
    raw = bytes.fromhex(value[2:] if value.startswith(("0x", "0X")) else value)
    if len(raw) > 32:
        raise ValueError("bytes32 value is longer than 32 bytes")
    return raw.ljust(32, b"\x00")


_address_words: Dict[str, bytes] = {}
_domain_separators: Dict[Tuple[str, str, int], bytes] = {}


def _address_word(address: str) -> bytes:
    word = _address_words.get(address)
    if word is None:
        raw = bytes.fromhex(address[2:] if address.startswith(("0x", "0X")) else address)
        if len(raw) != 20:
            raise ValueError(f"not a 20-byte address: {address}")
        word = _address_words[address] = raw.rjust(32, b"\x00")
    return word


def domain_separator(exchange_address: str, protocol_version: str, chain_id: int) -> bytes:
    """The exchange's EIP-712 domain separator, computed once per (exchange, protocol version, chain)."""
    key = (exchange_address, protocol_version, chain_id)
    separator = _domain_separators.get(key)
    if separator is None:
        separator = _domain_separators[key] = keccak(
            _DOMAIN_TYPE_HASH + _PROTOCOL_NAME_HASH + keccak(protocol_version.encode("utf-8"))
            + _word(chain_id) + _address_word(exchange_address)
        )
    return separator


def contents_hash(order: UnsignedOrder) -> bytes:
    """hashStruct(Order): the same bytes as the SDK's `_order_contents_hash`."""
    return keccak(b"".join((
        _ORDER_TYPE_HASH, _word(order.salt), _address_word(order.maker), _address_word(order.signer),
        _word(int(order.token_id)), _word(order.maker_amount), _word(order.taker_amount), _SIDE_WORDS[order.side],
        _word(order.signature_type), _word(order.timestamp), _bytes32(order.metadata), _bytes32(order.builder),
    )))


def order_hash(order: UnsignedOrder) -> str:
    """The exchange's order hash (the CLOB `orderID`) of an unsigned order."""
    domain = domain_separator(order.exchange_address, order.protocol_version, order.chain_id)
    return "0x" + keccak(b"\x19\x01" + domain + contents_hash(order)).hex()


def sdk_order_hash(order: UnsignedOrder) -> str:
    """The same hash from the SDK's own encoders (slow; the reference for the self-test)."""
    domain = bytes.fromhex(_app_domain_separator(order, protocol_version=order.protocol_version)[2:])
    return "0x" + keccak(b"\x19\x01" + domain + _order_contents_hash(order)).hex()


def sdk_signature(ctx: Any, order: UnsignedOrder) -> str:
    """The SDK's signature of an unsigned order (the steps of `SecureClient._sign_order`)."""
    signed_message = ctx.signer.sign_typed_data(full_message=build_order_typed_data(order))
    raw_hex = signed_message.signature.hex()
    signature_hex = HexString(raw_hex if raw_hex.startswith("0x") else "0x" + raw_hex)
    return wrap_deposit_wallet_signature(signer=ctx.signer.address, signer_type=ctx.signer_type,
                                         signature=build_order_signature(order, signature_hex))


def _wrap_session_signature(session_signer: str, signature: bytes) -> bytes:
    """abi.encode(bytes32 signer id, bytes32 0, bytes signature) + magic: the SDK's session-key wrapper."""
    padded = signature + b"\x00" * (-len(signature) % 32)
    return (_address_word(session_signer) + _ZERO_WORD + _word(0x60) + _word(len(signature)) + padded
            + _SESSION_SIGNER_MAGIC)


class FastOrderSigner:
    """Signs order drafts for one SDK account context, with the SDK's output bytes."""

    def __init__(self, ctx: Any):
        self._ctx = ctx
        key = bytes(ctx.signer.key)
        if coincurve is not None:
            curve_key = coincurve.PrivateKey(key)
            self._sign_digest = lambda digest: curve_key.sign_recoverable(digest, hasher=None)
        else:  # pragma: no cover
            eth_key = _eth_keys.PrivateKey(key)
            self._sign_digest = lambda digest: eth_key.sign_msg_hash(digest).to_bytes()
        self._session_signer = ctx.signer.address if ctx.signer_type != "OWNER" else None

    @classmethod
    def create(cls, ctx: Any) -> Optional["FastOrderSigner"]:
        """A signer for this account, or None if the account cannot use the fast path (then use the SDK)."""
        try:
            signer = cls(ctx)
            problem = signer.self_test()
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"
            signer = None
        if problem:
            logger.error("Fast order signer is off for wallet type %s: %s", getattr(ctx, "wallet_type", "?"),
                         problem)
            return None
        return signer

    def self_test(self) -> Optional[str]:
        """None if the fast path gives the SDK's bytes for this account and the fixed vector; else the reason."""
        known = UnsignedOrder(**_KNOWN_ORDER)
        if sdk_order_hash(known) != KNOWN_ORDER_HASH:
            return "the SDK order hash of the fixed vector changed (SDK internals changed)"
        if order_hash(known) != KNOWN_ORDER_HASH:
            return "the fast order hash of the fixed vector is wrong"
        ctx = self._ctx
        config = ctx.environment_config
        for exchange, token, version in ((config.standard_exchange, _KNOWN_ORDER["token_id"], "2"),
                                         (config.neg_risk_exchange, _KNOWN_ORDER["token_id"], "2"),
                                         (config.exchange_v3, "12345", "3")):
            draft = OrderDraft(chain_id=config.chain_id, exchange_address=exchange, expiration=0,
                               funder_address=ctx.wallet, offered_amount=5_000_000, order_type="FAK", side="BUY",
                               signer=ctx.signer.address, requested_amount=8_474_576, asset_id=token)
            unsigned = create_unsigned_order(draft, wallet=ctx.wallet, wallet_type=ctx.wallet_type)
            if unsigned.protocol_version != version:
                return f"unexpected protocol version {unsigned.protocol_version} for asset {token}"
            signature, fast_hash = self.sign_unsigned(unsigned)
            if signature != sdk_signature(ctx, unsigned):
                return f"signature differs from the SDK signature (exchange {exchange})"
            if fast_hash != sdk_order_hash(unsigned):
                return f"order hash differs from the SDK order hash (exchange {exchange})"
        return None

    def sign_unsigned(self, order: UnsignedOrder) -> Tuple[str, str]:
        """(signature hex, order hash hex) of an unsigned order."""
        domain = domain_separator(order.exchange_address, order.protocol_version, order.chain_id)
        contents = contents_hash(order)
        order_digest = keccak(b"\x19\x01" + domain + contents)
        if order.signature_type != _POLY_1271:
            raw = self._sign_digest(order_digest)
            return "0x" + raw[:64].hex() + format(raw[64] + 27, "02x"), "0x" + order_digest.hex()
        typed_data_sign = keccak(
            _TYPED_DATA_SIGN_TYPE_HASH + contents + _DEPOSIT_WALLET_NAME_HASH + _DEPOSIT_WALLET_VERSION_HASH
            + _word(order.chain_id) + _address_word(order.signer) + _ZERO_WORD
        )
        raw = self._sign_digest(keccak(b"\x19\x01" + domain + typed_data_sign))
        signature = raw[:64] + bytes((raw[64] + 27,)) + domain + contents + bytes.fromhex(_CONTENTS_TYPE_TRAILER)
        if self._session_signer is not None:
            signature = _wrap_session_signature(self._session_signer, signature)
        return "0x" + signature.hex(), "0x" + order_digest.hex()

    def sign(self, draft: OrderDraft, *, post_only: bool = False) -> Tuple[Any, str]:
        """(SignedOrder, order hash) of an SDK order draft: the SDK's unsigned order, signed here."""
        ctx = self._ctx
        unsigned = create_unsigned_order(draft, wallet=ctx.wallet, wallet_type=ctx.wallet_type)
        signature, digest = self.sign_unsigned(unsigned)
        return create_signed_order(unsigned, HexString(signature), post_only=post_only), digest


__all__ = ["FastOrderSigner", "KNOWN_ORDER_HASH", "contents_hash", "domain_separator", "order_hash",
           "sdk_order_hash", "sdk_signature"]
