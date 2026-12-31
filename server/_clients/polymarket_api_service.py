"""Polymarket API service for Gamma (Data API) and CLOB API endpoints."""

from __future__ import annotations
import asyncio
import logging
import base64
import time
import requests
from requests.exceptions import HTTPError, RequestException
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any, Dict, List, Optional
import os
from _clients.clob_trading_client import PublicClob, TradingClient

if TYPE_CHECKING:
    from _services.future_orders_service import FutureOrdersService

logger = logging.getLogger(__name__)

# /closed-positions allows 150 requests / 10s. Pace below that even when a
# huge wallet needs hundreds of pages, and retry 429/5xx in place so a
# backfill does not abort and restart from offset 0.
_CLOSED_POSITIONS_LOCK = threading.Lock()
_CLOSED_POSITIONS_NEXT = 0.0
_CLOSED_POSITIONS_MIN_INTERVAL = 0.07
_CLOSED_POSITIONS_RETRIES = 8
_CLOSED_POSITIONS_HEADERS = {"User-Agent": "polymarket-profiler/0.1"}


def _closed_positions_retry_wait(response: Optional[requests.Response], attempt: int) -> float:
    header = response.headers.get("Retry-After") if response is not None else None
    try:
        if header:
            return min(max(float(header), 0.0), 30.0)
    except (TypeError, ValueError):
        pass
    return min(2 ** attempt, 30.0)


def _pace_closed_positions() -> None:
    global _CLOSED_POSITIONS_NEXT
    with _CLOSED_POSITIONS_LOCK:
        now = time.monotonic()
        wait = _CLOSED_POSITIONS_NEXT - now
        _CLOSED_POSITIONS_NEXT = max(now, _CLOSED_POSITIONS_NEXT) + _CLOSED_POSITIONS_MIN_INTERVAL
    if wait > 0:
        time.sleep(wait)


# /positions has its own rate budget; pace and retry it the same way so a
# wallet with thousands of open positions does not 429 mid-pagination.
_POSITIONS_LOCK = threading.Lock()
_POSITIONS_NEXT = 0.0


def _pace_positions() -> None:
    global _POSITIONS_NEXT
    with _POSITIONS_LOCK:
        now = time.monotonic()
        wait = _POSITIONS_NEXT - now
        _POSITIONS_NEXT = max(now, _POSITIONS_NEXT) + _CLOSED_POSITIONS_MIN_INTERVAL
    if wait > 0:
        time.sleep(wait)


# ---------- Data API v2 ----------
# Data API v1 retired on 2026-11-02 (every v1 route answers 410). v2 wraps rows
# in {"data", "pagination"}, pages by an opaque signed cursor, rejects `offset`
# and answers in snake_case. Callers here still think in v1 offsets and
# camelCase rows, so the helpers below bridge both.

_DATA_V2_ROW_ALIASES = {
    "token_id": "asset",
    "current_size": "size",
    "current_price": "curPrice",
    "opposite_token_id": "oppositeAsset",
    "unrealized_pnl": "cashPnl",
    "total_size": "totalBought",
    "last_event_at": "timestamp",
    "user_id": "proxyWallet",
    "user_name": "userName",
    "volume": "vol",
    "verified": "verifiedBadge",
}

# Cursor of the page that starts at a given row offset, per (route, query, page size).
_DATA_V2_CURSORS_LOCK = threading.Lock()
_DATA_V2_CURSORS: Dict[tuple, str] = {}
_DATA_V2_CURSORS_MAX = 4096


