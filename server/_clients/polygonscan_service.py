"""Polygon service for checking USDC/pUSD balances and transfers."""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

TRANSFER_EMPTY = {
    "transactions": [],
    "summary": {
        "totalDeposited": 0,
        "totalWithdrawn": 0,
        "netFlow": 0,
        "hasMore": False,
    },
}


def _encode_call(selector_hex: str, address: str) -> str:
    """ABI-encode a single-address function call."""
    addr = address.lower().lstrip("0x").zfill(64)
    return selector_hex + addr


def _decode_uint256(hex_str: str) -> int:
    data = str(hex_str or "").strip().lstrip("0x")
    return int(data, 16) if data else 0


class PolygonScanService:
    """Service for checking USDC/pUSD balance and transfers on Polygon."""

    POLYGON_RPCS = (
        "https://polygon-bor-rpc.publicnode.com",
        "https://polygon.drpc.org",
        "https://1rpc.io/matic",
    )
    ETHERSCAN_V2_API = "https://api.etherscan.io/v2/api"
    BLOCKSCOUT_API = "https://polygon.blockscout.com/api"
    BLOCKSCOUT_V2_API = "https://polygon.blockscout.com/api/v2"
    POLYGON_CHAIN_ID = "137"

    # Polymarket cash after the April 2026 collateral migration is pUSD (1:1 USDC).
    # Wallets can still hold leftover native USDC or bridged USDC.e.
    PUSD_CONTRACT = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
    USDC_CONTRACT = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
    USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
    COLLATERAL_TOKENS = (PUSD_CONTRACT, USDC_CONTRACT, USDC_E_CONTRACT)
    ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
    USDC_DECIMALS = 6
    DEFAULT_ETHERSCAN_API_KEY = "YourApiKeyToken"

    # Protocol counterparties are not wallet deposits/withdrawals. Minting pUSD
    # from the zero address or sending collateral to the CLOB would otherwise
    # look like a $15k "net flow" while the wallet still holds trading cash.
    _PROTOCOL_COUNTERPARTIES = {
        ZERO_ADDRESS: ("wrap", "pUSD mint"),
        PUSD_CONTRACT.lower(): ("wrap", "pUSD"),
        "0x6bbcef9f7ef3b6c592c99e0f206a0de94ad0925f": ("wrap", "pUSD"),
        "0x93070a847efef7f70739046a929d47a521f5b8ee": ("wrap", "Collateral onramp"),
        "0x2957922eb93258b93368531d39facca3b4dc5854": ("wrap", "Collateral offramp"),
        "0xebc2459ec962869ca4c0bd1e06368272732bcb08": ("wrap", "Permissioned ramp"),
        "0xe111180000d2663c0091e4f400237545b87b996b": ("trade", "CTF Exchange"),
        "0xe2222d279d744050d28e00520010520000310f59": ("trade", "Neg-risk exchange"),
        "0xe2222d002000ba0053cef3375333610f64600036": ("trade", "CTF Exchange"),
        "0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e": ("trade", "CTF Exchange v1"),
        "0xc5d563a36ae78145c45a50134d48a1215220f80a": ("trade", "Neg-risk exchange v1"),
        "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296": ("trade", "Neg-risk adapter"),
        "0x4d97dcd97ec945f40cf65f87097ace5ea0476045": ("trade", "Conditional tokens"),
        "0xada100db00ca00073811820692005400218fce1f": ("trade", "CTF collateral adapter"),
        "0xada2005600dec949baf300f4c6120000bdb6eaab": ("trade", "Neg-risk collateral adapter"),
        "0xe3333700ca9d93003f00f0f71f8515005f6c00aa": ("trade", "Combos exchange"),
        # Winning-share payouts and fee rebates are trading PnL, not deposits.
        "0x05cd9922a5d37fae921fc5dee280a9dbc4c3b393": ("trade", "CTF auto-redeem"),
        "0xe3f18acc55091e2c48d883fc8c8413319d4ab7b0": ("trade", "Fee module"),
    }

    # keccak256("balanceOf(address)")[:4] = 0x70a08231
    _BALANCE_OF_SIG = "70a08231"
    # keccak256("decimals()")[:4]         = 0x313ce567
    _DECIMALS_SIG = "313ce567"

    def __init__(self, rpc_url: str | None = None):
        configured_rpc = rpc_url or os.environ.get("POLYGON_RPC") or os.environ.get("POLYGON_RPC_URL")
        self.rpc_urls = tuple(
            url for url in (configured_rpc, *self.POLYGON_RPCS) if url
        )
        self.rpc_url = self.rpc_urls[0]
        self.etherscan_api_key = (
            os.environ.get("ETHERSCAN_API_KEY")
            or os.environ.get("POLYGONSCAN_API_KEY")
            or os.environ.get("POLYGONSCAN_APIKEY")
            or self.DEFAULT_ETHERSCAN_API_KEY
        )
        self._session = requests.Session()
        self._session.headers.update({
            "Accept": "application/json",
            "User-Agent": "polymarket-profiler/1.0",
        })

    @property
    def _has_etherscan_key(self) -> bool:
        return bool(self.etherscan_api_key) and self.etherscan_api_key != self.DEFAULT_ETHERSCAN_API_KEY

    def _rpc(self, method: str, params: list) -> object:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        last_error: Exception | None = None
        for rpc_url in self.rpc_urls:
            try:
                resp = self._session.post(
                    rpc_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=10,
                )
                resp.raise_for_status()
                body = resp.json()
                if "error" in body:
                    raise RuntimeError(f"RPC error: {body['error']}")
                self.rpc_url = rpc_url
                return body["result"]
            except Exception as exc:
                last_error = exc
                logger.warning("Polygon RPC %s failed for %s: %s", rpc_url, method, exc)
        raise RuntimeError(f"All Polygon RPC endpoints failed for {method}: {last_error}")

    def _eth_call(self, to: str, data: str) -> str:
        return str(self._rpc("eth_call", [{"to": to, "data": "0x" + data}, "latest"]))

    @staticmethod
    def _empty_transfers(*, error: str | None = None) -> dict[str, Any]:
        result = dict(TRANSFER_EMPTY)
        result["summary"] = dict(TRANSFER_EMPTY["summary"])
        result["error"] = error
        return result

    def _explorer_get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt, delay in enumerate((0.0, 0.8, 1.6)):
            if delay:
                time.sleep(delay)
            try:
                resp = self._session.get(url, params=params, timeout=15)
                if resp.status_code == 429:
                    last_error = RuntimeError(f"429 Too Many Requests for {url}")
                    logger.warning("Explorer rate-limited %s (attempt %s)", url, attempt + 1)
                    continue
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    raise RuntimeError("Unexpected explorer response format")
                return body
            except Exception as exc:
                last_error = exc
                if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 429:
                    continue
                raise
        raise last_error or RuntimeError(f"Explorer request failed for {url}")

    def _etherscan_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._explorer_get(
            self.ETHERSCAN_V2_API,
            {
                "apikey": self.etherscan_api_key,
                "chainid": self.POLYGON_CHAIN_ID,
                **params,
            },
        )

    def _blockscout_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._explorer_get(self.BLOCKSCOUT_API, params)

    def _token_balance(self, token: str, wallet_address: str) -> float:
        raw_balance = _decode_uint256(
            self._eth_call(token, _encode_call(self._BALANCE_OF_SIG, wallet_address))
        )
        try:
            decimals = _decode_uint256(self._eth_call(token, self._DECIMALS_SIG))
        except Exception:
            decimals = self.USDC_DECIMALS
        if decimals <= 0:
            decimals = self.USDC_DECIMALS
        return raw_balance / (10 ** decimals)

    def get_usdc_balance(self, wallet_address: str) -> float | None:
        try:
            if not wallet_address:
                logger.error("Wallet address is required to check balance")
                return None

            total = 0.0
            for token in self.COLLATERAL_TOKENS:
                total += self._token_balance(token, wallet_address)
            return round(total, 6)

        except Exception as e:
            logger.error(f"Error checking USDC balance for {wallet_address}: {e}", exc_info=True)
            return None

    def _parse_token_transfers(
        self,
        body: dict[str, Any],
        wallet_address: str,
        *,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        result = body.get("result", [])
        if isinstance(result, str):
            if result.lower() in {"no transactions found", "no token transfers found"}:
                return [], False
            raise RuntimeError(
                f"Token transfer query failed: {body.get('message') or 'UNKNOWN'} - {result}"
            )
        if not isinstance(result, list):
            raise RuntimeError("Unexpected token transfer payload")

        normalized_wallet = wallet_address.lower()
        transfers: list[dict[str, Any]] = []
        for tx in result[:limit]:
            from_address = str(tx.get("from", "")).lower()
            to_address = str(tx.get("to", "")).lower()

            if to_address == normalized_wallet:
                transfer_type = "deposit"
            elif from_address == normalized_wallet:
                transfer_type = "withdrawal"
            else:
                continue

            decimals = int(str(tx.get("tokenDecimal", self.USDC_DECIMALS)) or self.USDC_DECIMALS)
            raw_value = int(str(tx.get("value", "0")) or "0")
            if raw_value <= 0:
                continue
            amount = round(raw_value / (10 ** decimals), 2)
            if amount <= 0:
                continue
            timestamp_seconds = int(str(tx.get("timeStamp", "0")) or "0")

            transfers.append(
                {
                    "hash": tx.get("hash", ""),
                    "blockNumber": int(str(tx.get("blockNumber", "0")) or "0"),
                    "logIndex": int(str(tx.get("transactionIndex", "0") or tx.get("logIndex", "0")) or "0"),
                    "from": tx.get("from", ""),
                    "to": tx.get("to", ""),
                    "amount": amount,
                    "type": transfer_type,
                    "timestamp": timestamp_seconds * 1000,
                    "explorerUrl": f"https://polygonscan.com/tx/{tx.get('hash', '')}",
                    "token": str(tx.get("tokenSymbol") or "").upper() or None,
                    "contract": str(tx.get("contractAddress") or "").lower() or None,
                }
            )
        return transfers, len(result) >= limit

    @staticmethod
    def _iso_to_ms(value: str | None) -> int:
        if not value:
            return 0
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)

    def _parse_v2_transfers(
        self,
        items: list[dict[str, Any]],
        wallet_address: str,
    ) -> list[dict[str, Any]]:
        normalized_wallet = wallet_address.lower()
        transfers: list[dict[str, Any]] = []
        for item in items:
            token = item.get("token") or {}
            total = item.get("total") or {}
            from_info = item.get("from") or {}
            to_info = item.get("to") or {}
            from_address = str(from_info.get("hash") or item.get("from") or "")
            to_address = str(to_info.get("hash") or item.get("to") or "")
            from_lower = from_address.lower()
            to_lower = to_address.lower()

            if to_lower == normalized_wallet:
                transfer_type = "deposit"
            elif from_lower == normalized_wallet:
                transfer_type = "withdrawal"
            else:
                continue

            decimals = int(str(total.get("decimals") or token.get("decimals") or self.USDC_DECIMALS) or self.USDC_DECIMALS)
            raw_value = int(str(total.get("value") or "0") or "0")
            if raw_value <= 0:
                continue
            amount = round(raw_value / (10 ** decimals), 2)
            if amount <= 0:
                continue
            tx_hash = item.get("transaction_hash") or item.get("tx_hash") or ""
            contract = str(token.get("address_hash") or token.get("address") or "").lower()
            transfers.append(
                {
                    "hash": tx_hash,
                    "blockNumber": int(str(item.get("block_number") or 0) or 0),
                    "logIndex": int(str(item.get("log_index") or 0) or 0),
                    "from": from_address,
                    "to": to_address,
                    "amount": amount,
                    "type": transfer_type,
                    "timestamp": self._iso_to_ms(item.get("timestamp")),
                    "explorerUrl": f"https://polygonscan.com/tx/{tx_hash}",
                    "token": str(token.get("symbol") or "").upper() or None,
                    "contract": contract or None,
                }
            )
        return transfers

    def _fetch_blockscout_v2_transfers(
        self,
        wallet_address: str,
        *,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        url = f"{self.BLOCKSCOUT_V2_API}/addresses/{wallet_address}/token-transfers"
        # Query each collateral token separately: an unfiltered feed is dominated
        # by outcome-token and zero-value Transfer logs. pUSD in particular emits
        # many zero-value/protocol logs, so it needs a deep page budget.
        max_pages = 30

        def fetch_token(token: str) -> tuple[list[dict[str, Any]], bool]:
            base_params: dict[str, Any] = {"type": "ERC-20", "token": token}
            params = dict(base_params)
            kept_all: list[dict[str, Any]] = []
            for _ in range(max_pages):
                body = self._explorer_get(url, params)
                items = body.get("items") or []
                if not isinstance(items, list):
                    raise RuntimeError("Unexpected Blockscout v2 transfer payload")
                classified = [
                    self._classify_collateral_transfer(transfer, wallet_address)
                    for transfer in self._filter_collateral_transfers(
                        self._parse_v2_transfers(items, wallet_address)
                    )
                ]
                kept_all.extend(t for t in classified if t.get("type") in {"deposit", "withdrawal"})
                next_params = body.get("next_page_params")
                if not next_params or not isinstance(next_params, dict):
                    return kept_all, False
                if len(kept_all) >= limit * 2:
                    return kept_all, True
                params = {**base_params, **next_params}
            return kept_all, True

        collected: list[dict[str, Any]] = []
        has_more = False
        with ThreadPoolExecutor(max_workers=len(self.COLLATERAL_TOKENS)) as pool:
            for token_transfers, token_has_more in pool.map(fetch_token, self.COLLATERAL_TOKENS):
                collected.extend(token_transfers)
                has_more = has_more or token_has_more
        return collected, has_more

    @staticmethod
    def _cancel_pass_throughs(transfers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop in/out pairs of equal amount inside one transaction.

        Routers and relayers that move funds through the wallet in a single
        transaction (e.g. USDC.e in, same amount out to a swap contract) are
        not real deposits or withdrawals and would double-count the flow.
        """
        by_hash: dict[str, list[dict[str, Any]]] = {}
        for transfer in transfers:
            by_hash.setdefault(str(transfer.get("hash") or ""), []).append(transfer)

        cancelled: set[int] = set()
        for tx_hash, group in by_hash.items():
            if not tx_hash:
                continue
            outs = [t for t in group if t["type"] == "withdrawal"]
            for dep in (t for t in group if t["type"] == "deposit"):
                for out in outs:
                    if id(out) in cancelled:
                        continue
                    if abs(out["amount"] - dep["amount"]) < 0.01:
                        cancelled.add(id(dep))
                        cancelled.add(id(out))
                        break
        return [t for t in transfers if id(t) not in cancelled]

    def _tokentx_params(self, wallet_address: str, *, limit: int, contract: str | None = None) -> dict[str, Any]:
        params = {
            "module": "account",
            "action": "tokentx",
            "address": wallet_address,
            "page": 1,
            "offset": limit,
            "sort": "desc",
            "startblock": 0,
            "endblock": 9999999999,
        }
        if contract:
            params["contractaddress"] = contract
        return params

    def _filter_collateral_transfers(self, transfers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        allowed = {token.lower() for token in self.COLLATERAL_TOKENS}
        return [
            transfer
            for transfer in transfers
            if (transfer.get("contract") or "").lower() in allowed
        ]

    def _classify_collateral_transfer(
        self,
        transfer: dict[str, Any],
        wallet_address: str,
    ) -> dict[str, Any]:
        wallet = wallet_address.lower()
        from_address = str(transfer.get("from") or "").lower()
        to_address = str(transfer.get("to") or "").lower()
        incoming = to_address == wallet
        other = from_address if incoming else to_address
        kind, label = self._PROTOCOL_COUNTERPARTIES.get(other, (None, None))
        if kind is None:
            kind = "deposit" if incoming else "withdrawal"
        elif kind == "wrap" and other == self.ZERO_ADDRESS:
            label = "pUSD mint" if incoming else "pUSD burn"
        transfer["type"] = kind
        transfer["direction"] = "in" if incoming else "out"
        transfer["counterpartyName"] = label
        return transfer

    def _fetch_collateral_transfers(
        self,
        wallet_address: str,
        *,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        errors: list[str] = []

        try:
            return self._fetch_blockscout_v2_transfers(wallet_address, limit=limit)
        except Exception as exc:
            errors.append(f"Blockscout v2: {exc}")
            logger.warning("Blockscout v2 token transfers failed: %s", exc)

        try:
            scan_limit = max(limit, 100)
            transfers, has_more = self._parse_token_transfers(
                self._blockscout_get(self._tokentx_params(wallet_address, limit=scan_limit)),
                wallet_address,
                limit=scan_limit,
            )
            return self._filter_collateral_transfers(transfers), has_more
        except Exception as exc:
            errors.append(f"Blockscout: {exc}")
            logger.warning("Blockscout token transfers failed: %s", exc)

        if self._has_etherscan_key:
            merged: list[dict[str, Any]] = []
            has_more = False
            for token in self.COLLATERAL_TOKENS:
                try:
                    transfers, token_has_more = self._parse_token_transfers(
                        self._etherscan_get(
                            self._tokentx_params(wallet_address, limit=limit, contract=token)
                        ),
                        wallet_address,
                        limit=limit,
                    )
                except Exception as exc:
                    errors.append(f"Etherscan {token}: {exc}")
                    continue
                merged.extend(transfers)
                has_more = has_more or token_has_more
            if merged:
                return merged, has_more

        raise RuntimeError("; ".join(errors) or "Token transfer query failed")

    def get_usdc_transfers(
        self,
        wallet_address: str,
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Fetch recent incoming and outgoing USDC/pUSD transfers for a wallet."""
        if not wallet_address:
            return self._empty_transfers()

        try:
            page_size = max(1, min(int(limit or 100), 100))
            merged, has_more = self._fetch_collateral_transfers(
                wallet_address,
                limit=page_size,
            )
            seen: set[tuple[Any, ...]] = set()
            unique: list[dict[str, Any]] = []
            for transfer in merged:
                key = (
                    transfer.get("hash"),
                    transfer.get("logIndex"),
                    transfer.get("from"),
                    transfer.get("to"),
                    transfer.get("amount"),
                    transfer.get("contract"),
                )
                if key in seen:
                    continue
                seen.add(key)
                unique.append(transfer)
            classified = [
                self._classify_collateral_transfer(transfer, wallet_address)
                for transfer in unique
            ]
            merged = [
                transfer
                for transfer in classified
                if transfer.get("type") in {"deposit", "withdrawal"}
            ]

            merged = self._cancel_pass_throughs(merged)

            sorted_transfers = sorted(
                merged,
                key=lambda tx: (tx.get("timestamp") or 0, tx.get("blockNumber") or 0),
                reverse=True,
            )[:page_size]

            total_deposited = round(
                sum(tx["amount"] for tx in sorted_transfers if tx["type"] == "deposit"),
                2,
            )
            total_withdrawn = round(
                sum(tx["amount"] for tx in sorted_transfers if tx["type"] == "withdrawal"),
                2,
            )

            return {
                "transactions": sorted_transfers,
                "summary": {
                    "totalDeposited": total_deposited,
                    "totalWithdrawn": total_withdrawn,
                    "netFlow": round(total_deposited - total_withdrawn, 2),
                    "hasMore": has_more or len(merged) > page_size,
                },
                "error": None,
            }
        except Exception as e:
            logger.error(f"Error checking USDC transfers for {wallet_address}: {e}", exc_info=True)
            return self._empty_transfers(error=str(e))

    def has_sufficient_balance(self, wallet_address: str, required_amount: float) -> bool:
        balance = self.get_usdc_balance(wallet_address)
        if balance is None:
            return False
        if balance < required_amount:
            logger.warning(
                f"Insufficient balance for {wallet_address}: "
                f"{balance} USDC < {required_amount} USDC"
            )
            return False
        return True


polygonscan_service = PolygonScanService()