def _snake_to_camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _data_v2_to_v1(value: Any) -> Any:
    """Convert a v2 row (or a list of rows) to the v1 camelCase shape, keeping v1 field names."""
    if isinstance(value, list):
        return [_data_v2_to_v1(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: Dict[str, Any] = {}
    for key, item in value.items():
        item = _data_v2_to_v1(item)
        out[_snake_to_camel(key)] = item
        alias = _DATA_V2_ROW_ALIASES.get(key)
        if alias and alias not in value:
            out[alias] = item
    if "token_id" in value and "holders" in value:
        out["token"] = value["token_id"]
    if "current_size" in value and "avg_price" in value:
        try:
            out["initialValue"] = float(value["current_size"]) * float(value["avg_price"])
        except (TypeError, ValueError):
            pass
    return out


def _data_v2_get(url: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    r = requests.get(url, params=params, timeout=timeout, headers=_CLOSED_POSITIONS_HEADERS)
    r.raise_for_status()
    body = r.json()
    if not isinstance(body, dict):
        raise ValueError(f"Data API v2 returned {type(body).__name__} for {url}")
    return body


def _data_v2_get_retrying(pace, label: str):
    """A fetch that paces requests and retries 429/5xx and connection errors in place."""
    def fetch(url: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        response: Optional[requests.Response] = None
        for attempt in range(_CLOSED_POSITIONS_RETRIES):
            pace()
            try:
                response = requests.get(url, params=params, timeout=timeout, headers=_CLOSED_POSITIONS_HEADERS)
                if (response.status_code == 429 or response.status_code >= 500) and attempt + 1 < _CLOSED_POSITIONS_RETRIES:
                    wait = _closed_positions_retry_wait(response, attempt)
                    print(f"{label} {response.status_code} for {params.get('user')}; retrying in {wait:.1f}s", flush=True)
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError(f"{label} returned {type(body).__name__} for {params.get('user')}")
                return body
            except HTTPError:
                raise
            except RequestException as error:
                if attempt + 1 >= _CLOSED_POSITIONS_RETRIES:
                    raise
                wait = _closed_positions_retry_wait(None, attempt)
                print(f"{label} error for {params.get('user')}: {error}; retrying in {wait:.1f}s", flush=True)
                time.sleep(wait)
        raise RuntimeError("unreachable")
    return fetch


def _data_v2_query_key(path: str, params: Dict[str, Any], page_size: int) -> tuple:
    return (path, page_size, tuple(sorted((k, str(v)) for k, v in params.items())))


def _data_v2_rows(
    path: str,
    params: Dict[str, Any],
    *,
    offset: int = 0,
    limit: int = 100,
    timeout: float = 20.0,
    fetch=_data_v2_get,
) -> List[Dict[str, Any]]:
    """Rows [offset, offset + limit) of a cursor-paged v2 route, in v1 field names.

    Sequential offset pagination costs one request per page: each page stores the
    cursor of the next offset, and a later call starts from the nearest stored one.
    """
    url = f"{PolymarketAPIService.CORE_API}{path}"
    query = _data_v2_query_key(path, params, limit)
    position, cursor = 0, None
    if offset > 0:
        with _DATA_V2_CURSORS_LOCK:
            known = [(o, c) for (q, o), c in _DATA_V2_CURSORS.items() if q == query and o <= offset]
        if known:
            position, cursor = max(known, key=lambda item: item[0])
    out: List[Dict[str, Any]] = []
    while True:
        request_params = {**params, "limit": limit}
        if cursor:
            request_params["cursor"] = cursor
        body = fetch(url, request_params, timeout)
        page = body.get("data")
        page = page if isinstance(page, list) else []
        out.extend(page[max(offset - position, 0):max(offset + limit - position, 0)])
        position += len(page)
        cursor = (body.get("pagination") or {}).get("next_cursor")
        if not page or not cursor:
            break
        with _DATA_V2_CURSORS_LOCK:
            if len(_DATA_V2_CURSORS) >= _DATA_V2_CURSORS_MAX:
                _DATA_V2_CURSORS.pop(next(iter(_DATA_V2_CURSORS)))
            _DATA_V2_CURSORS[(query, position)] = cursor
        if position >= offset + limit:
            break
    return _data_v2_to_v1(out)


def _data_v2_walk(
    path: str,
    params: Dict[str, Any],
    *,
    page_size: int,
    max_rows: Optional[int] = None,
    timeout: float = 20.0,
    fetch=_data_v2_get,
) -> List[Dict[str, Any]]:
    """Every row of a cursor-paged v2 route (up to ``max_rows``), in v1 field names."""
    url = f"{PolymarketAPIService.CORE_API}{path}"
    out: List[Dict[str, Any]] = []
    cursor = None
    while True:
        request_params = {**params, "limit": page_size}
        if cursor:
            request_params["cursor"] = cursor
        body = fetch(url, request_params, timeout)
        page = body.get("data")
        page = page if isinstance(page, list) else []
        out.extend(page)
        if max_rows is not None and len(out) >= max_rows:
            return _data_v2_to_v1(out[:max_rows])
        next_cursor = (body.get("pagination") or {}).get("next_cursor")
        if not page or not next_cursor or next_cursor == cursor:
            return _data_v2_to_v1(out)
        cursor = next_cursor


_DATA_V2_POSITION_SORTS = {
    "TOKENS": "TOKENS",
    "CURRENT": "CURRENT_VALUE",
    "CASHPNL": "UNREALIZED_PNL",
    "PRICE": "PRICE",
    "REALIZEDPNL": "REALIZED_PNL",
    "TIMESTAMP": "TIMESTAMP",
    # v2 has no end-date sort; the last event time is the nearest order.
    "RESOLVING": "TIMESTAMP",
}
_fetch_positions_v2 = _data_v2_get_retrying(_pace_positions, "positions")
_fetch_closed_positions_v2 = _data_v2_get_retrying(_pace_closed_positions, "closed-positions")


class PolymarketAPIService:
    """Service for all Polymarket API interactions including Gamma (Data API) and CLOB API endpoints."""
    
    GAMMA_API = "https://gamma-api.polymarket.com"
    CORE_API = "https://data-api.polymarket.com"
    CLOB_API = "https://clob.polymarket.com"
    USER_PNL_INTERVALS = {"max", "all", "1m", "1w", "1d", "12h", "6h"}
    USER_PNL_FIDELITIES = {"1h", "3h", "12h", "18h", "1d"}
    
    # CTF (Conditional Token Framework) contract address on Polygon
    CTF_CONTRACT_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
    
    # USDC.e contract address on Polygon (bridged USDC)
    USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
    
    # Polygon RPC endpoint
    POLYGON_RPC = os.getenv("POLYGON_RPC") or os.getenv("POLYGON_RPC_URL") or "https://polygon-bor-rpc.publicnode.com"
    
    # CTF Contract ABI - minimal ABI for redeemPositions function
    CTF_ABI = [
        {
            "inputs": [
                {"internalType": "contract IERC20", "name": "collateralToken", "type": "address"},
                {"internalType": "bytes32", "name": "parentCollectionId", "type": "bytes32"},
                {"internalType": "bytes32", "name": "conditionId", "type": "bytes32"},
                {"internalType": "uint256[]", "name": "indexSets", "type": "uint256[]"}
            ],
            "name": "redeemPositions",
            "outputs": [],
            "stateMutability": "nonpayable",
            "type": "function"
        }
    ]

    # Minimal Safe ABI for executing a 1-of-1 owner transaction through the proxy wallet
    SAFE_ABI = [
        {
            "inputs": [],
            "name": "getOwners",
            "outputs": [{"internalType": "address[]", "name": "", "type": "address[]"}],
            "stateMutability": "view",
            "type": "function",
        },
        {
            "inputs": [],
            "name": "getThreshold",
            "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        },
        {
            "inputs": [],
            "name": "nonce",
            "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        },
        {
            "inputs": [
                {"internalType": "address", "name": "to", "type": "address"},
                {"internalType": "uint256", "name": "value", "type": "uint256"},
                {"internalType": "bytes", "name": "data", "type": "bytes"},
                {"internalType": "uint8", "name": "operation", "type": "uint8"},
                {"internalType": "uint256", "name": "safeTxGas", "type": "uint256"},
                {"internalType": "uint256", "name": "baseGas", "type": "uint256"},
                {"internalType": "uint256", "name": "gasPrice", "type": "uint256"},
                {"internalType": "address", "name": "gasToken", "type": "address"},
                {"internalType": "address", "name": "refundReceiver", "type": "address"},
                {"internalType": "uint256", "name": "_nonce", "type": "uint256"},
            ],
            "name": "getTransactionHash",
            "outputs": [{"internalType": "bytes32", "name": "", "type": "bytes32"}],
            "stateMutability": "view",
            "type": "function",
        },
        {
            "inputs": [
                {"internalType": "address", "name": "to", "type": "address"},
                {"internalType": "uint256", "name": "value", "type": "uint256"},
                {"internalType": "bytes", "name": "data", "type": "bytes"},
                {"internalType": "uint8", "name": "operation", "type": "uint8"},
                {"internalType": "uint256", "name": "safeTxGas", "type": "uint256"},
                {"internalType": "uint256", "name": "baseGas", "type": "uint256"},
                {"internalType": "uint256", "name": "gasPrice", "type": "uint256"},
                {"internalType": "address", "name": "gasToken", "type": "address"},
                {"internalType": "address payable", "name": "refundReceiver", "type": "address"},
                {"internalType": "bytes", "name": "signatures", "type": "bytes"},
            ],
            "name": "execTransaction",
            "outputs": [{"internalType": "bool", "name": "success", "type": "bool"}],
            "stateMutability": "payable",
            "type": "function",
        },
    ]

    def __init__(
        self, 
        *, 
        timeout: float = 20.0, 
        session: Optional[requests.Session] = None, 
        private_key: Optional[str] = None,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        api_passphrase: Optional[str] = None,
        funder: Optional[str] = None,
        signature_type: int = 2
    ):
        self.timeout = timeout
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": "polymarket-profiler/0.1"})
        self.future_orders_service: Optional["FutureOrdersService"] = None
        
        # Cache for per-user authenticated CLOB clients
        self._user_clob_clients: Dict[str, TradingClient] = {}
        self._clients_lock = threading.Lock()
        # One sign-in at a time per user: concurrent cache misses wait for the first one and share its client.
        self._client_build_locks: Dict[str, threading.Lock] = {}

        # Public CLOB reads (markets, books, tick size, server time)
        self.public_clob = PublicClob(timeout=timeout)
        # Authenticated client of the environment's account, when POLYMARKET_PRIVATE_KEY is set
        self.clob_client = self.create_auth_client(
            private_key=private_key,
            api_key=api_key,
            api_secret=api_secret,
            api_passphrase=api_passphrase,
            funder=funder,
            signature_type=signature_type
        )

    def set_future_orders_service(self, future_orders_service: "FutureOrdersService") -> None:
        self.future_orders_service = future_orders_service

    @staticmethod
    def _relayer_key_for(private_key: str) -> Dict[str, Optional[str]]:
        """The environment's Relayer API key, when it belongs to this signer (gas-free approvals, redeem)."""
        key = os.environ.get("POLYMARKET_RELAYER_API_KEY") or os.environ.get("RELAYER_API_KEY")
        address = os.environ.get("POLYMARKET_RELAYER_API_KEY_ADDRESS") or os.environ.get("RELAYER_API_KEY_ADDRESS")
        if not key or not address:
            return {}
        try:
            from eth_account import Account

            if Account.from_key(private_key).address.lower() != address.strip().lower():
                return {}
        except Exception:
            return {}
        return {"relayer_api_key": key.strip(), "relayer_api_key_address": address.strip()}

    def create_auth_client(
        self,
        private_key: Optional[str] = None,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        api_passphrase: Optional[str] = None,
        funder: Optional[str] = None,
        signature_type: Optional[int] = None
    ) -> Optional[TradingClient]:
        """Create an authenticated CLOB client, or None without a private key or when sign-in fails.

        Args:
            private_key: Private key of the signer (0x plus 64 hex characters)
            api_key, api_secret, api_passphrase: Stored CLOB API key; derived from the private key when missing
            funder: The Polymarket account wallet (proxy, Safe or Deposit Wallet); the SDK finds its type
            signature_type: Stored type, only compared with the type the SDK finds
        """
        if not private_key:
            return None
        try:
            client = TradingClient.create(
                private_key=private_key,
                wallet=funder,
                api_key=api_key,
                api_secret=api_secret,
                api_passphrase=api_passphrase,
                **self._relayer_key_for(private_key),
            )
        except Exception as e:
            logger.warning(f"Failed to initialize CLOB client: {e}")
            return None
        expected = {0: "EOA", 1: "PROXY", 2: "SAFE", 3: "DEPOSIT_WALLET"}.get(
            int(signature_type) if signature_type is not None else -1
        )
        if expected and expected not in client.wallet_type.upper():
            logger.warning(
                "Wallet %s is a %s wallet; stored signature type %s (%s) is not used",
                client.wallet, client.wallet_type, signature_type, expected,
            )
        return client

    def get_clob_client_for_request(self) -> Optional[TradingClient]:
        """Get CLOB client for current Flask request context.
        
        This method uses Flask's `g` object to store the client for the duration
        of a single request. If user is authenticated, returns authenticated client.
        Otherwise, returns unauthenticated client.
        
        This is the preferred method for use in Flask route handlers.
        
        Returns:
            TradingClient instance or None if not in request context
        """
        try:
            from flask import g, has_request_context
            
            # Only works within Flask request context
            if not has_request_context():
                return None
            
            # Check if already created for this request
            if hasattr(g, 'clob_client'):
                return g.clob_client
            
            # Get current user from g (set by @require_auth decorator)
            user = getattr(g, 'current_user', None)
            
            if user:
                # User is authenticated - get authenticated client
                user_id = user.get('id')
                client = self.get_authenticated_clob_client(user_id)
            else:
                # User not authenticated - use global unauthenticated client
                client = self.clob_client
            
            # Cache in g for this request (so we don't recreate it)
            g.clob_client = client
            
            return client
        
        except ImportError:
            # Flask not available (e.g., in background worker)
            return None
        except Exception as e:
            print(f"Error getting CLOB client for request: {e}")
            return None
    
    def get_authenticated_clob_client(self, user_id: str) -> Optional[TradingClient]:
        """Get or create an authenticated CLOB client for a specific user.
        
        This method loads user credentials from the database, decrypts them,
        and creates/returns a cached CLOB client for that user.
        
        Use this method for:
        - Background workers (order execution, monitoring)
        - Admin operations
        - Any code that needs a client but isn't in a Flask request context
        
        Args:
            user_id: User ID
            
        Returns:
            Authenticated TradingClient instance or None if credentials not found/invalid
        """
        # Check cache first
        with self._clients_lock:
            if user_id in self._user_clob_clients:
                return self._user_clob_clients[user_id]
            build_lock = self._client_build_locks.setdefault(user_id, threading.Lock())

        # Concurrent misses for one user (several live markets warm at once after a restart) sign in once: the
        # others wait here and get the same client, with its warm market records and its connections.
        with build_lock:
            with self._clients_lock:
                if user_id in self._user_clob_clients:
                    return self._user_clob_clients[user_id]
            return self._build_authenticated_clob_client(user_id)

    def _build_authenticated_clob_client(self, user_id: str) -> Optional[TradingClient]:
        """Sign in one user's client from the stored credentials and cache it (the caller holds its build lock)."""
        # Load credentials from database
        try:
            from _core.database_service import database_service
            from _core.encryption_service import encryption_service
            
            # Validate user_id
            if not user_id:
                logger.error(f"get_authenticated_clob_client called with None or empty user_id")
                return None
            
            
            query = """
                SELECT 
                    encrypted_private_key,
                    encrypted_api_key,
                    encrypted_api_secret,
                    encrypted_api_passphrase,
                    funder_address,
                    signature_type,
                    encryption_iv
                FROM user_credentials
                WHERE user_id = %s
            """
            
            encrypted_creds = database_service.execute_query(query, (user_id,), fetch_one=True)

            if not encrypted_creds:
                logger.warning(
                    f"No credentials found in user_credentials table for user_id: {user_id}. "
                    f"User may need to set up their Polymarket API credentials."
                )
                # Check if user exists in users table
                user_check_query = "SELECT id FROM users WHERE id = %s"
                user_exists = database_service.execute_query(user_check_query, (user_id,), fetch_one=True)
                if not user_exists:
                    logger.error(f"User {user_id} does not exist in users table")
                return None
            
            # Decrypt the private key only: the client derives its API credentials from it below. (The
            # api_key, api_secret and api_passphrase fields saved before the per-field IV cannot be decrypted.)
            stored_private_key = encrypted_creds.get("encrypted_private_key")
            if not stored_private_key:
                logger.error(f"No private key stored for user {user_id}")
                return None
            
            # Strip whitespace from credentials to avoid authentication issues
            private_key = encryption_service.decrypt_field(stored_private_key, encrypted_creds.get("encryption_iv")).strip()
            funder = encrypted_creds.get("funder_address")
            funder = funder.strip() if isinstance(funder, str) else funder
            signature_type = encrypted_creds.get("signature_type")
            
            
            if not private_key:
                logger.error(f"Missing required private_key for user {user_id}")
                return None

            client = self.create_auth_client(
                private_key=private_key,
                funder=funder,
                signature_type=signature_type,
            )
            if client is None:
                return None

            # Cache the client; a client cached in the meantime (another path) wins, and the new one is closed.
            with self._clients_lock:
                existing = self._user_clob_clients.get(user_id)
                if existing is None:
                    self._user_clob_clients[user_id] = client
            if existing is not None:
                try:
                    client.close()
                except Exception:
                    pass
                return existing
            
            return client
        
        except Exception as e:
            logger.error(f"Error creating authenticated CLOB client for user {user_id}: {e}")
            return None

    def get_cached_authenticated_clob_client(self, user_id: str) -> Optional[TradingClient]:
        """Return a cached authenticated CLOB client without performing I/O."""
        if not user_id:
            logger.error("get_cached_authenticated_clob_client called with None or empty user_id")
            return None

        with self._clients_lock:
            return self._user_clob_clients.get(user_id)
    
    def invalidate_user_client(self, user_id: str) -> None:
        """Invalidate cached CLOB client for a user (e.g., when credentials are updated).
        
        Args:
            user_id: User ID
        """
        with self._clients_lock:
            client = self._user_clob_clients.pop(user_id, None)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ========== core API (Data API) Methods - User Data ==========

    @staticmethod
    def _positions_v2_params(
        user_addr: str,
        *,
        status: str = "OPEN",
        market: Optional[List[str]] = None,
        event_ids: Optional[List[int]] = None,
        size_threshold: float = 0.0,
        redeemable: Optional[bool] = None,
        mergeable: Optional[bool] = None,
        sort_by: Optional[str] = None,
        sort_direction: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"user": user_addr, "status": status}
        if redeemable:     params["status"] = "REDEEMABLE"
        elif mergeable:    params["status"] = "MERGEABLE"
        if market:         params["condition"] = ",".join(market)
        if event_ids:      params["event_id"] = ",".join(map(str, event_ids))
        if size_threshold and size_threshold > 0:
            params["filter_type"] = "TOKENS"
            params["filter_amount"] = size_threshold
        sort = _DATA_V2_POSITION_SORTS.get(str(sort_by or "").upper())
        if sort:           params["sort_by"] = sort
        if sort_direction: params["sort_direction"] = sort_direction
        if title:          params["title"] = title
        return params

    @staticmethod
    def get_positions(
        user_addr: str,
        *,
        limit: int = 100,
        offset: int = 0,
        market: Optional[List[str]] = None,
        event_ids: Optional[List[int]] = None,
        size_threshold: float = 0.0,
        redeemable: Optional[bool] = None,
        mergeable: Optional[bool] = None,
        sort_by: Optional[str] = None,
        sort_direction: Optional[str] = None,
        title: Optional[str] = None,
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Get active positions for a user; propagate failures to avoid partial totals."""
        params = PolymarketAPIService._positions_v2_params(
            user_addr, market=market, event_ids=event_ids, size_threshold=size_threshold,
            redeemable=redeemable, mergeable=mergeable, sort_by=sort_by,
            sort_direction=sort_direction, title=title,
        )
        try:
            return _data_v2_rows(
                "/v2/positions", params, offset=offset, limit=max(1, min(int(limit), 1000)),
                timeout=timeout, fetch=_fetch_positions_v2,
            )
        except (RequestException, ValueError) as e:
            print(f"Warning: Failed to get positions for {user_addr}: {e}")
            raise

    @staticmethod
    def get_all_positions(user_addr: str, timeout: float = 20.0, **kwargs) -> List[Dict[str, Any]]:
        """Get all active positions for a user (cursor paginated).

        Pagination fails closed on a request error; the rows from only the first
        pages would produce a plausible but false PnL.
        """
        kwargs.pop("offset", None)
        kwargs.pop("raise_on_error", None)
        page_size = max(1, min(int(kwargs.pop("limit", 500)), 1000))
        params = PolymarketAPIService._positions_v2_params(user_addr, **kwargs)
        return _data_v2_walk(
            "/v2/positions", params, page_size=page_size, timeout=timeout, fetch=_fetch_positions_v2,
        )

    @staticmethod
    def get_closed_positions(
        user_addr: str,
        *,
        limit: int = 100,
        offset: int = 0,
        sort_by: Optional[str] = "TIMESTAMP",
        sort_direction: Optional[str] = "ASC",
        title: Optional[str] = None,
        raise_on_error: bool = False,
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Get closed positions for a user; ``title`` filters by market title server-side."""
        params = PolymarketAPIService._positions_v2_params(
            user_addr, status="CLOSED", sort_by=sort_by, sort_direction=sort_direction, title=title,
        )
        try:
            return _data_v2_rows(
                "/v2/positions", params, offset=offset, limit=max(1, min(int(limit), 1000)),
                timeout=timeout, fetch=_fetch_closed_positions_v2,
            )
        except (RequestException, ValueError) as error:
            print(f"Warning: Failed to get closed positions for {user_addr}: {error}", flush=True)
            if raise_on_error:
                raise
            return []

    @staticmethod
    def get_top_realized_pnl_positions(
        user_addr: str,
        *,
        limit: int = 10,
        sort_direction: str = "DESC",
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Get closed positions sorted by realized PNL."""
        params = {"user": user_addr, "status": "CLOSED", "sort_by": "REALIZED_PNL", "sort_direction": sort_direction}
        try:
            return _data_v2_rows("/v2/positions", params, limit=max(1, min(int(limit), 1000)), timeout=timeout)
        except (RequestException, ValueError) as e:
            print(f"Warning: Failed to get top realized PNL for {user_addr}: {e}")
            return []

    @staticmethod
    def get_all_closed_positions(user_addr: str, timeout: float = 20.0, **kwargs) -> List[Dict[str, Any]]:
        """Get all closed positions for a user (cursor paginated), one row per outcome token."""
        kwargs.pop("offset", None)
        kwargs.pop("raise_on_error", None)
        page_size = max(1, min(int(kwargs.pop("limit", 500)), 1000))
        params = PolymarketAPIService._positions_v2_params(
            user_addr, status="CLOSED",
            sort_by=kwargs.pop("sort_by", "TIMESTAMP"),
            sort_direction=kwargs.pop("sort_direction", "ASC"),
            title=kwargs.pop("title", None),
        )
        rows = _data_v2_walk(
            "/v2/positions", params, page_size=page_size, timeout=timeout, fetch=_fetch_closed_positions_v2,
        )
        # A stable key drops a row repeated at a page boundary, so realized PnL is not inflated.
        out, seen = [], set()
        for position in rows:
            condition_id = str(position.get("conditionId") or "").lower()
            asset = str(position.get("asset") or "")
            if condition_id and asset:
                if (condition_id, asset) in seen:
                    continue
                seen.add((condition_id, asset))
            out.append(position)
        return out
    
    @staticmethod
    def get_user_activity(
        user_addr: str,
        *,
        limit: int = 100,
        offset: int = 0,
        market: Optional[List[str]] = None,
        event_ids: Optional[List[int]] = None,
        activity_types: Optional[List[str]] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        sort_by: str = "TIMESTAMP",
        sort_direction: str = "DESC",
        side: Optional[str] = None,
        timeout: float = 20.0,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get user activity from /v2/activity.

        Args:
            user_addr: User wallet address
            limit: Maximum number of results (default: 100, max: 1000)
            offset: Row offset; bridged to the v2 cursor
            market: List of condition IDs to filter by (max 20)
            event_ids: List of event IDs to filter by
            activity_types: List of activity types (TRADE, SPLIT, MERGE, REDEEM, REWARD, CONVERSION, MAKER_REBATE)
            start: Start timestamp (v2 default: three years back)
            end: End timestamp
            sort_by: Ignored; v2 sorts by TIMESTAMP only
            sort_direction: Sort direction (ASC, DESC)
            side: Filter by side (BUY, SELL)
            timeout: Request timeout in seconds
            raise_on_error: Re-raise HTTP errors instead of returning []

        Returns:
            List of activity objects (v1 field names)
        """
        params: Dict[str, Any] = {
            "user": user_addr,
            "sort_by": "TIMESTAMP",
            "sort_direction": sort_direction,
        }
        if market:
            params["condition"] = ",".join(market)
        if event_ids:
            params["event_id"] = ",".join(map(str, event_ids))
        if activity_types:
            params["type"] = ",".join(activity_types)
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        if side:
            params["side"] = side

        try:
            return _data_v2_rows(
                "/v2/activity", params, offset=max(0, int(offset)),
                limit=max(1, min(int(limit), 1000)), timeout=timeout,
            )
        except (RequestException, ValueError) as e:
            if raise_on_error:
                raise
            print(f"Warning: Failed to get user activity for {user_addr}: {e}")
            return []

    @staticmethod
    def get_public_profile(address: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        """Polymarket display name and profile image for a wallet."""
        address = (address or "").strip()
        if not address:
            return None
        try:
            response = requests.get(
                f"{PolymarketAPIService.GAMMA_API}/public-profile",
                params={"address": address},
                timeout=timeout,
                headers={"User-Agent": "polymarket-profiler/0.1"},
            )
            if response.status_code in (404, 422):
                return None
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else None
        except RequestException as error:
            logger.warning("Failed to get public profile for %s: %s", address, error)
            return None

    @staticmethod
    def get_user_pnl(
        user_addr: str,
        *,
        interval: str = "all",
        fidelity: str = "1d",
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Return Polymarket's PnL timeseries (the v2 API behind polymarket.com's profile chart).

        Each point has ``timestamp`` (unix seconds) and the metrics of
        ``get_user_stats``: ``trade_pnl`` (before fees), ``position_pnl``
        (after fees) and ``economic_pnl`` (after fees, plus rebates/rewards).
        """
        if interval not in PolymarketAPIService.USER_PNL_INTERVALS:
            raise ValueError("Invalid PnL interval")
        if fidelity not in PolymarketAPIService.USER_PNL_FIDELITIES:
            raise ValueError("Invalid PnL fidelity")

        r = requests.get(
            f"{PolymarketAPIService.CORE_API}/v2/user-pnl",
            params={"user": user_addr, "interval": interval, "fidelity": fidelity},
            timeout=timeout,
            headers={"User-Agent": "polymarket-profiler/0.1"},
        )
        r.raise_for_status()
        points = ((r.json() or {}).get("data") or {}).get("points")
        return points if isinstance(points, list) else []

    @staticmethod
    def get_user_stats(user_addr: str, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        """Polymarket's profile stats, including its all-time PnL breakdown.

        ``all_time_pnl.trade_pnl`` is the profile's "Total PnL" and excludes
        fees; ``fees_paid`` is negative and ``trade_pnl + fees_paid == position_pnl``.
        ``fees`` is the gross charge: ``fees_paid - fees_refunded``.
        """
        r = requests.get(
            f"{PolymarketAPIService.CORE_API}/v2/user-stats",
            params={"user": user_addr},
            timeout=timeout,
            headers={"User-Agent": "polymarket-profiler/0.1"},
        )
        r.raise_for_status()
        data = (r.json() or {}).get("data")
        return data if isinstance(data, dict) else None

    LEADERBOARD_PERIODS = {"DAY", "WEEK", "MONTH", "ALL"}
    LEADERBOARD_ORDER_BY = {"PNL", "VOL"}
    LEADERBOARD_CATEGORIES = {
        "OVERALL", "POLITICS", "SPORTS", "ESPORTS", "CRYPTO", "CULTURE",
        "MENTIONS", "WEATHER", "ECONOMICS", "TECH", "FINANCE",
    }

    @staticmethod
    def get_leaderboard(
        *,
        time_period: str = "DAY",
        order_by: str = "PNL",
        category: str = "OVERALL",
        limit: int = 25,
        offset: int = 0,
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Return Polymarket's public trader leaderboard for a period."""
        if time_period not in PolymarketAPIService.LEADERBOARD_PERIODS:
            raise ValueError("Invalid leaderboard period")
        if order_by not in PolymarketAPIService.LEADERBOARD_ORDER_BY:
            raise ValueError("Invalid leaderboard order")
        if category not in PolymarketAPIService.LEADERBOARD_CATEGORIES:
            raise ValueError("Invalid leaderboard category")
        if not 1 <= limit <= 50:
            raise ValueError("Invalid leaderboard limit")
        if not 0 <= offset <= 1000:
            raise ValueError("Invalid leaderboard offset")

        params = {
            "time_period": time_period.lower(),
            "sort_by": "VOLUME" if order_by == "VOL" else "PNL",
            "category": category.lower(),
        }
        return _data_v2_rows("/v2/leaderboard", params, offset=offset, limit=limit, timeout=timeout)

    # ========== CLOB API Methods - Order Books & Pricing ==========

    @staticmethod
    def get_order_book(token_id: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Get order book for a token."""
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/book", params={"token_id": token_id}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        try:
            r.raise_for_status()
        except HTTPError as e:
            if r.status_code == 404:
                raise ValueError(f"Market not found or expired for token_id: {token_id}")
            raise
        return r.json()

    @staticmethod
    def get_multiple_order_books(token_ids: List[str], timeout: float = 20.0) -> Dict[str, Any]:
        """Get multiple order books by posting a list of token IDs."""
        r = requests.post(f"{PolymarketAPIService.CLOB_API}/books", json={"token_ids": token_ids}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def get_price(token_id: str, side: str, timeout: float = 20.0) -> float:
        """Get price for a token.
        
        Args:
            token_id: Token ID
            side: Side ('BUY' or 'SELL')
            timeout: Request timeout in seconds
            
        Returns:
            Price as float (0-1 range)
        """
        params = {"token_id": token_id,
                  "side": side}
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/price", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        try:
            r.raise_for_status()
        except HTTPError as e:
            if r.status_code == 404:
                raise ValueError(f"Market not found or expired for token_id: {token_id}")
            raise
        
        response_data = r.json()
        price_value = response_data.get("price", 0)
        
        # Convert to float if it's a string or other type
        if isinstance(price_value, str):
            try:
                return float(price_value)
            except (ValueError, TypeError):
                logger.warning(f"Failed to convert price string '{price_value}' to float for token {token_id}")
                return 0.0
        elif isinstance(price_value, (int, float)):
            return float(price_value)
        else:
            logger.warning(f"Unexpected price type {type(price_value)} for token {token_id}, defaulting to 0.0")
            return 0.0

    @staticmethod
    def get_prices(token_ids: List[str], side: Optional[str] = None, timeout: float = 20.0) -> Dict[str, Any]:
        """Get prices for multiple tokens."""
        params = {"token_ids": ",".join(token_ids)}
        if side:
            params["side"] = side
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/prices", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def get_midpoint(token_id: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Get midpoint price for a token."""
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/midpoint", params={"token_id": token_id}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def get_midprices(token_ids: List[str], timeout: float = 20.0) -> Dict[str, Any]:
        """Get midpoint prices for multiple tokens."""
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/midprices", params={"token_ids": ",".join(token_ids)}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()
    
    @staticmethod
    def get_fee_rate(token_id: str, timeout: float = 20.0) -> int:
        """Get the taker fee rate in basis points for a token.

        CLOB V2 applies this fee at match time. It is not a field on the signed order.
        """
        try:
            r = requests.get(f"{PolymarketAPIService.CLOB_API}/fee-rate", params={"token_id": token_id}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
            r.raise_for_status()
            result = r.json()
            # The API returns fee_rate_bps or taker_fee_bps
            fee_rate = result.get("base_fee")
            return int(fee_rate)
        except Exception as e:
            logger.warning(f"Failed to get fee rate for token {token_id}: {e}, defaulting to 0")
            return 0

    @staticmethod
    def get_trades(
        *,
        user: Optional[str] = None,
        markets: Optional[List[str]] = None,
        limit: int = 10000,
        offset: int = 0,
        timeout: float = 20.0,
        event_id: Optional[str | int | List[str] | List[int]] = None,
        taker_only: bool = True,
        filter_type: Optional[str] = None,
        filter_amount: Optional[float] = None,
        side: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        max_results: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get all trades for a user, markets, or event IDs from the Data API.

        /v2/trades is cursor-paginated. This helper follows the cursor until
        there are no more results so callers receive the full trade list.

        Args:
            user: Address of the trader
            markets: List of condition IDs
            limit: Page size for each request (max 1000)
            offset: Number of leading rows to skip
            timeout: HTTP timeout in seconds
            event_id: One or more event IDs. Mutually exclusive with markets.
            taker_only: Whether to return only taker trades
            filter_type: Optional filter type, must be paired with filter_amount
            filter_amount: Optional amount filter, must be paired with filter_type
            side: Optional trade side filter (BUY or SELL)
            start: Optional lower-bound epoch-seconds timestamp
            end: Optional upper-bound epoch-seconds timestamp
            max_results: Stop after this many trades instead of paging to the offset cap

        Returns:
            List of trades (dicts)
        """
        if markets is not None and event_id is not None:
            raise ValueError("The 'markets' and 'event_id' parameters are mutually exclusive.")
        if (filter_type is None) != (filter_amount is None):
            raise ValueError("'filter_type' and 'filter_amount' must be provided together.")
        if filter_type is not None and filter_type not in {"CASH", "TOKENS"}:
            raise ValueError("'filter_type' must be either 'CASH' or 'TOKENS'.")
        if side is not None and side not in {"BUY", "SELL"}:
            raise ValueError("'side' must be either 'BUY' or 'SELL'.")

        # v1 stopped at offset 10,000; keep that bound so a busy bot wallet does not page for minutes.
        max_offset = 10000
        page_size = max(1, min(int(limit), 1000))
        skip = max(0, int(offset))
        if skip > max_offset:
            raise ValueError(f"/trades offset must be <= {max_offset}")
        params: Dict[str, Any] = {"taker_only": str(bool(taker_only)).lower()}
        if user:
            params["user"] = user
        if markets is not None:
            params["condition"] = ",".join(markets)
        elif event_id is not None:
            if isinstance(event_id, list):
                params["event_id"] = ",".join(str(value) for value in event_id)
            else:
                params["event_id"] = str(event_id)
        if filter_type is not None:
            params["filter_type"] = filter_type
            params["filter_amount"] = filter_amount
        if side:
            params["side"] = side
        if start is not None:
            params["start"] = max(0, int(start))
        if end is not None:
            params["end"] = max(0, int(end))

        cap = max_offset + page_size
        wanted = skip + max_results if max_results is not None else cap
        rows = _data_v2_walk("/v2/trades", params, page_size=page_size, max_rows=min(wanted, cap), timeout=timeout)
        if max_results is None and len(rows) >= cap:
            logger.warning("Stopped paginating /v2/trades at %s rows; more trades may exist.", cap)
        return rows[skip:]

    @staticmethod
    def get_orders(
        *,
        market: Optional[str] = None,
        asset_id: Optional[str] = None,
        limit: int = 100,
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Get active orders by market or asset."""
        params: Dict[str, Any] = {"limit": limit}
        if market:
            params["market"] = market
        if asset_id:
            params["asset_id"] = asset_id
        
        r = requests.get(f"{PolymarketAPIService.GAMMA_API}/orders", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def get_order(order_hash: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Get single order by ID."""
        r = requests.get(f"{PolymarketAPIService.GAMMA_API}/order/{order_hash}", timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    # ========== CLOB Client Methods - Market Discovery ==========

    def get_markets(self, next_cursor: Optional[str] = None) -> Dict[str, Any]:
        """Fetch a page of CLOB markets."""
        return self.public_clob.get_markets(next_cursor=next_cursor)

    @staticmethod
    def get_markets_by_condition_ids(
        condition_ids: List[str], *, closed: bool, timeout: float = 20.0
    ) -> List[Dict[str, Any]]:
        """Gamma market rows (with tags) for up to 50 condition ids. Gamma returns closed and open
        markets in separate calls, so ``closed`` picks one set."""
        params: List[tuple] = [("condition_ids", cid) for cid in condition_ids[:50]]
        params += [("include_tag", "true"), ("closed", "true" if closed else "false"), ("limit", "100")]
        r = requests.get(f"{PolymarketAPIService.GAMMA_API}/markets", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []

    @staticmethod
    def get_market_by_slug(market_slug: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Get market details by slug."""
        r = requests.get(f"{PolymarketAPIService.GAMMA_API}/markets/slug/{market_slug}", timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()
    
    def get_order_book_clob(self, token_id: str) -> Dict[str, Any]:
        """Get order book from the public CLOB."""
        return self.public_clob.get_book(token_id)

    def get_trades_clob(
        self,
        maker_address: str,
        *,
        trade_id: Optional[str] = None,
        market: Optional[str] = None,
        asset_id: Optional[str] = None,
        before: Optional[int] = None,
        after: Optional[int] = None,
        next_cursor: Optional[str] = None,
        user_id: Optional[str] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """Get trades for the authenticated user from the CLOB API (paginated).

        Retrieves trades for the authenticated user. Returns paginated results.
        Requires readonly or level 2 API key authentication.

        Args:
            maker_address: Maker address to filter trades (required). Must be 0x-prefixed 40-char hex.
            trade_id: Trade ID to filter by specific trade.
            market: Market (condition ID) to filter trades.
            asset_id: Asset ID (token ID) to filter trades.
            before: Filter trades before this Unix timestamp.
            after: Filter trades after this Unix timestamp.
            next_cursor: Cursor for pagination (base64 encoded offset). Default MA==.
            user_id: Optional user ID for authenticated client (e.g. in workers). In Flask routes, client from request context is used.
            timeout: Request timeout in seconds.

        Returns:
            TradesResponse dict with keys: limit, next_cursor, count, data.
            data is the list of trade objects. next_cursor is "LTE=" when no more pages.

        Raises:
            ValueError: If maker_address is missing or invalid.
            requests.HTTPError: On 4xx/5xx from CLOB API.
        """
        if not maker_address or not isinstance(maker_address, str):
            raise ValueError("maker_address is required and must be a non-empty string")
        if len(maker_address) != 42 or not maker_address.startswith("0x"):
            raise ValueError("maker_address must be a 0x-prefixed 40-character hex string")

        client = self.get_clob_client_for_request() if user_id is None else self.get_authenticated_clob_client(user_id)
        if client is None:
            client = self.clob_client
        if not client:
            return {"limit": 100, "next_cursor": "LTE=", "count": 0, "data": []}

        params = {
            "maker_address": maker_address,
            "id": trade_id,
            "market": market,
            "asset_id": asset_id,
            "before": before,
            "after": after,
        }
        try:
            data = client.get_trades(params)
        except Exception as e:
            logger.warning(f"CLOB get_trades failed: {e}")
            return {"limit": 100, "next_cursor": "LTE=", "count": 0, "data": []}

        if not isinstance(data, list):
            data = []
        return {
            "limit": 100,
            "next_cursor": "LTE=",
            "count": len(data),
            "data": data,
        }

    @staticmethod
    def get_price_history(token_id: str, start_ts: Optional[int] = None, end_ts: Optional[int] = None, interval: str = "max", fidelity: Optional[str] = None, timeout: float = 20.0) -> Dict[str, Any]:
        """Get price history for a token."""
        params: Dict[str, Any] = {
            "market": token_id,
            "interval": interval
        }
        if start_ts is not None:
            params["startTs"] = str(start_ts)
        if end_ts is not None:
            params["endTs"] = str(end_ts)
        if fidelity:
            params["fidelity"] = fidelity
        
        r = requests.get(f"{PolymarketAPIService.CLOB_API}/prices-history", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def get_holders(
        market_id: str,
        limit: int = 20,
        min_balance: str = "1",
        timeout: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Get holder groups for a market (condition ID) via the Data API holders endpoint."""
        params = {
            "condition": market_id,
            "limit": str(min(int(limit), 20)),
            "min_balance": str(min_balance),
        }
        r = requests.get(f"{PolymarketAPIService.CORE_API}/v2/holders", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        data = (r.json() or {}).get("data")
        return _data_v2_to_v1(data) if isinstance(data, list) else []
    
    @staticmethod
    def get_event_by_slug(event_slug: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Get event details by slug."""
        r = requests.get(f"{PolymarketAPIService.GAMMA_API}/events/slug/{event_slug}", timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _fetch_events_page(query: str, page: int, timeout: float = 20.0) -> Dict[str, Any]:
        """Fetch a single page of events."""
        params = {
            "q": query,
            "keep_closed_markets": "0",
            "search_tags": "false",
            "search_profiles": "false",
            "page": page,
            "events_status": "active",
            "limit_per_type": "100"
        }
        try:
            r = requests.get(f"{PolymarketAPIService.GAMMA_API}/public-search", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
            r.raise_for_status()
            return r.json()
        except requests.exceptions.HTTPError as e:
            print(f"Warning: Failed to fetch page {page} for query '{query}': {e}")
            return {"events": [], "pagination": {"hasMore": False}}

    @staticmethod
    def get_events_by_keyword(query: str, timeout: float = 20.0) -> List[Dict[str, Any]]:
        """Perform a public search via the CLOB API and return all events using parallel pagination."""
        # First, fetch page 1 to determine total number of pages
        first_page_result = PolymarketAPIService._fetch_events_page(query, 1, timeout=timeout)
        events = first_page_result.get("events", [])
        pagination = first_page_result.get("pagination", {})
        has_more = pagination.get("hasMore", False)
        
        if not has_more:
            return events
        
        # Estimate total pages (conservative estimate: fetch up to 10 pages initially)
        # If we need more, we'll discover it during parallel fetching
        max_pages_to_fetch = 10
        
        # Fetch remaining pages in parallel
        with ThreadPoolExecutor(max_workers=5) as executor:
            # Submit tasks for pages 2 through max_pages_to_fetch
            future_to_page = {
                executor.submit(PolymarketAPIService._fetch_events_page, query, page, timeout): page
                for page in range(2, max_pages_to_fetch + 1)
            }
            
            pages_fetched = {1: first_page_result}  # Track which pages we've fetched
            all_events = events.copy()
            
            for future in as_completed(future_to_page):
                page = future_to_page[future]
                try:
                    result = future.result()
                    page_events = result.get("events", [])
                    if page_events:
                        all_events.extend(page_events)
                        pages_fetched[page] = result
                        
                        # Check if this page indicates more pages exist
                        if result.get("pagination", {}).get("hasMore") and page == max_pages_to_fetch:
                            # Need to fetch more pages - do another batch
                            additional_pages = []
                            current_page = max_pages_to_fetch + 1
                            while True:
                                page_result = PolymarketAPIService._fetch_events_page(query, current_page, timeout=timeout)
                                page_events = page_result.get("events", [])
                                if not page_events:
                                    break
                                additional_pages.extend(page_events)
                                if not page_result.get("pagination", {}).get("hasMore"):
                                    break
                                current_page += 1
                            all_events.extend(additional_pages)
                except Exception as e:
                    print(f"Warning: Failed to fetch page {page} for query '{query}': {e}")
                    continue
        
        return all_events

    @staticmethod
    def get_events(timeout: float = 20.0) -> List[Dict[str, Any]]:
        """Fetch general active events."""
        try:
            r = requests.get(f"{PolymarketAPIService.GAMMA_API}/events", params={"active": "true", "limit": 100}, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
            r.raise_for_status()
            return r.json()
        except Exception as e:
            print(f"Warning: Failed to get events: {e}")
            return []
    
    @staticmethod
    def public_search(
        query: str,
        *,
        page: int = 1,
        limit_per_type: int = 10,
        events_status: str = "active",
        search_tags: bool = True,
        search_profiles: bool = True,
        keep_closed_markets: int = 0,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """
        Perform a public search across events, markets, tags, and profiles.
        
        Args:
            query: Search query text
            page: Pagination index (default: 1)
            limit_per_type: Maximum results per entity type (default: 10)
            events_status: Filter events by status (default: "active")
            search_tags: Include tag results (default: True)
            search_profiles: Include profile results (default: True)
            keep_closed_markets: Include closed markets (0 or 1, default: 0)
            timeout: Request timeout in seconds
        
        Returns:
            Dictionary containing:
                - events: List of Event objects
                - tags: List of SearchTag objects
                - profiles: List of Profile objects
                - pagination: Pagination metadata
        """
        params = {
            "q": query,
            "page": page,
            "limit_per_type": limit_per_type,
            "events_status": events_status,
            "search_tags": "true" if search_tags else "false",
            "search_profiles": "true" if search_profiles else "false",
            "keep_closed_markets": keep_closed_markets,
        }
        
        try:
            r = requests.get(f"{PolymarketAPIService.GAMMA_API}/public-search", params=params, timeout=timeout, headers={"User-Agent": "polymarket-profiler/0.1"})
            r.raise_for_status()
            response_data = r.json()
            
            return response_data
        except requests.exceptions.HTTPError as e:
            print(f"Warning: Failed to perform public search for '{query}': {e}")
            return {
                "events": [],
                "tags": [],
                "profiles": [],
                "pagination": {"hasMore": False, "totalResults": 0}
            }

    @staticmethod
    def _empty_redeem_result() -> Dict[str, Any]:
        return {
            "success": False,
            "redeemed_conditions": [],
            "transactions": [],
            "errors": [],
            "total_redeemed": 0,
        }

    def _load_redeem_user_context(self, user_id: str) -> Dict[str, str]:
        """Load wallet, private key, and holder address for redemption."""
        from _core.database_service import database_service
        from _core.encryption_service import encryption_service

        user_query = "SELECT wallet_address FROM users WHERE id = %s"
        user = database_service.execute_query(user_query, (user_id,), fetch_one=True)
        if not user:
            raise ValueError(f"User {user_id} not found")

        wallet_address = (user.get("wallet_address") or "").strip()
        if not wallet_address:
            raise ValueError(f"User {user_id} has no wallet address")

        creds_query = """
            SELECT encrypted_private_key, encryption_iv, funder_address
            FROM user_credentials
            WHERE user_id = %s
        """
        encrypted_creds = database_service.execute_query(creds_query, (user_id,), fetch_one=True)
        if not encrypted_creds:
            raise ValueError(f"No credentials found for user {user_id}")

        iv = encrypted_creds.get("encryption_iv")
        if not iv:
            raise ValueError("Missing encryption IV for credentials")

        decrypted = encryption_service.decrypt_credentials(encrypted_creds, iv)
        private_key = (decrypted.get("private_key") or "").strip()
        if not private_key:
            raise ValueError("Failed to decrypt private key")

        funder_address = (encrypted_creds.get("funder_address") or "").strip()
        holder_address = funder_address or wallet_address
        return {
            "wallet_address": wallet_address,
            "private_key": private_key,
            "holder_address": holder_address,
        }

    def _schedule_update_pnl_for_token_prices(self, token_prices: List[tuple[str, Any]]) -> None:
        """Run PnL update without blocking sync callers when an event loop is running."""
        fos = self.future_orders_service
        if fos is None:
            return

        async def _run() -> None:
            try:
                await fos.update_pnl_for_token_prices_async(token_prices)
            except Exception:
                logger.exception("update_pnl_for_token_prices_async failed")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_run())
        else:
            loop.create_task(_run())

    def _get_redeemable_condition_ids(
        self,
        holder_address: str,
        *,
        timeout: float,
    ) -> List[str]:
        """Return sorted unique condition IDs for redeemable positions."""
        redeemable_positions = self.get_all_positions(
            holder_address,
            redeemable=True,
            timeout=timeout,
        )
        if not redeemable_positions:
            return []

        token_prices: List[tuple[str, Any]] = [
            (pos.get("asset"), pos.get("curPrice"))
            for pos in redeemable_positions
            if pos.get("asset") and pos.get("curPrice") is not None
        ]
        logger.info(f"Token prices: {token_prices}")
        if token_prices and self.future_orders_service is not None:
            self._schedule_update_pnl_for_token_prices(token_prices)

        condition_ids = {
            pos.get("conditionId")
            for pos in redeemable_positions
            if pos.get("conditionId")
        }
        return sorted(condition_ids)

    def _resolve_redeem_execution_wallet(
        self,
        w3: Any,
        *,
        holder_checksum: str,
        wallet_checksum: str,
    ) -> Dict[str, Any]:
        """Resolve whether redemption should run directly or via a Safe proxy."""
        execution = {"use_safe_proxy": False, "safe_contract": None}
        if holder_checksum.lower() == wallet_checksum.lower():
            return execution

        code = w3.eth.get_code(holder_checksum)
        if not code:
            raise ValueError(
                "Redeem aborted: positions are held by "
                f"{holder_checksum} but the available private key signs for {wallet_checksum}."
            )

        safe_contract = w3.eth.contract(address=holder_checksum, abi=self.SAFE_ABI)
        try:
            safe_owners = [w3.to_checksum_address(owner) for owner in safe_contract.functions.getOwners().call()]
            safe_threshold = int(safe_contract.functions.getThreshold().call())
        except Exception as safe_error:
            raise ValueError(
                f"Redeem aborted: holder wallet {holder_checksum} is a contract, but it is not a "
                f"supported Safe proxy: {safe_error}"
            ) from safe_error

        if safe_threshold != 1 or safe_owners != [wallet_checksum]:
            raise ValueError(
                f"Redeem aborted: holder wallet {holder_checksum} is a Safe with owners {safe_owners} "
                f"and threshold {safe_threshold}; this code only supports a 1-of-1 Safe owned by "
                f"{wallet_checksum}."
            )

        execution["use_safe_proxy"] = True
        execution["safe_contract"] = safe_contract
        return execution

    @staticmethod
    def _condition_id_to_bytes32(condition_id: str) -> bytes:
        condition_hex = condition_id[2:] if condition_id.startswith("0x") else condition_id
        condition_bytes = bytes.fromhex(condition_hex)
        if len(condition_bytes) < 32:
            return b"\x00" * (32 - len(condition_bytes)) + condition_bytes
        if len(condition_bytes) > 32:
            return condition_bytes[:32]
        return condition_bytes
    
    @staticmethod
    def _redeem_through_relayer(client: TradingClient, condition_ids: List[str], result: Dict[str, Any]) -> Dict[str, Any]:
        """Redeem a Proxy or Deposit Wallet's positions gas-free; these wallets cannot redeem with a direct tx."""
        if not client.relays:
            result["errors"].append(
                f"Redeem skipped: wallet {client.wallet} ({client.wallet_type}) needs a Relayer API key of its signer "
                "(POLYMARKET_RELAYER_API_KEY, POLYMARKET_RELAYER_API_KEY_ADDRESS)."
            )
            return result
        for condition_id in condition_ids:
            try:
                result["transactions"].append(client.redeem(condition_id))
                result["redeemed_conditions"].append(condition_id)
                result["total_redeemed"] += 1
            except Exception as e:
                error_msg = f"Error redeeming condition {condition_id} through the relayer: {e}"
                logger.error(error_msg)
                result["errors"].append(error_msg)
        result["success"] = result["total_redeemed"] > 0
        return result

    def redeem_all_positions(
        self,
        user_id: str,
        *,
        rpc_url: Optional[str] = None,
        timeout: float = 20.0
    ) -> Dict[str, Any]:
        """Redeem all redeemable positions for a user.
        
        This function:
        1. Loads the user's wallet and encrypted private key from the database
        2. Fetches all redeemable positions from the Polymarket API
        3. Groups positions by condition_id
        4. Calls redeemPositions() on the CTF contract for each unique condition_id
        
        Returns a dict with:
        - success: True only if at least one condition was actually redeemed on-chain
        - redeemed_conditions: List of condition IDs that were redeemed
        - transactions: List of successful transaction hashes
        - errors: List of any errors encountered (including on-chain reverts)
        - total_redeemed: Number of conditions successfully redeemed
        """
        result: Dict[str, Any] = self._empty_redeem_result()

        try:
            user_ctx = self._load_redeem_user_context(user_id)
            private_key = user_ctx["private_key"]
            holder_address_raw = user_ctx["holder_address"]

            condition_ids = self._get_redeemable_condition_ids(holder_address_raw, timeout=timeout)
            if not condition_ids:
                return result

            client = self.get_authenticated_clob_client(user_id)
            if client is not None and client.wallet_type in ("POLY_PROXY", "DEPOSIT_WALLET"):
                return self._redeem_through_relayer(client, condition_ids, result)

            from web3 import Web3
            rpc = rpc_url or self.POLYGON_RPC
            w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 10}))

            if not w3.is_connected():
                msg = f"Failed to connect to Polygon RPC: {rpc}"
                logger.error(msg)
                result["errors"].append(msg)
                return result

            try:
                chain_id = w3.eth.chain_id
            except Exception as chain_error:
                logger.warning(f"Failed to fetch chainId from RPC {rpc}: {chain_error}")
                chain_id = 137  # default to Polygon mainnet

            ctf_address = w3.to_checksum_address(self.CTF_CONTRACT_ADDRESS)
            usdc_e_address = w3.to_checksum_address(self.USDC_E_CONTRACT)
            ctf_contract = w3.eth.contract(address=ctf_address, abi=self.CTF_ABI)

            try:
                account = w3.eth.account.from_key(private_key)
            except Exception as account_error:
                result["errors"].append(f"Failed to derive account from private key: {account_error}")
                return result

            wallet_checksum = w3.to_checksum_address(account.address)
            holder_checksum = w3.to_checksum_address(holder_address_raw)
            zero_address = w3.to_checksum_address("0x0000000000000000000000000000000000000000")

            try:
                execution_ctx = self._resolve_redeem_execution_wallet(
                    w3,
                    holder_checksum=holder_checksum,
                    wallet_checksum=wallet_checksum,
                )
            except ValueError as wallet_mode_error:
                msg = str(wallet_mode_error)
                logger.error(msg)
                result["errors"].append(msg)
                return result
            use_safe_proxy = execution_ctx["use_safe_proxy"]
            safe_contract = execution_ctx["safe_contract"]

            try:
                balance_wei = w3.eth.get_balance(wallet_checksum)
                if balance_wei == 0:
                    msg = f"Insufficient MATIC balance for gas on Polygon for wallet {wallet_checksum}: 0 MATIC"
                    logger.error(msg)
                    result["errors"].append(msg)
                    return result
            except Exception as balance_error:
                msg = f"Failed to fetch MATIC balance for wallet {wallet_checksum}: {balance_error}"
                logger.error(msg)
                result["errors"].append(msg)
                return result

            parent_collection_id = bytes(32)  # 32 zero bytes for Polymarket markets
            index_sets = [1, 2]  # Redeem both outcomes (only winning pays)

            try:
                current_nonce = w3.eth.get_transaction_count(wallet_checksum, "pending")
            except Exception as nonce_error:
                msg = f"Failed to fetch starting nonce for wallet {wallet_checksum}: {nonce_error}"
                logger.error(msg)
                result["errors"].append(msg)
                return result

            for condition_id in condition_ids:
                try:
                    condition_bytes = self._condition_id_to_bytes32(condition_id)

                    nonce = current_nonce
                    base_gas_price = w3.eth.gas_price
                    gas_price = int(base_gas_price * 1.2)
                    logger.debug(
                        f"Gas price for redeem condition {condition_id}: base={base_gas_price}, bumped={gas_price}"
                    )

                    redeem_fn = ctf_contract.functions.redeemPositions(
                        usdc_e_address,
                        parent_collection_id,
                        condition_bytes,
                        index_sets,
                    )

                    if use_safe_proxy:
                        redeem_data = ctf_contract.encodeABI(
                            fn_name="redeemPositions",
                            args=[
                                usdc_e_address,
                                parent_collection_id,
                                condition_bytes,
                                index_sets,
                            ],
                        )

                        # Validate that the Safe-held position can actually redeem before sending.
                        redeem_fn.estimate_gas(
                            {
                                "from": holder_checksum,
                                "chainId": chain_id,
                            }
                        )

                        safe_nonce = int(safe_contract.functions.nonce().call())
                        safe_tx_hash = safe_contract.functions.getTransactionHash(
                            ctf_address,
                            0,
                            bytes.fromhex(redeem_data[2:]),
                            0,
                            0,
                            0,
                            0,
                            zero_address,
                            zero_address,
                            safe_nonce,
                        ).call()
                        safe_signature = w3.eth.account._sign_hash(safe_tx_hash, private_key).signature

                        exec_tx_fn = safe_contract.functions.execTransaction(
                            ctf_address,
                            0,
                            bytes.fromhex(redeem_data[2:]),
                            0,
                            0,
                            0,
                            0,
                            zero_address,
                            zero_address,
                            safe_signature,
                        )

                        try:
                            estimated_gas = exec_tx_fn.estimate_gas(
                                {
                                    "from": wallet_checksum,
                                    "nonce": nonce,
                                    "chainId": chain_id,
                                }
                            )
                            gas_limit = int(estimated_gas * 1.2)
                            logger.debug(
                                f"Estimated Safe exec gas for condition {condition_id}: {estimated_gas}, using {gas_limit}"
                            )
                        except Exception as gas_error:
                            logger.warning(
                                f"Safe gas estimation failed for condition {condition_id}: {gas_error}, using default 700000"
                            )
                            gas_limit = 700000

                        tx = exec_tx_fn.build_transaction(
                            {
                                "from": wallet_checksum,
                                "nonce": nonce,
                                "gas": gas_limit,
                                "gasPrice": gas_price,
                                "chainId": chain_id,
                            }
                        )
                    else:
                        # Estimate gas for direct EOA redemption.
                        try:
                            estimated_gas = redeem_fn.estimate_gas(
                                {
                                    "from": wallet_checksum,
                                    "nonce": nonce,
                                    "chainId": chain_id,
                                }
                            )
                            gas_limit = int(estimated_gas * 1.2)
                            logger.debug(
                                f"Estimated gas for condition {condition_id}: {estimated_gas}, using {gas_limit} with buffer"
                            )
                        except Exception as gas_error:
                            logger.warning(
                                f"Gas estimation failed for condition {condition_id}: {gas_error}, using default 500000"
                            )
                            gas_limit = 500000

                        tx = redeem_fn.build_transaction(
                            {
                                "from": wallet_checksum,
                                "nonce": nonce,
                                "gas": gas_limit,
                                "gasPrice": gas_price,
                                "chainId": chain_id,
                            }
                        )

                    signed_tx = w3.eth.account.sign_transaction(tx, private_key)
                    tx_hash = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
                    current_nonce += 1

                    # Wait for receipt and only count as redeemed if tx succeeded on-chain.
                    try:
                        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
                    except Exception as wait_err:
                        error_msg = (
                            f"Condition {condition_id}: tx {tx_hash.hex()} sent but receipt wait failed: {wait_err}"
                        )
                        logger.error(error_msg)
                        result["errors"].append(error_msg)
                        continue

                    if receipt.get("status") == 1:
                        result["redeemed_conditions"].append(condition_id)
                        result["transactions"].append(tx_hash.hex())
                        result["total_redeemed"] += 1
                    else:
                        # Tx was mined but reverted (status 0) - get real revert reason if possible
                        revert_reason = "unknown"
                        try:
                            reverted_tx = w3.eth.get_transaction(tx_hash)
                            if reverted_tx and reverted_tx.get("input"):
                                w3.eth.call(
                                    {
                                        "from": wallet_checksum,
                                        "to": ctf_address,
                                        "data": reverted_tx["input"],
                                        "gas": reverted_tx.get("gas", gas_limit),
                                        "value": reverted_tx.get("value", 0),
                                    },
                                    block_identifier=receipt["blockNumber"],
                                )
                        except Exception as call_err:
                            revert_reason = str(call_err).strip()

                        error_msg = (
                            f"Condition {condition_id}: tx {tx_hash.hex()} reverted on-chain (nothing redeemed). "
                            f"Reason: {revert_reason}"
                        )
                        logger.warning(error_msg)
                        result["errors"].append(error_msg)

                except Exception as e:
                    error_msg = f"Error redeeming condition {condition_id}: {e}"
                    logger.error(error_msg, exc_info=True)
                    result["errors"].append(error_msg)

            # success == at least one condition actually redeemed on-chain
            result["success"] = result["total_redeemed"] > 0

        except Exception as e:
            error_msg = f"Error in redeem_all_positions: {e}"
            logger.error(error_msg, exc_info=True)
            result["errors"].append(error_msg)

        return result
