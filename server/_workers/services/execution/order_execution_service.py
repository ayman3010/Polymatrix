"""Order execution service for executing future orders when trigger conditions are met."""

import asyncio
import concurrent.futures
import datetime
import json
import logging
import math
import os
import threading
import time
import weakref
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

import httpx
from polymarket.errors import RateLimitError, RequestRejectedError, TransportError, UserInputError
from _clients.clob_trading_client import PublicClob, TradingClient, error_status
from _core.database_service import database_service
from _core.order_constants import (
    ORDER_SIZE_USDC_INCREASE_FACTOR as DEFAULT_ORDER_SIZE_USDC_INCREASE_FACTOR,
    TRIGGER_PRICE_REDUCTION_FACTOR as DEFAULT_TRIGGER_PRICE_REDUCTION_FACTOR,
)
from _core.service_container import container
from _services.future_orders_service import future_orders_service
from _services.updown_parameters import parse_snapshot
from _workers.services.execution.order_event_log import order_event_log, timing_ages_ms
from _workers.services.execution.paper_resting_orders import PaperRestingOrders
from _core.trading import fill_model
from _workers.services.execution.fill_latency_stream import fill_latency_stream
from _workers.services.monitoring.order_controller import OrderController
from _workers.services.monitoring.perf_probe import perf_probe

if TYPE_CHECKING:
    from _workers.services.monitoring.order_controller import OrderController as OrderControllerType


logger = logging.getLogger(__name__)

# The job of an order that was signed while its row's claim ran, and dropped (never sent) when the claim failed.
_DROPPED = object()


class _SendGate:
    """Go or drop for an order signed on one live thread while its row's claim runs on another. The signing
    thread waits on `event`; `task` (on the loop) gives the same answer, for the paths that send nothing."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self._lock = threading.Lock()
        self.go = False
        self.task: Optional[asyncio.Future] = None
        self.opened_perf: Optional[float] = None     # when the go was given: the moment the send was decided
        self.opened_us: Optional[int] = None

    def open(self, go: bool) -> None:
        """Give the answer once; a later call changes nothing."""
        with self._lock:
            if self.event.is_set():
                return
            self.go = bool(go)
            self.opened_perf = time.perf_counter()
            self.opened_us = time.time_ns() // 1000
            self.event.set()

    def wait(self, timeout_s: float) -> bool:
        """In the signing thread: True when the order may be posted. No answer in time is a drop, for good."""
        if not self.event.wait(timeout_s):
            self.open(False)
        return self.go


def _eager_task(coro) -> asyncio.Future:
    """A task that runs at once up to its first real wait (Python 3.12+), else a normal task."""
    loop = asyncio.get_running_loop()
    factory = getattr(asyncio, "eager_task_factory", None)
    if factory is not None:
        return factory(loop, coro)
    return loop.create_task(coro)


class _BookReadError(Exception):
    """The stop check of a live bot could not read a book: the order is refused (fail closed)."""


class OrderExecutionService:
    """Service for executing future orders when trigger conditions are met."""
    MAX_MARKET_ORDER_RETRIES = 2
    RETRY_DELAY_SECONDS = 0.05
    DEFAULT_MARKET_SLIPPAGE = 0.15
    # Taker fee per share is rate x (p x (1 - p)) ** exponent, paid on top of the
    # notional like a live canonical order. Read per market from the CLOB; this is
    # the crypto default when no market has been read yet.
    PAPER_FEE_FALLBACK: Tuple[float, float] = (0.07, 1.0)
    # Makers get this share of the taker fees their fills generate (paid daily, per market).
    PAPER_MAKER_REBATE_SHARE = 0.20
    # Paper depth taken per token (or per token and bot): the books of this many keys are kept.
    PAPER_DEPTH_KEYS_KEPT = 2000
    CLOB_HOST = "https://clob.polymarket.com"
    # The CLOB client's HTTP pool drops a connection after 30 s idle (httpx keepalive_expiry), so a live order
    # after a quiet spell first pays a new TCP and TLS handshake. While live bots have open rows, a light request
    # on each connection keeps it open. Without a source of live rows: for this long after the last new live market.
    CLOB_KEEP_WARM_INTERVAL_S = 4.0
    CLOB_KEEP_WARM_FOR_S = 900.0
    # The SDK keeps a market record 10 minutes, then reads it again inside the sign: give the records of the
    # live rows a fresh TTL this often.
    CLOB_MARKET_REFRESH_S = 300.0
    # A signed order waits this long at most for its row's claim (a claim takes about 1 ms).
    SEND_GATE_TIMEOUT_S = 10.0
    # The settlement hash of a live fill: read its trades this often, for this long.
    SETTLEMENT_POLL_S = 0.25
    SETTLEMENT_TIMEOUT_S = 30.0
    MIN_SLIPPAGE_TICKS = 2
    # Live taker BUY stake per bot per UTC day (USDC notional, fees not counted), for the orders whose
    # strategy asks for it (updown_parameters "daily_stake_cap": the stale-ask taker). The BUY that would go
    # past it is not sent; a SELL (an exit) is never held. Env LIVE_DAILY_STAKE_CAP_USDC; 0 or less: off.
    LIVE_DAILY_STAKE_CAP_USDC = float(os.getenv("LIVE_DAILY_STAKE_CAP_USDC", "100"))
    # A "delayed" post answer (marketable, matched after the exchange delay): poll the order this long.
    # An order still not final then is read again in the background (more slowly) this long before a person
    # must check it. So is an order whose answer was lost (a timeout, a 5xx), by its own hash.
    DELAYED_ORDER_POLL_S = 0.05
    DELAYED_ORDER_TIMEOUT_S = 3.0
    UNRESOLVED_ORDER_RECONCILE_S = 60.0
    UNRESOLVED_ORDER_POLL_S = 0.5
    FINAL_ORDER_STATUSES = frozenset({"MATCHED", "CANCELED", "INVALID"})
    # A live fill write that raises (a DB blip) is tried this often, with these waits between the tries. A fill
    # that still cannot be saved is booked again in the background this often, this long.
    LIVE_WRITE_TRIES = 3
    LIVE_WRITE_BACKOFF_S = (0.1, 0.5)
    UNBOOKED_FILL_RETRY_S = 2.0
    UNBOOKED_FILL_RETRY_FOR_S = 60.0
    # A resting post whose answer is lost: read its order (by its hash) this often, this many times.
    RESTING_READ_BACK_TRIES = 3
    RESTING_READ_BACK_POLL_S = 0.3
    # The stop of a bot cancels its live resting bids; a cancel the exchange does not confirm is sent again.
    STOP_CANCEL_TRIES = 3
    STOP_CANCEL_RETRY_S = 0.5
    # At shutdown, the live sends and the background checks get this long to end.
    SHUTDOWN_DRAIN_S = 10.0
    # The startup reconcile looks for the order hash of a row with no CLOB id in this many days of the order log.
    RECONCILE_LOG_DAYS = 2
    # The startup reconcile reads this many rows again at one time (each read polls the exchange on live-io).
    RECONCILE_CONCURRENCY = 2
    # One live order uses 2 of these threads at one time (its claim, and its sign that waits for the claim),
    # and its post then holds one thread for the exchange hold (up to 3.5 s). With 4 threads, 4 posts in their
    # hold made the claim of the next order wait about 470 ms. The threads wait on I/O, so more cost nothing.
    LIVE_EXECUTOR_THREADS = 16
    LIVE_IO_THREADS = 4
    RESTING_POST_THREADS = 4
    # Live cancels (single and batch) on threads of their own: on live-io a cancel queued behind the order reads, fill
    # reads and keep-warm pings of all live makers. A cancel is short (93 ms p50 to CANCELLATION, Nov 16 probe).
    CANCEL_THREADS = 4
    # After a confirmed cancel, wait at most this long for the user WebSocket to report the order off the book with
    # its final matched size (fill_latency_stream.resting_final). Without it the REST read and LIVE_VERIFY_S apply.
    WS_CANCEL_CONFIRM_S = 0.25
    # The in-memory risk gate of the fast makers (place_resting_order fast_gate=True; signalbid since the speed fixes,
    # research/signal-maker section 9): the bot's mode row (live_trading, is_active) and its stop-loss view are read
    # in the background every GATE_REFRESH_S, and a post checks the copy in memory. A copy older than GATE_MAX_AGE_S,
    # a missing copy, or any check that would refuse (pause, inactive, stop, stake) takes the normal path with its DB
    # reads, which logs and acts on the refusal. So a pause stops new fast posts within GATE_MAX_AGE_S.
    GATE_REFRESH_S = 0.25
    GATE_MAX_AGE_S = 1.0
    PAPER_EXECUTOR_THREADS = 8
    # Paper FAK orders read the book after the live order path's delay (fill_model.fak_ms). Tests set it off.
    PAPER_FAK_DELAY = True
    TRIGGER_PRICE_REDUCTION_FACTOR = DEFAULT_TRIGGER_PRICE_REDUCTION_FACTOR
    ORDER_SIZE_USDC_INCREASE_FACTOR = DEFAULT_ORDER_SIZE_USDC_INCREASE_FACTOR
    
    def __init__(self):
        """Initialize the order execution service."""
        self.future_orders_service = future_orders_service
        self.polymarket_api = container.polymarket_api
        self._strategy_manager: Optional["OrderControllerType"] = None
        self._latency_tracking_enabled = False
        # Simple in-memory caches for token-scoped metadata.
        self._tick_size_cache: Dict[str, float] = {}
        # Paper fees: (rate, exponent) per token, read once per market off the fill path.
        self._fee_info_cache: Dict[str, Tuple[float, float]] = {}
        self._last_fee_info: Optional[Tuple[float, float]] = None
        self._fee_info_loading: set = set()
        self._fee_loaded_conditions: set = set()
        self._public_clob: Optional[PublicClob] = None
        # Concurrency limiter for bulk execution
        self._execution_semaphore = asyncio.Semaphore(10)
        # Resting limit orders placed by paper bots, filled from the market stream.
        self._paper_resting = PaperRestingOrders(on_event=self._log_paper_resting_event,
                                                 ahead_fraction=self.PAPER_AHEAD_FRACTION)
        self._resting_first_fill_at: Dict[str, datetime.datetime] = {}
        self._live_matched: Dict[str, float] = {}
        self._live_read_ok: Dict[str, bool] = {}          # key -> the last fill read of that order succeeded
        self._live_cancel_status: Dict[str, Optional[str]] = {}   # live resting key -> status of its last cancel
        # Live resting key -> the status of its last order record read (LIVE, MATCHED, CANCELED, ...).
        self._live_order_status: Dict[str, str] = {}
        # Row id -> why its last resting post was refused before the exchange ("stake": the stake-in-flight check).
        self._resting_refusals: Dict[str, str] = {}
        self._live_send_seq = 0             # numbers the live taker sends in the order event log
        self._markout_tasks: set = set()
        self._paper_resting_seq = 0
        # Market-stream books, for walking paper taker fills through depth.
        self._order_books = None
        # Displayed depth already taken by paper fills, per token, until the book changes.
        self._paper_depth_consumed: Dict[str, Tuple[Any, Dict[float, float]]] = {}
        # Live order path warm-up: (condition, user) pairs done, and when a live order was last seen.
        self._live_warmed: set = set()
        self._live_seen_at: Optional[float] = None
        # Settlement-hash lookups that run after a live fill is saved.
        self._background_tasks: set = set()
        # Live taker stake per (bot, UTC day): sent and filled USDC, plus the stake of orders in flight.
        self._live_stake: Dict[Tuple[str, str], float] = {}
        self._live_stake_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        # One lock per live bot, held across its stop check and its stake reservation; and the BUY stake of
        # its orders in flight (claimed and not resolved), counted against its stop headroom.
        self._bot_locks: Dict[str, asyncio.Lock] = {}
        self._live_inflight: Dict[str, Dict[str, float]] = {}
        # The (condition id, user id) pairs of the live rows the monitor holds now (set by the worker).
        self._live_pairs_source: Optional[Callable[[], Any]] = None
        self._signer_warmed: "weakref.WeakSet" = weakref.WeakSet()
        # A post whose answer is lost is read back by its order hash, until an answer shows another id.
        self._order_hash_trusted = True
        # The tasks of the live executions now running (awaited at shutdown), and True once the shutdown began:
        # then no new live order or resting bid goes out.
        self._live_executions: set = set()
        self._draining = False
        # One future per live resting post in flight (awaited at shutdown, as the live executions), and True once the
        # shutdown cancel sweep took its list of bids: a bid that lands later is cancelled by its own post.
        self._resting_posts: set = set()
        self._resting_swept = False
        # Live resting bids not known to be off the book, per bot: {strat_id: {key: (order, expiration epoch s)}},
        # so the stop of a bot can cancel them.
        self._live_resting: Dict[str, Dict[str, Tuple[Dict[str, Any], float]]] = {}
        # Resting bids placed with stake_in_flight (goldmk, live and its paper twin) that are not booked yet, per
        # bot: {strat_id: {key: entry}}. The stop check counts their worst loss before a new bid (_stake_in_flight).
        self._resting_stake: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # Token prices of settled markets that Gamma showed before the settle job booked them ({token: 0.0 or 1.0}),
        # from note_settlement: the stop check marks a position of an ended market at it, not at 0.
        self._settled_tokens: Dict[str, float] = {}
        # The live send's own threads (claim, sign and post: one post holds a thread for the exchange hold). On the
        # shared pool it queued behind the paper bots' claims of the same price move: 20 to 100 ms on the 2-CPU
        # box for a 1 ms query.
        self._live_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.LIVE_EXECUTOR_THREADS, thread_name_prefix="live-order")
        # Every live call after the send (order and trade reads, fill writes, release, resting orders, keep-warm),
        # off the shared default pool (redemption, settlement, paper writes).
        self._live_io_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.LIVE_IO_THREADS, thread_name_prefix="live-io")
        # The live resting posts (sign + POST of a post-only bid) on their own threads: on the live-io pool a post
        # queued behind the order reads, cancels and keep-warm pings of all live makers after a Binance move
        # (BTC move maker, 2026-11-15: post_ms p50 482 ms, p90 1,582 ms against 78 ms p50 on Oct 28).
        self._resting_post_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.RESTING_POST_THREADS, thread_name_prefix="resting-post")
        # Live cancels: never queued behind reads or keep-warm pings (CANCEL_THREADS).
        self._cancel_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.CANCEL_THREADS, thread_name_prefix="live-cancel")
        # Live resting bids whose last cancel the user WebSocket confirmed with the final matched size (no REST read).
        self._ws_final: Dict[str, bool] = {}
        # Bots whose pause the risk gate saw: their live bids are cancelled once per pause.
        self._paused_swept: Set[str] = set()
        # Paper claims too: on the shared pool a paper fill read its book about 76 ms after its planned time
        # (162 ms after the decision), so the paper model ran at about 240 ms.
        self._paper_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.PAPER_EXECUTOR_THREADS, thread_name_prefix="paper-order")
        # The fast risk gate: {strat_id: {"at": monotonic s, "mode": row, "view": stop-loss view, "busy": bool}},
        # refreshed on its own thread (warm_gate), never on the order path.
        self._gate: Dict[str, Dict[str, Any]] = {}
        self._gate_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="risk-gate")

    def set_strategy_manager(self, strategy_manager: Optional["OrderControllerType"]) -> None:
        """Attach the worker-owned strategy manager so execution can reuse cached strategies."""
        self._strategy_manager = strategy_manager

    def start_latency_tracking(self) -> None:
        """Enable passive user-stream timing for this worker's live accounts."""
        self._latency_tracking_enabled = True

    async def stop_latency_tracking(self) -> None:
        self._latency_tracking_enabled = False
        await fill_latency_stream.stop()

    def _observe_live_account(self, user_id: Any, client: TradingClient) -> None:
        if getattr(self, "_latency_tracking_enabled", False) and user_id is not None and isinstance(client, TradingClient):
            try:
                fill_latency_stream.ensure_started(user_id, client)
            except Exception:
                logger.debug("Could not start passive fill timing", exc_info=True)

    def _resolve_strategy_for_order(self, order: Dict[str, Any]):
        """Resolve strategy using the shared controller when available."""
        if self._strategy_manager is not None:
            return self._strategy_manager.get_strategy_instance_for_order(order)
        return OrderController.strategy_for_order(order)
    
    def _check_user_balance(self, client: TradingClient, order_size_usdc: float) -> bool:
        """Check if user has sufficient balance for the order.
        
        Args:
            client: Authenticated CLOB client
            order_size_usdc: Required order size in USDC
            
        Returns:
            True if balance is sufficient, False otherwise
        """
        try:
            # Get balance for collateral (USDC)
            # Collateral is pUSD.
            balance = client.collateral_balance()
            
            if balance < order_size_usdc:
                logger.warning(f"Insufficient balance: {balance} < {order_size_usdc}")
                return False
            
            return True
        except Exception as e:
            logger.error(f"Error checking balance: {e}")
            return False

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        """Convert value to float safely."""
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _extract_top_of_book(order_book: Dict[str, Any]) -> Tuple[Optional[float], Optional[float], int, int]:
        """Extract best bid, best ask and depth counts from an orderbook payload."""
        bids = order_book.get("bids") or []
        asks = order_book.get("asks") or []

        bid_prices = [float(level.get("price")) for level in bids if level.get("price") is not None]
        ask_prices = [float(level.get("price")) for level in asks if level.get("price") is not None]

        best_bid = max(bid_prices) if bid_prices else None
        best_ask = min(ask_prices) if ask_prices else None
        return best_bid, best_ask, len(bids), len(asks)

    @staticmethod
    def _is_fak_no_match_error(error: Exception) -> bool:
        """Return True when the exchange rejected FAK due to missing immediate match."""
        error_text = str(error).lower()
        return "no orders found to match with fak order" in error_text

    @staticmethod
    def _is_tick_size_error(error: Exception) -> bool:
        """Return True when the exchange rejected the order due to a stale tick size."""
        error_text = str(error).lower()
        # Older CLOB text: "... tick size ... minimum for the market"; current: "breaks minimum tick size rule";
        # the SDK's own check before signing: "... must be a multiple of tick size ..." and similar.
        return "tick size" in error_text and any(
            marker in error_text
            for marker in ("minimum for the market", "breaks minimum tick size rule", "conform to tick size",
                           "multiple of tick size", "for tick size")
        )

    @staticmethod
    def _venue_pause(error: Exception) -> Optional[Tuple[str, float]]:
        """(reason, retry-after seconds) when the CLOB refuses orders for a venue pause, else None.

        425 Too Early: the matching engine restarts; every order endpoint refuses until it is back.
        503 post_only_mode: for two minutes after a restart only post-only orders and cancels are accepted.
        503 cancel-only: trading accepts cancels only.
        503 trading disabled: a trading halt (seen 2026-10-29 18:05 to 18:13 UTC, answered in about 45 ms). The
        SDK does not name this restriction, so the order took the "may have landed" path and stayed unresolved.
        """
        if not isinstance(error, RequestRejectedError):
            return None
        retry_after = float(error.retry_after) if error.retry_after is not None else 1.0
        # The SDK reads the restriction from the status, the `code` and the message.
        reason = {"restarting": "engine_restart", "post_only": "post_only_mode", "cancel_only": "cancel_only"}.get(
            error.restriction or ""
        )
        if reason is None and error.code == "post_only_mode":
            reason = "post_only_mode"
        if reason is None and getattr(error, "status", None) == 503 and "trading is disabled" in str(error).lower():
            reason = "trading_disabled"
        return (reason, retry_after) if reason else None

    @staticmethod
    def _as_utc(dt: datetime.datetime) -> datetime.datetime:
        """Normalize datetimes to timezone-aware UTC for safe comparisons."""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)

    @staticmethod
    def _mark_timing(price_data: Optional[Dict[str, Any]], key: str) -> None:
        """Attach a monotonic timestamp to price_data for latency analysis."""
        if price_data is None:
            return
        timing = price_data.setdefault("_timing", {})
        timing[key] = time.perf_counter()

    @staticmethod
    def _set_timing(price_data: Optional[Dict[str, Any]], key: str, value: float) -> None:
        """Set an explicit monotonic timestamp on price_data for latency analysis."""
        if price_data is None:
            return
        timing = price_data.setdefault("_timing", {})
        timing[key] = value

    def _timed_claim(self, price_data: Optional[Dict[str, Any]], claim: Callable[..., Any], *args: Any) -> Callable[[], Any]:
        """The claim as an executor job that marks when its thread starts and ends, so a slow claim shows where it
        waits: before the thread runs (claim_thread_started_at), in the database (claim_db_done_at), or for the
        event loop to resume (execution_claimed_at)."""
        def run() -> Any:
            self._set_timing(price_data, "claim_thread_started_at", time.perf_counter())
            try:
                return claim(*args)
            finally:
                self._set_timing(price_data, "claim_db_done_at", time.perf_counter())
        return run

    async def _live_write(self, write: Callable[[], Any], what: str) -> Any:
        """A live DB write on the live-io threads, tried LIVE_WRITE_TRIES times when it raises (a connection
        blip), with the LIVE_WRITE_BACKOFF_S waits between. Raises the last error."""
        loop = asyncio.get_running_loop()
        for attempt in range(self.LIVE_WRITE_TRIES):
            try:
                return await loop.run_in_executor(self._live_io_executor, write)
            except Exception as exc:
                if attempt + 1 >= self.LIVE_WRITE_TRIES:
                    raise
                wait = self.LIVE_WRITE_BACKOFF_S[min(attempt, len(self.LIVE_WRITE_BACKOFF_S) - 1)]
                logger.warning("%s failed (try %d of %d), tried again in %.1fs: %s",
                               what, attempt + 1, self.LIVE_WRITE_TRIES, wait, exc)
                await asyncio.sleep(wait)

    async def _finalize_filled_order(
        self,
        order_id: str,
        order: Dict[str, Any],
        response: Dict[str, Any],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
        from_failed: bool = False,
    ) -> bool:
        """Update DB and optional active_orders after a fill; False when the fill was not saved. A live fill
        write that raises is tried again (_live_write); the last error goes to the caller."""
        loop = asyncio.get_event_loop()
        order_id_clob = response.get("orderID") or response.get("order_id")
        trade_hash = (
            response.get("transactionsHashes")
            or response.get("transaction_hashes")
            or [None]
        )[0]

        taking_amount = response.get("takingAmount") or response.get("taking_amount")
        making_amount = response.get("makingAmount") or response.get("making_amount")
        # A live fill writes on the live threads; paper fills (key 'paper-...') keep the shared pool.
        pool = None if str(order_id_clob or "").startswith("paper-") else self._live_io_executor
        triggered_at = response.get("fillObservedAt") or datetime.datetime.now(datetime.timezone.utc)
        extra = {"from_failed": True} if from_failed else {}

        def write() -> bool:
            return self.future_orders_service.update_future_order_status(
                order_id,
                "filled",
                triggered_at=triggered_at,
                fill_time_source=response.get("fillTimeSource"),
                triggered_price=self._fill_price(response, making_amount, taking_amount),
                order_id_clob=order_id_clob,
                trade_hash=trade_hash,
                taking_amount=taking_amount,
                making_amount=making_amount,
                fee_usdc=response.get("feeUsdc"),
                rebate_usdc=response.get("rebateUsdc"),
                liquidity=response.get("liquidity"),
                **extra,
            )

        if pool is None:
            updated = await loop.run_in_executor(None, write)
        else:
            updated = await self._live_write(write, f"Fill write of order {order_id}")
        if not updated:
            logger.warning("Fill for order %s could not be persisted", order_id)
            return False

        condition_id = order.get("condition_id")
        filled_token_id = order.get("token_id")
        if not condition_id or not filled_token_id:
            return True

        try:
            await loop.run_in_executor(
                pool,
                lambda: self._resolve_strategy_for_order(order).post_order_execution_strategy_specifics(
                    order_id=order_id,
                    order=order,
                    active_orders=active_orders,
                ),
            )
        except Exception as e:
            logger.error(
                f"Error running post-order execution strategy specifics for order {order_id}: {e}",
                exc_info=True,
            )
            return True

        if active_orders is None:
            return True
        by_token = active_orders.get(condition_id)
        if not by_token:
            return True
        orders = by_token.get(filled_token_id)
        if orders is not None:
            new_list = [item for item in orders if item.get("id") != order_id]
            if new_list:
                by_token[filled_token_id] = new_list
            else:
                del by_token[filled_token_id]
        if not by_token:
            del active_orders[condition_id]
        return True

    def _compute_market_price_cap(
        self,
        side: str,
        best_bid: Optional[float],
        best_ask: Optional[float],
        tick_size: float,
        spread: Optional[float],
        time_remaining: Optional[datetime.timedelta],
        lag: Optional[datetime.timedelta],
        trigger_price: Optional[float],
        slippage_cents: Optional[float] = None,
    ) -> Optional[float]:
        """Build a moderate dynamic cap around top-of-book using tick-size-aware slippage."""
        if tick_size <= 0:
            tick_size = 0.01
        reference_price = best_ask if side == "BUY" else best_bid

        if slippage_cents is not None:
            anchor_price = trigger_price if trigger_price and trigger_price > 0 else reference_price
            if anchor_price is None:
                return None
            tick = Decimal(str(tick_size))
            reference = Decimal(str(anchor_price)).quantize(Decimal("0.000001"))
            raw = reference + (
                Decimal(str(slippage_cents)) / Decimal("100")
                if side == "BUY"
                else -(Decimal(str(slippage_cents)) / Decimal("100"))
            )
            rounding = ROUND_DOWN if side == "BUY" else ROUND_UP
            rounded = (raw / tick).to_integral_value(rounding=rounding) * tick
            if side == "BUY":
                return float(min(Decimal("1") - tick, rounded))
            if side == "SELL":
                return float(max(tick, rounded))
            return None

        if spread is not None and spread > 0.2:
            return None

        if time_remaining is not None and time_remaining < datetime.timedelta(seconds=1):
            return 1 - tick_size

        slippage = max(self.DEFAULT_MARKET_SLIPPAGE, 2 * tick_size)

        if spread is not None and spread > 0.1 and best_ask is not None and best_bid is not None:
            reference_price = (best_ask + best_bid) / 2

        if lag is not None and lag > datetime.timedelta(seconds=2):
            slippage += 0.02
        
        if time_remaining is not None and time_remaining < datetime.timedelta(seconds=5):
            slippage += 0.1

        if side == "BUY":
            if best_ask is None:
                return None
            return min(1 - tick_size, reference_price + slippage)

        if side == "SELL":
            if best_bid is None:
                return None
            return max(tick_size, reference_price - slippage)

        return None
    
    @staticmethod
    def _fill_price(response: Dict[str, Any], making_amount: Any, taking_amount: Any) -> Optional[float]:
        """Price paid on this fill, from the paper touch or the reported amounts."""
        raw = response.get("fillPrice")
        if raw is not None:
            try:
                price = float(raw)
            except (TypeError, ValueError):
                price = 0.0
            if price > 0:
                return price
        try:
            making = float(making_amount)
            taking = float(taking_amount)
        except (TypeError, ValueError):
            return None
        if making <= 0 or taking <= 0:
            return None
        return making / taking

    async def _order_is_paper(self, order: Dict[str, Any]) -> bool:
        """Paper bots record a fill and skip the exchange.

        A cached monitor row may predate a switch to paper, so anything not already
        marked paper reads the current strategy mode before it can reach the exchange.
        The same read stops a live order of a deactivated bot: rows already loaded keep
        their windows, so Deactivate must take effect here, before the post.
        """
        if order.get("live_trading") is False:
            return True
        strat_id = order.get("strat_id")
        if not strat_id:
            return False

        loop = asyncio.get_event_loop()
        row = await loop.run_in_executor(
            self._live_executor,            # a row not marked paper may be live: its send must not queue
            lambda: database_service.execute_query(
                """
                SELECT live_trading, is_active
                FROM strategy_instance
                WHERE strat_instance_id = %s
                """,
                (strat_id,),
                fetch_one=True,
            ),
        )
        if not row or row.get("live_trading") is None:
            raise ValueError(f"Trading mode unavailable for strategy {strat_id}")
        if row.get("live_trading") is False:
            return True
        if not row.get("is_active"):
            raise ValueError(f"Strategy {strat_id} is deactivated: live order not sent")
        return False

    async def _execute_paper_order(
        self,
        order_id: str,
        order: Dict[str, Any],
        price_data: Optional[Dict[str, Any]],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]],
    ) -> Dict[str, Any]:
        """Claim the order once, then walk book depth up to the live cap like a FAK, without posting.

        The book is read when a live FAK of the same rule would meet it: decision + a draw of the rule's live
        send-to-ack time (fill_model.fak_ms; staleask p50 902 ms, with the exchange hold). Before 2026-11-15 the
        paper read came about 240 ms after the decision, and the stale-ask twin filled 97% of its orders against
        66% live (research/fill-calibration)."""
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        claimed = await loop.run_in_executor(
            self._paper_executor, self._timed_claim(price_data, self.future_orders_service.claim_paper_order, order_id)
        )
        self._mark_timing(price_data, "execution_claimed_at")
        if not claimed:
            return {"success": False, "error": "Paper order is no longer eligible for execution"}
        trigger_snapshot = order.get("current_price_snapshot")
        # The strategy may set per-order parameters in memory (the stale-ask limit: slippage_cents 0);
        # the claimed DB row must not replace them, or the paper cap falls back to the generic one.
        order_parameters = order.get("updown_parameters")
        order = {**order, **claimed}
        if trigger_snapshot is not None:
            order["current_price_snapshot"] = trigger_snapshot
        if order_parameters is not None:
            order["updown_parameters"] = order_parameters
            # A stake the strategy sized for this buy (stale-ask Kelly or shares), not the row's budget.
            stake = (parse_snapshot(order_parameters) or {}).get("stake_usdc")
            if isinstance(stake, (int, float)) and not isinstance(stake, bool) and stake > 0:
                order["order_size_usdc"] = float(stake)
        if self.PAPER_FAK_DELAY:
            wait_s = fill_model.fak_ms(self._paper_rule(order)) / 1000.0 - (time.monotonic() - started)
            if wait_s > 0:
                await asyncio.sleep(wait_s)
        try:
            result = await self._fill_claimed_paper_order(order_id, order, price_data, active_orders)
            if not result.get("success"):
                self._log_order_event("no_fill", {**order, "id": order_id}, "paper", reason=result.get("error"))
            return result
        except Exception as exc:
            logger.error("Paper order %s failed: %s", order_id, exc, exc_info=True)
            return await self._handle_failed_execution(order_id, {"errorMsg": str(exc)})

    @staticmethod
    def _paper_rule(order: Dict[str, Any]) -> Optional[str]:
        """The lab rule of an order from its strategy name ('btc_lab_staleask_5m' -> 'staleask'); None if none."""
        name = str(order.get("strat_name") or "")
        if "_lab_" not in name:
            return None
        return name.split("_lab_", 1)[1].rsplit("_", 1)[0] or None

    async def _release_paper_order(self, order_id: str, error: str) -> Dict[str, Any]:
        """No match: put the order back to 'started', as a live FAK no-match does."""
        await self._release_claimed_order(order_id)
        return {"success": False, "error": error, "no_match": True}

    async def _release_claimed_order(self, order_id: str, live: bool = False) -> None:
        """Put a claimed row back to 'started'. A failed write leaves it 'executing' (never sent again; paper rows
        are re-armed by the monitor), and the no-match result still stands."""
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._live_io_executor if live else None,
                                       self.future_orders_service.release_claimed_order, order_id)
        except Exception as exc:
            logger.error("Order %s matched nothing but could not be put back to 'started': %s", order_id, exc)

    async def _fill_claimed_paper_order(
        self,
        order_id: str,
        order: Dict[str, Any],
        price_data: Optional[Dict[str, Any]],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]],
    ) -> Dict[str, Any]:
        side = str(order.get("side", "BUY")).upper()
        token_id = order.get("token_id")
        order_size_usdc = self._safe_float(order.get("order_size_usdc"), 0.0)
        self._mark_timing(price_data, "execution_paper_book_started_at")
        best_bid, best_ask, book_timestamp = await self._paper_top_of_book(
            token_id,
            side,
            price_data,
        )
        touch = best_ask if side == "BUY" else best_bid
        spread = None
        if best_ask is not None and best_bid is not None:
            spread = abs(best_ask - best_bid)

        lag = None
        if book_timestamp is not None:
            try:
                lag = datetime.timedelta(milliseconds=(time.time() * 1000) - float(book_timestamp))
            except (TypeError, ValueError):
                lag = None

        expiration_time = order.get("expires_at")
        expiration_time_utc = self._as_utc(expiration_time) if expiration_time else None
        now = datetime.datetime.now(datetime.timezone.utc)
        # The exchange rejects orders once the window closes, when the outcome
        # is already known; a paper fill there would be look-ahead.
        if expiration_time_utc is not None and now >= expiration_time_utc:
            logger.info(
                "Paper order %s arrived after its window closed at %s; no match",
                order_id,
                expiration_time_utc.isoformat(),
            )
            return await self._release_paper_order(
                order_id, f"Market window closed. Market slug: {order.get('market_slug')}"
            )
        cap_price = self._compute_market_price_cap(
            side=side,
            best_bid=best_bid,
            best_ask=best_ask,
            tick_size=0.01,
            spread=spread,
            time_remaining=(expiration_time_utc - now) if expiration_time_utc else None,
            lag=lag,
            trigger_price=self._safe_float(order.get("current_price_snapshot"), 0.0),
            slippage_cents=(
                parse_snapshot(order.get("updown_parameters")) or {}
            ).get("slippage_cents"),
        )
        if cap_price is None or touch is None or touch <= 0 or order_size_usdc <= 0:
            logger.info(
                "Paper order %s found no fill at the touch (side=%s bid=%s ask=%s)",
                order_id,
                side,
                best_bid,
                best_ask,
            )
            return await self._handle_failed_execution(
                order_id,
                {"errorMsg": "No immediate opposing liquidity in order book at execution time"},
            )

        no_match = (
            "FAK market order found no immediate matching liquidity at submission time "
            "(book moved between trigger and post)."
            f"Market slug: {order.get('market_slug')}"
        )

        def past_cap(price: float) -> bool:
            return price > cap_price + 1e-9 if side == "BUY" else price < cap_price - 1e-9

        # A live FAK capped at cap_price matches nothing past it, and the
        # exchange's no-match rejection leaves the order's status untouched.
        if past_cap(touch):
            logger.info(
                "Paper order %s touch %.4f is past cap %.4f (side=%s); no match",
                order_id,
                touch,
                cap_price,
                side,
            )
            return await self._release_paper_order(order_id, no_match)

        levels = await self._paper_depth_levels(token_id, side)
        self._mark_timing(price_data, "execution_paper_depth_ready_at")
        if not levels:
            logger.info("Paper order %s has no book depth for token %s; no match", order_id, token_id)
            return await self._release_paper_order(order_id, no_match)

        # Several paper orders on one token share the displayed depth until the book changes. A strategy that
        # compares twins on the same events (own_depth) gives each bot a depth of its own.
        signature = (side, tuple(levels))
        depth_key = str(token_id)
        if (parse_snapshot(order.get("updown_parameters")) or {}).get("own_depth"):
            depth_key = f"{token_id}:{order.get('strat_id')}"
        prior = self._paper_depth_consumed.get(depth_key)
        consumed = dict(prior[1]) if prior and prior[0] == signature else {}
        # Every taker fill pays the fee, a sell as well as a buy.
        rate, exponent = self._paper_fee_info(token_id, order.get("condition_id"))
        remaining = order_size_usdc
        shares = 0.0
        spent = 0.0
        legs: List[Tuple[float, float]] = []
        for price, available in levels:
            if past_cap(price) or remaining <= 1e-9:
                break
            quantity = min(max(0.0, available - consumed.get(price, 0.0)), remaining / price)
            if quantity <= 0:
                continue
            shares += quantity
            spent += quantity * price
            remaining -= quantity * price
            consumed[price] = consumed.get(price, 0.0) + quantity
            legs.append((quantity, price))
        if shares <= 0:
            logger.info("Paper order %s found no unconsumed depth within cap %.4f", order_id, cap_price)
            return await self._release_paper_order(order_id, no_match)
        self._paper_depth_consumed.pop(depth_key, None)          # newest last; the oldest go first
        self._paper_depth_consumed[depth_key] = (signature, consumed)
        while len(self._paper_depth_consumed) > self.PAPER_DEPTH_KEYS_KEPT:
            self._paper_depth_consumed.pop(next(iter(self._paper_depth_consumed)))

        fill_price = spent / shares
        fee = self._taker_fee(legs, rate, exponent)
        if price_data is not None:
            top = self._book_top(token_id)
            bid, ask = top.get("book_bid"), top.get("book_ask")
            valid = (bid is not None and ask is not None and math.isfinite(bid) and math.isfinite(ask)
                     and 0 < bid <= ask < 1)
            age = getattr(self._order_books, "quote_age_s", lambda _: None)(str(token_id))
            valid = valid and age is not None and age <= 1
            price_data["_execution_quote"] = {
                "at": time.time(), "mid": (bid + ask) / 2 if valid else None, "price": fill_price,
            }
        self._log_order_event(
            "fill",
            {**order, "id": order_id},
            "paper",
            liquidity="taker",
            price=fill_price,
            shares=shares,
            fee=fee,
            cap_price=cap_price,
            touch=touch,
            levels_walked=sum(1 for p, _ in levels if not past_cap(p) and consumed.get(p)),
            book_lag_ms=None if lag is None else round(lag.total_seconds() * 1000, 1),
            ages_ms=timing_ages_ms(price_data),
        )
        logger.info(
            "Paper fill order %s side=%s price=%.4f shares=%.4f usdc=%.2f of %.2f fee=%.4f",
            order_id,
            side,
            fill_price,
            shares,
            spent,
            order_size_usdc,
            fee,
        )
        return await self._handle_successful_execution(
            order_id,
            order,
            {
                "success": True,
                "orderID": f"paper-{order_id}",
                "takingAmount": f"{shares:.6f}",
                # A buy pays the fee on top of the notional; a sell receives the notional less the fee.
                "makingAmount": f"{spent + fee if side == 'BUY' else spent - fee:.6f}",
                "fillPrice": fill_price,
                "feeUsdc": fee,
                "rebateUsdc": 0.0,
                "liquidity": "taker",
            },
            active_orders=active_orders,
        )

    async def _paper_top_of_book(
        self,
        token_id: Optional[str],
        side: str,
        price_data: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[float], Optional[float], Any]:
        """Use the triggering quote, then the public book if that quote lacks the side we take."""
        if price_data is not None:
            best_bid = price_data.get("best_bid")
            best_ask = price_data.get("best_ask")
            if (best_ask if side == "BUY" else best_bid) is not None:
                return (
                    self._safe_float(best_bid, None) if best_bid is not None else None,
                    self._safe_float(best_ask, None) if best_ask is not None else None,
                    price_data.get("timestamp"),
                )

        if not token_id:
            return None, None, None

        loop = asyncio.get_event_loop()
        order_book = await loop.run_in_executor(
            None,
            lambda: self.polymarket_api.get_order_book(token_id),
        )
        best_bid, best_ask, _bid_levels, _ask_levels = self._extract_top_of_book(order_book or {})
        return best_bid, best_ask, (order_book or {}).get("timestamp")

    async def _paper_depth_levels(self, token_id: Optional[str], side: str) -> List[Tuple[float, float]]:
        """(price, size) levels a taker walks, best first: the stream's book, else the public book."""
        if not token_id:
            return []
        if self._order_books is not None:
            levels = self._order_books.levels(str(token_id), side)
            if levels:
                return levels
        loop = asyncio.get_event_loop()
        book = await loop.run_in_executor(None, lambda: self.polymarket_api.get_order_book(token_id))
        by_price: Dict[float, float] = {}
        for level in (book or {}).get("asks" if side == "BUY" else "bids") or []:
            try:
                price, size = round(float(level["price"]), 4), float(level["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 < price < 1 and size > 0:
                by_price[price] = by_price.get(price, 0.0) + size
        return sorted(by_price.items(), reverse=side != "BUY")

    async def _load_order(self, order_id: str, order_data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Load order either from provided data or from the database."""
        if order_data:
            return order_data

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            self.future_orders_service.get_future_order,
            order_id,
        )

    async def _get_authenticated_client(self, user_id: Any) -> Optional[TradingClient]:
        """Return an authenticated CLOB client for the given user_id."""
        start_time = time.perf_counter()
        cached_client = self.polymarket_api.get_cached_authenticated_clob_client(user_id)
        if cached_client is not None:
            self._observe_live_account(user_id, cached_client)
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.debug(
                "Authenticated CLOB client cache hit for user %s in %.2fms",
                user_id,
                elapsed_ms,
            )
            return cached_client

        loop = asyncio.get_event_loop()
        client = await loop.run_in_executor(
            self._live_io_executor,
            self.polymarket_api.get_authenticated_clob_client,
            user_id,
        )
        if client is not None:
            self._observe_live_account(user_id, client)
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        logger.debug(
            "Authenticated CLOB client cache miss for user %s in %.2fms",
            user_id,
            elapsed_ms,
        )
        return client

    async def _get_tick_size(
        self,
        token_id: str,
        client: TradingClient,
        force_refresh: bool = False,
    ) -> float:
        """Get and cache tick size per token."""
        if not force_refresh and token_id in self._tick_size_cache:
            return self._tick_size_cache[token_id]

        loop = asyncio.get_event_loop()
        tick_size_raw = await loop.run_in_executor(
            self._live_io_executor,
            lambda: client.tick_size(token_id),
        )
        tick_size = self._safe_float(tick_size_raw, 0.01)
        self._tick_size_cache[token_id] = tick_size
        return tick_size

    async def _refresh_tick_quietly(self, token_id: str, client: TradingClient) -> None:
        try:
            await self._get_tick_size(token_id, client, force_refresh=True)
        except Exception as exc:
            logger.warning("Tick size of token %s could not be read again: %s", token_id, exc)

    @staticmethod
    def _taker_fee(legs: List[Tuple[float, float]], rate: float, exponent: float) -> float:
        """Taker fee of one fill, paper or live: shares x rate x (p x (1 - p)) ** exponent per (shares, price) level."""
        return sum(quantity * rate * (price * (1 - price)) ** exponent for quantity, price in legs)

    async def _live_fee_terms(self, client: TradingClient, token_id: str,
                              condition_id: Optional[str]) -> Tuple[float, float]:
        """Fee terms of a live fill, read as its paper twin reads them: the cached /clob-markets terms, loaded
        now when missing. A market whose record has no fee (the paper loader ignores it) is read from the SDK's
        record: rate 0 is no fee. Else the paper fallback."""
        if str(token_id) not in self._fee_info_cache and condition_id:
            await self._load_fee_info(str(condition_id))
        cached = self._fee_info_cache.get(str(token_id))
        if cached is not None:
            return cached
        try:
            rate, exponent = await asyncio.get_running_loop().run_in_executor(
                self._live_io_executor, client.fee_terms, str(token_id))
            rate, exponent = float(rate), float(exponent)
            if rate > 0:
                # The SDK reads a missing exponent as 0; the paper loader as 1.
                return rate, exponent if exponent > 0 else 1.0
            if rate == 0:
                return 0.0, 1.0
            raise ValueError(f"rate {rate}")
        except Exception as exc:
            logger.warning("Fee terms of token %s not read (%s); using the paper terms", token_id, exc)
            return self._paper_fee_info(token_id, condition_id)

    def _booked_taker_fill(self, response: Dict[str, Any], side: str, legs: List[Tuple[float, float]],
                           fee_terms: Tuple[float, float], estimated: bool) -> Dict[str, Any]:
        """A live taker fill booked as paper books it: the fee from the same formula on the fill's (shares, price)
        legs, a BUY pays it on top of the notional, a SELL gets the notional less the fee. The amounts follow the
        CLOB: a BUY makes USDC and takes shares, a SELL makes shares and takes USDC."""
        shares = sum(quantity for quantity, _ in legs)
        notional = sum(quantity * price for quantity, price in legs)
        fee = self._taker_fee(legs, *fee_terms)
        sell = str(side or "BUY").upper() == "SELL"
        usdc = notional - fee if sell else notional + fee
        making, taking = (shares, usdc) if sell else (usdc, shares)
        return {**response, "status": "matched", "makingAmount": f"{making:.6f}", "takingAmount": f"{taking:.6f}",
                "fillPrice": notional / shares, "feeUsdc": fee, "rebateUsdc": 0.0, "cost_estimated": estimated}

    def _paper_fee_info(self, token_id: Optional[str], condition_id: Optional[str]) -> Tuple[float, float]:
        """Cached fee terms for a token; never waits on the network."""
        cached = self._fee_info_cache.get(str(token_id)) if token_id else None
        if cached is not None:
            return cached
        fallback = self._last_fee_info or self.PAPER_FEE_FALLBACK
        logger.info("No fee info cached for token %s; using %s", token_id, fallback)
        self._schedule_fee_info_load(condition_id)
        return fallback

    def _schedule_fee_info_load(self, condition_id: Optional[str]) -> None:
        if not condition_id or condition_id in self._fee_info_loading:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._fee_info_loading.add(condition_id)
        loop.create_task(self._load_fee_info(condition_id))

    def prefetch_market_fees(self, condition_ids) -> None:
        """Start fee lookups for newly subscribed markets, before their windows open."""
        for condition_id in condition_ids:
            if condition_id not in self._fee_loaded_conditions:
                self._schedule_fee_info_load(condition_id)

    def warm_live_order_path(self, pairs) -> None:
        """Before a live window opens, load each (condition id, user id) pair's market into that user's client.

        `create_market_order` and `create_order` otherwise fetch the market by token and its CLOB info on
        the first order for each token: two extra round trips before the order is even signed.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for condition_id, user_id in pairs:
            if not condition_id or not user_id or (condition_id, user_id) in self._live_warmed:
                continue
            self._live_warmed.add((condition_id, user_id))
            self._live_seen_at = time.monotonic()
            loop.create_task(self._warm_live_market(str(condition_id), user_id))
        if len(self._live_warmed) > 4096:
            self._live_warmed.clear()

    async def _warm_live_market(self, condition_id: str, user_id: Any) -> None:
        try:
            client = await self._get_authenticated_client(user_id)
            if client is None:
                return
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(self._live_io_executor, client.warm_market, condition_id)
            for asset_id in info.asset_ids:
                self._tick_size_cache.setdefault(str(asset_id), float(info.tick_size))
            await self._warm_signer(client, user_id, info.asset_ids)
        except Exception as exc:
            self._live_warmed.discard((condition_id, user_id))
            logger.warning("Could not warm live order path for %s: %s", condition_id, exc)

    async def _warm_signer(self, client: TradingClient, user_id: Any, asset_ids) -> None:
        """Once per live client: sign one order that is never posted, so the first live order runs warm code
        (the first order after a restart took 237 ms to sign). Needs the market record cached (warm_market)."""
        warm = getattr(client, "warm_signer", None)
        if warm is None or not asset_ids:
            return
        try:
            if client in self._signer_warmed:
                return
            self._signer_warmed.add(client)
        except TypeError:                   # a client that cannot be weakly referenced: warm it each time
            pass
        try:
            ms = await asyncio.get_running_loop().run_in_executor(self._live_io_executor, warm, min(str(a) for a in asset_ids))   # asset_ids may be a frozenset
            logger.info("Live order signer of user %s warmed in %.1f ms", user_id, ms)
        except Exception as exc:
            self._signer_warmed.discard(client)
            logger.warning("Could not warm the live order signer of user %s: %s", user_id, exc)

    def set_live_pairs_source(self, source: Optional[Callable[[], Any]]) -> None:
        """A callable that returns the (condition id, user id) pairs of the live rows open now (the worker gives
        the monitor's rows). The keep-warm loop then runs while any live bot has an open row."""
        self._live_pairs_source = source

    def _active_live_pairs(self) -> set:
        if self._live_pairs_source is None:
            return set()
        try:
            return {(str(c), u) for c, u in (self._live_pairs_source() or ()) if c and u}
        except Exception as exc:
            logger.debug("Live rows for the keep-warm not read: %s", exc)
            return set()

    async def keep_clob_connection_warm(self) -> None:
        """Keep the CLOB HTTP connections of the live accounts open (runs for the worker's life).

        Every CLOB_KEEP_WARM_INTERVAL_S, while any live row is open (or, with no source of live rows, for
        CLOB_KEEP_WARM_FOR_S after the last new live market): `GET /time` on the order connection and on the
        SDK's public connection. Every CLOB_MARKET_REFRESH_S the cached market records of the open live rows get
        a fresh TTL (no request), so a sign never reads one again; a record that is not cached is loaded."""
        loop = asyncio.get_running_loop()
        refreshed_at = time.monotonic()
        while True:
            await asyncio.sleep(self.CLOB_KEEP_WARM_INTERVAL_S)
            pairs = self._active_live_pairs()
            if pairs:
                self._live_seen_at = time.monotonic()
                self.warm_live_order_path(pairs)            # a market not warmed yet (no new subscription seen)
            elif self._live_seen_at is None or time.monotonic() - self._live_seen_at > self.CLOB_KEEP_WARM_FOR_S:
                continue
            # Each account's client has its own HTTP connections: keep the ones of the live bots open.
            known = pairs or set(self._live_warmed)
            users = {user_id for _condition_id, user_id in known}
            refresh = time.monotonic() - refreshed_at >= self.CLOB_MARKET_REFRESH_S
            if refresh:
                refreshed_at = time.monotonic()
            for user_id in users:
                client = self.polymarket_api.get_cached_authenticated_clob_client(user_id)
                if client is None:
                    continue
                ping = getattr(client, "ping_all", None) or client.ping
                try:
                    await loop.run_in_executor(self._live_io_executor, ping)
                except Exception as exc:
                    logger.debug("CLOB keep-warm request failed: %s", exc)
                if refresh:
                    await self._refresh_live_markets(client, user_id,
                                                     {c for c, u in known if u == user_id})

    async def _refresh_live_markets(self, client: TradingClient, user_id: Any, condition_ids) -> None:
        """A fresh TTL for the cached market records of these markets, with the tick size read again (one
        `GET /tick-size` per market: the tick changes near 0 and 1, and the record would keep the old one); a
        market not cached is warmed (a read)."""
        refresh = getattr(client, "refresh_market_cache", None)
        if refresh is None or not condition_ids:
            return
        read_tick = getattr(client, "refresh_market_tick", None)
        loop = asyncio.get_running_loop()
        try:
            missing = await loop.run_in_executor(
                self._live_io_executor, lambda: [c for c in condition_ids if not refresh(c)])
        except Exception as exc:
            logger.debug("Market record refresh failed: %s", exc)
            return
        for condition_id in missing:
            await self._warm_live_market(str(condition_id), user_id)
        if read_tick is None:
            return
        for condition_id in condition_ids:
            if condition_id in missing:
                continue
            try:
                ticked = await loop.run_in_executor(self._live_io_executor, read_tick, condition_id)
            except Exception as exc:
                logger.debug("Tick size read of market %s failed: %s", condition_id, exc)
                continue
            if ticked:
                tick, asset_ids = ticked
                for asset_id in asset_ids:
                    self._tick_size_cache[str(asset_id)] = float(tick)

    def clob_server_time(self) -> Any:
        """One light public CLOB request (`GET /time`), for the perf probe's round-trip check."""
        if self._public_clob is None:
            self._public_clob = PublicClob(host=self.CLOB_HOST)
        return self._public_clob.get_server_time()

    async def _load_fee_info(self, condition_id: str) -> None:
        """Read both tokens' fee terms from the CLOB market info (one request per market)."""
        try:
            if self._public_clob is None:
                self._public_clob = PublicClob(host=self.CLOB_HOST)
            loop = asyncio.get_event_loop()
            info = await loop.run_in_executor(
                None,
                lambda: self._public_clob.get_clob_market_info(condition_id),
            )
            fd = (info or {}).get("fd") or {}
            rate = float(fd.get("r", 0.0) or 0.0)
            exponent = float(fd.get("e", 1.0) or 1.0)
            # A missing or zero rate is unknown fee info, not a fee-free market: keep the
            # fallback so a paper taker fill never goes unfeed.
            if not (0.0 < rate <= 0.25) or exponent <= 0:
                logger.warning(
                    "Ignoring unexpected fee info for %s: rate=%s exponent=%s",
                    condition_id,
                    rate,
                    exponent,
                )
                return
            for token in (info or {}).get("t") or []:
                if token and token.get("t"):
                    self._fee_info_cache[str(token["t"])] = (rate, exponent)
            self._last_fee_info = (rate, exponent)
            self._fee_loaded_conditions.add(condition_id)
        except Exception as exc:
            logger.warning("Could not load fee info for %s: %s", condition_id, exc)
        finally:
            self._fee_info_loading.discard(condition_id)

    async def preload_market_metadata(
        self,
        token_id: str,
        user_id: Any,
        condition_id: Optional[str] = None,
    ) -> None:
        """Warm the fee and tick-size caches using the first subscribed token."""
        if str(token_id) not in self._fee_info_cache:
            self._schedule_fee_info_load(condition_id)
        if token_id in self._tick_size_cache:
            return

        client = await self._get_authenticated_client(user_id)
        if not client:
            logger.debug(
                "Skipping market metadata warmup for token %s: missing authenticated client",
                token_id,
            )
            return

        await self._get_tick_size(token_id, client)

    def _mark_position(self, position: Dict[str, Any], live: bool = False) -> Tuple[float, bool]:
        """What an open position is worth now: its shares walked down the bids of its token, the shares the
        book does not cover at the last bid reached (so a dust bid on top cannot price the whole position).
        Without a book (a market that is over but not settled yet, or a cold stream) it counts at its cost:
        unknown is not lost; the settlement (within about a minute of the result) then moves it to the settled
        PnL. For a live bot (money at stake) a book read that raises is a _BookReadError (the order is refused),
        and a position whose window has ended with no bids counts at 0, so a lost window counts before the
        market closes on Gamma. These marks are for the stop check only, never for the PnL."""
        shares, cost = float(position["shares"]), float(position["cost"])
        bids = None
        if self._order_books is not None:
            try:
                bids = self._order_books.levels(str(position["token_id"]), "SELL")
            except Exception as exc:
                if live:
                    raise _BookReadError(f"book read of token {position.get('token_id')} failed: {exc}") from exc
                bids = None
        if not bids:
            ends = position.get("ends_at")
            if ends is not None and float(ends) <= time.time():
                settled = self._settled_tokens.get(str(position.get("token_id")))
                if settled is not None:
                    return shares * settled, True       # Gamma showed the result; the settle job has not run yet
                if live:
                    return 0.0, True
            return cost, False
        value, remaining, price = 0.0, shares, 0.0
        for price, size in bids:
            take = min(float(size), remaining)
            value += take * float(price)
            remaining -= take
            if remaining <= 1e-9:
                break
        return value + remaining * float(price), True

    SETTLED_TOKENS_KEPT = 512
    RESTING_STAKE_KEEP_S = 3600.0

    def note_settlement(self, token_id: Any, price: float) -> None:
        """Gamma shows the market of `token_id` settled at `price` (0 or 1): the stop check marks an unsettled
        position of it at this price until the settle job books it."""
        if len(self._settled_tokens) >= self.SETTLED_TOKENS_KEPT:
            for old in list(self._settled_tokens)[: self.SETTLED_TOKENS_KEPT // 2]:
                del self._settled_tokens[old]
        self._settled_tokens[str(token_id)] = float(price)

    def ended_unsettled_positions(self, strat_id: str) -> Optional[int]:
        """The bot's open positions (filled, not settled) of markets that have ended and whose result
        note_settlement did not give: the positions the live stop check marks at 0. None when the bot has no stop
        loss (its positions are not read) or is unknown. A DB read: call it off the event loop."""
        view = self.future_orders_service.stop_loss_view(str(strat_id))
        if not view or view.get("stop_loss") is None or float(view["stop_loss"]) <= 0:
            return None
        now = time.time()
        return sum(1 for p in view.get("positions") or []
                   if p.get("ends_at") is not None and float(p["ends_at"]) <= now
                   and str(p.get("token_id")) not in self._settled_tokens)

    def _stake_in_flight(self, strat_id: str, new: Optional[Dict[str, Any]] = None) -> float:
        """The worst loss of the bot's resting bids that are not booked yet (open shares at their price, matched
        shares at their cost less their payout), plus `new`: per market, the largest loss over the outcomes, the
        open bids on the winning token not filled (an adversary fills only the losers)."""
        now = time.time()
        entries = self._resting_stake.get(str(strat_id)) or {}
        for key in [k for k, e in entries.items() if now - e["t"] > self.RESTING_STAKE_KEEP_S]:
            entries.pop(key, None)
        by_market: Dict[str, List[Tuple[str, float, float, float]]] = {}
        for key, e in list(entries.items()) + ([("new", new)] if new else []):
            filled = float(e.get("filled") or 0.0)
            if key != "new":
                if self._is_paper_resting_key(key):
                    if e.get("open", True):
                        try:
                            filled = max(filled, float(self._paper_resting.matched(key) or 0.0))
                        except Exception:
                            pass
                else:
                    filled = max(filled, float(self._live_matched.get(key, 0.0)))
            open_shares = max(float(e["shares"]) - filled, 0.0) if e.get("open", True) else 0.0
            by_market.setdefault(str(e["market"]), []).append((str(e["token"]), float(e["price"]), filled,
                                                               open_shares))
        total = 0.0
        for bids in by_market.values():
            tokens = {tok for tok, _, _, _ in bids}
            winners: List[Optional[str]] = list(tokens) + ([None] if len(tokens) < 2 else [])
            worst = 0.0
            for win in winners:
                loss = 0.0
                for tok, price, filled, open_shares in bids:
                    loss += filled * price - (filled if tok == win else 0.0)
                    if tok != win:
                        loss += open_shares * price
                worst = max(worst, loss)
            total += worst
        return total

    def _note_stake(self, order: Dict[str, Any], key: str, price: float, shares: float) -> None:
        strat_id = str(order.get("strat_id") or "")
        market = order.get("condition_id") or order.get("market_slug") or order.get("token_id")
        self._resting_stake.setdefault(strat_id, {})[str(key)] = {
            "market": str(market), "token": str(order.get("token_id")), "price": float(price),
            "shares": float(shares), "filled": 0.0, "open": True, "t": time.time()}

    def _stake_off_book(self, order: Dict[str, Any], key: str, filled: float) -> None:
        """A staked bid is off the book with `filled` shares matched: drop it when none matched, else keep the
        matched shares until they are booked."""
        entries = self._resting_stake.get(str(order.get("strat_id") or ""))
        entry = None if entries is None else entries.get(str(key))
        if entry is None:
            return
        if filled <= 1e-9:
            entries.pop(str(key), None)
        else:
            entry["filled"], entry["open"] = max(float(entry.get("filled") or 0.0), float(filled)), False

    async def _stop_loss_hit(self, order: Dict[str, Any], mode: str,
                             stake: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """The bot's total PnL (settled PnL plus its open positions at the book) against its stop loss, before
        every order, taker or resting, live or paper. At or past the stop the bot is deactivated at once and
        its rows that have not traded are cancelled, so nothing it made for the next windows sends. Returns the
        refusal (the numbers, or `inactive` for a bot stopped earlier whose rows the monitor still holds, or
        `error` when the check itself failed: with money at stake the order does not go out), else None."""
        strat_id = order.get("strat_id")
        if not strat_id:
            return None
        pool = self._live_executor if mode == "live" else self._paper_executor
        loop = asyncio.get_running_loop()
        try:
            view = await loop.run_in_executor(
                pool, lambda: self.future_orders_service.stop_loss_view(str(strat_id)))
            if not view:
                return None
            if not view.get("is_active"):
                if mode == "live":
                    self._sweep_paused_bot(str(strat_id), "paused")
                return {"inactive": True}
            self._paused_swept.discard(str(strat_id))
            if view.get("stop_loss") is None or float(view["stop_loss"]) <= 0:
                return None
            pnl = self._stop_loss_pnl(view, live=mode == "live")
            if pnl["total"] > -float(view["stop_loss"]) + 1e-9:
                if stake is None:
                    return None
                # The bid's worst loss with the bot's other bids not booked yet must stay inside the stop: the bid
                # is refused (the bot keeps running) when it could take the loss past the stop.
                flight = self._stake_in_flight(str(strat_id), stake)
                if pnl["total"] - flight > -float(view["stop_loss"]) + 1e-9:
                    return None
                self._log_order_event("stake_refused", order, mode, stop_loss=float(view["stop_loss"]),
                                      stake_in_flight=round(flight, 4), **self._stop_loss_numbers(view, pnl))
                return {"error": f"stake in flight {flight:.2f} USDC with total PnL {pnl['total']:.2f} would pass "
                                 f"the stop loss of {float(view['stop_loss']):.2f}", "stake": True}
            cancelled = await self._stop_bot(order, pool)
        except _BookReadError as exc:
            logger.warning("Stop loss check of bot %s: %s; order %s not sent", strat_id, exc, order.get("id"))
            return {"error": f"stop loss check failed: {exc}"}
        except Exception as exc:
            logger.error("Stop loss check of bot %s failed; order %s not sent: %s", strat_id, order.get("id"), exc,
                         exc_info=True)
            return {"error": f"stop loss check failed: {exc}"}
        return self._log_stop_loss(order, mode, view, pnl, cancelled)

    def _stop_loss_pnl(self, view: Dict[str, Any], live: bool = False) -> Dict[str, Any]:
        """The bot's total PnL for its stop loss: settled PnL plus its open positions marked at the bids."""
        open_value, open_cost, unmarked = 0.0, 0.0, 0
        for position in view.get("positions") or []:
            value, marked = self._mark_position(position, live=live)
            open_value += value
            open_cost += float(position["cost"])
            unmarked += 0 if marked else 1
        settled = float(view.get("strat_pnl") or 0.0)
        return {"total": settled + open_value - open_cost, "settled": settled, "open_value": open_value,
                "open_cost": open_cost, "unmarked": unmarked}

    def _stop_loss_numbers(self, view: Dict[str, Any], pnl: Dict[str, Any]) -> Dict[str, Any]:
        return {"total_pnl": round(pnl["total"], 4), "settled_pnl": round(pnl["settled"], 4),
                "open_pnl": round(pnl["open_value"] - pnl["open_cost"], 4),
                "open_positions": len(view.get("positions") or []), "unmarked_positions": pnl["unmarked"]}

    def _log_stop_loss(self, order: Dict[str, Any], mode: str, view: Dict[str, Any], pnl: Dict[str, Any],
                       cancelled: List[Any]) -> Dict[str, Any]:
        numbers = {**self._stop_loss_numbers(view, pnl), "cancelled_rows": len(cancelled)}
        logger.error("Bot %s stopped: total PnL %.2f (settled %.2f, open %.2f) is at its stop loss of %.2f USDC; "
                     "%d open rows cancelled", order.get("strat_id"), pnl["total"], pnl["settled"],
                     pnl["open_value"] - pnl["open_cost"], float(view["stop_loss"]), len(cancelled))
        self._log_order_event("stop_loss", order, mode, stop_loss=float(view["stop_loss"]), **numbers)
        return numbers

    @staticmethod
    def _stop_refusal(order: Dict[str, Any], stopped: Dict[str, Any]) -> Dict[str, Any]:
        if stopped.get("inactive"):
            return {"success": False, "not_sent": True,
                    "error": f"Strategy {order.get('strat_id')} is deactivated: order not sent"}
        if stopped.get("error"):
            return {"success": False, "not_sent": True, "error": str(stopped["error"])}
        return {"success": False, "error": "stop loss reached", "stop_loss": True, **stopped}

    async def _stop_bot(self, order: Dict[str, Any], pool) -> List[Any]:
        """Stop the bot of `order` and its twin (stop_strategy_with_resting) and cancel their live resting bids on
        the exchange in the background: the bids that this process placed and the ones the rows show. Those rows
        stay open, so their fills can still be booked. Returns the cancelled row ids."""
        from _services import bot_twins

        strat_id = str(order.get("strat_id"))
        loop = asyncio.get_running_loop()

        def stop() -> Tuple[Dict[str, List[Any]], List[str]]:
            stopped = self.future_orders_service.stop_strategy_with_resting(strat_id)
            try:
                pair = [str(bot) for bot in bot_twins.pair_ids(strat_id, create=False)]
            except Exception as exc:
                logger.warning("Stop of bot %s: its twin could not be read: %s", strat_id, exc)
                pair = [strat_id]
            return stopped, pair

        stopped, pair = await loop.run_in_executor(pool, stop)
        self._paused_swept.update(pair)          # the stop cancels these bids: no second sweep by the pause check
        bids: Dict[str, Dict[str, Any]] = {}
        for bot in pair:
            for key, (bid_order, _) in list((self._live_resting.get(bot) or {}).items()):
                bids[key] = bid_order
        for row in stopped.get("live_resting") or []:
            key = row.get("clob_order_id")
            if key and str(key) not in bids:
                bids[str(key)] = {"id": row.get("row_id"), "user_id": order.get("user_id"), "token_id": None}
        if bids:
            logger.warning("Bot %s stopped: %d live resting bids are cancelled", strat_id, len(bids))
            self._spawn_background(self._cancel_bids_of_stopped_bot(strat_id, bids))
        return list(stopped.get("cancelled") or [])

    async def _cancel_bids_of_stopped_bot(self, strat_id: str, bids: Dict[str, Dict[str, Any]],
                                          reason: str = "stop") -> None:
        """Cancel all the bids in ONE request per account (cancel_bids_batch), then make sure each one is off the
        book: a bid that the batch did not confirm is cancelled again on its own (STOP_CANCEL_TRIES)."""
        try:
            await self.cancel_bids_batch(bids, reason=reason)
        except Exception as exc:
            logger.warning("Stop of bot %s: batch cancel failed (%s); single cancels follow", strat_id, exc)
        for key, bid_order in bids.items():
            if self.cancel_confirmed(key):
                continue
            for attempt in range(self.STOP_CANCEL_TRIES):
                if attempt:
                    await asyncio.sleep(self.STOP_CANCEL_RETRY_S)
                try:
                    await self.cancel_resting_order(bid_order, key)
                except Exception as exc:
                    logger.warning("Stop of bot %s: cancel of bid %s failed: %s", strat_id, key, exc)
                if self.cancel_confirmed(key):
                    break
            else:
                logger.error("Stop of bot %s: cancel of live bid %s not confirmed after %d tries (status %s); "
                             "check it by hand", strat_id, key, self.STOP_CANCEL_TRIES,
                             self._live_cancel_status.get(key))

    @staticmethod
    def _utc_day() -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    async def _reserve_live_stake(self, order: Dict[str, Any], size_usdc: float) -> Optional[Tuple[str, str]]:
        """Reserve `size_usdc` of the bot's daily live stake; None when the order would pass the cap.

        The day's filled stake is read from the DB once per (bot, day), so a restart keeps the count.
        Returns the key to settle with `_settle_live_stake`, or ("", "") when the cap is off."""
        cap = self.LIVE_DAILY_STAKE_CAP_USDC
        strat_id = order.get("strat_id")
        if (cap <= 0 or not strat_id or str(order.get("side") or "BUY").upper() != "BUY"
                or not (parse_snapshot(order.get("updown_parameters")) or {}).get("daily_stake_cap")):
            return ("", "")
        key = (str(strat_id), self._utc_day())
        # One lock per (bot, day): the first order of a bot's day reads the DB, and other bots never wait on it.
        lock = self._live_stake_locks.get(key)
        if lock is None:
            if len(self._live_stake_locks) > 4096:
                self._live_stake_locks.clear()
            lock = self._live_stake_locks[key] = asyncio.Lock()
        async with lock:
            if key not in self._live_stake:
                loop = asyncio.get_running_loop()
                spent = await loop.run_in_executor(
                    self._live_io_executor, self.future_orders_service.live_stake_since, key[0], key[1])
                self._live_stake[key] = float(spent or 0.0)
            if self._live_stake[key] + size_usdc > cap + 1e-9:
                return None
            self._live_stake[key] += size_usdc
            return key

    def _settle_live_stake(self, key: Optional[Tuple[str, str]], reserved: float, spent: float) -> None:
        """Replace an order's reservation with the stake it really spent (0 without a fill)."""
        if key and key[0] and key in self._live_stake:
            self._live_stake[key] = max(0.0, self._live_stake[key] - reserved + max(0.0, spent))

    def _bot_lock(self, strat_id: str) -> asyncio.Lock:
        lock = self._bot_locks.get(strat_id)
        if lock is None:
            lock = self._bot_locks[strat_id] = asyncio.Lock()
        return lock

    def _inflight_stake(self, strat_id: Any) -> float:
        return sum((self._live_inflight.get(str(strat_id)) or {}).values())

    def _end_inflight(self, strat_id: Any, order_id: str) -> None:
        """The order's result is known (or nothing was sent): its stake no longer holds the bot's stop headroom."""
        orders = self._live_inflight.get(str(strat_id))
        if orders is not None:
            orders.pop(str(order_id), None)
            if not orders:
                self._live_inflight.pop(str(strat_id), None)

    async def _end_inflight_booked(self, strat_id: Any, order_id: str) -> None:
        """End the in-flight entry of an order whose fill is booked, under the bot's lock. An order of the bot
        that holds the lock may have read its positions before this fill was written: its stop check still
        counts this order in flight. The next order takes the lock after this, so its positions show the fill."""
        if str(order_id) not in (self._live_inflight.get(str(strat_id)) or {}):
            return
        async with self._bot_lock(str(strat_id)):
            self._end_inflight(strat_id, order_id)

    @staticmethod
    def _answer_is_no_match(response: Dict[str, Any]) -> bool:
        """A FAK that matched nothing, answered as HTTP 200 with success false (the other shape raises).

        Code 'unmatched' is not one: Polymarket says the placement still succeeded (the delay failed)."""
        if response.get("success"):
            return False
        return response.get("code") == "fak_not_filled" or (
            "no orders found to match" in str(response.get("errorMsg") or response.get("error") or "").lower()
        )

    @staticmethod
    def _order_record_status(record: Dict[str, Any]) -> str:
        """The order record's status in plain upper case (REST may prefix it, as trades get TRADE_STATUS_)."""
        status = str((record or {}).get("status") or "").strip().upper()
        return status[len("ORDER_STATUS_"):] if status.startswith("ORDER_STATUS_") else status

    async def _poll_order_record(self, client: TradingClient, clob_id: str, timeout_s: float,
                                 poll_s: Optional[float] = None,
                                 reads: Optional[Dict[str, int]] = None) -> Tuple[Dict[str, Any], bool]:
        """Read the order record every `poll_s` until its status is final (not DELAYED, LIVE or unknown);
        (record, final). An order the exchange does not know reads as empty or fails, and is never final.
        `reads` (optional) gets the number of reads that succeeded ("ok") and failed ("failed")."""
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + timeout_s
        record: Dict[str, Any] = {}
        failed_reads = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(self.DELAYED_ORDER_POLL_S if poll_s is None else poll_s)
            try:
                record = await loop.run_in_executor(self._live_io_executor, client.get_order, clob_id) or {}
            except Exception as exc:
                failed_reads += 1
                if reads is not None:
                    reads["failed"] = reads.get("failed", 0) + 1
                if failed_reads == 1:
                    logger.warning("Delayed order %s: order read failed: %s", clob_id, exc)
                continue
            if reads is not None:
                reads["ok"] = reads.get("ok", 0) + 1
            status = self._order_record_status(record)
            if status in self.FINAL_ORDER_STATUSES or status.startswith("CANCELED"):
                return record, True
        return record, False

    async def _taker_legs_from_trades(self, client: TradingClient, clob_id: str, token_id: str,
                                      trade_ids: List[str]) -> Optional[List[Tuple[float, float]]]:
        """(shares, price) legs of a taker order on our token, from the maker legs of its trades; None when they
        cannot be read. A maker leg on the other token (a BUY of the complement) is priced at 1 - its price."""
        if not trade_ids:
            return None
        loop = asyncio.get_running_loop()
        fill: List[Tuple[float, float]] = []
        for trade_id in trade_ids:
            try:
                rows = await loop.run_in_executor(self._live_io_executor, client.get_trades, {"id": trade_id}) or []
            except Exception as exc:
                logger.warning("Delayed order %s: trade %s read failed: %s", clob_id, trade_id, exc)
                return None
            legs = [leg for row in rows if str(row.get("id")) == str(trade_id)
                    and str(row.get("taker_order_id")) == str(clob_id) for leg in row.get("maker_orders") or []]
            if not legs:
                return None
            for leg in legs:
                size = self._safe_float(leg.get("matched_amount"), 0.0)
                price = self._safe_float(leg.get("price"), 0.0)
                if str(leg.get("asset_id")) != str(token_id):
                    price = 1.0 - price
                if size > 0:
                    fill.append((size, price))
        return fill or None

    async def _resolve_delayed_answer(self, client: TradingClient, order_id: str, token_id: str,
                                      response: Dict[str, Any], side: str = "BUY",
                                      polled: Optional[Tuple[Dict[str, Any], bool]] = None,
                                      condition_id: Optional[str] = None) -> Dict[str, Any]:
        """A "delayed" answer (crypto markets delay every taker order) has no fill amounts yet: read the
        order until the exchange has matched it, then price the fill from its trades, with the paper fee.

        A final record with nothing matched is a no-match. A record that stays unread or not final is
        `unresolved`: the order may still fill, so the caller must not send again. When the trades cannot
        be read, the price is the order price (the cap: an upper bound for a BUY, a lower bound for a
        SELL) and `cost_estimated` is set. `polled` is a (record, final) already read, so it is not read again."""
        clob_id = response.get("orderID")
        if not clob_id:
            return {"success": False, "unresolved": True, "errorMsg": "delayed answer without an order id"}
        if polled is None:
            polled = await self._poll_order_record(client, clob_id, self.DELAYED_ORDER_TIMEOUT_S)
        record, final = polled
        shares = self._safe_float(record.get("size_matched"), 0.0)
        cap = self._safe_float(record.get("price"), 0.0)
        if shares <= 0:
            if final:
                return {"success": False, "errorMsg": "delayed order matched nothing", "code": "fak_not_filled",
                        "orderID": clob_id}
            logger.error("Delayed order %s (row %s) is not resolved after %.1fs: status %r",
                         clob_id, order_id, self.DELAYED_ORDER_TIMEOUT_S, record.get("status"))
            return {"success": False, "unresolved": True, "orderID": clob_id,
                    "errorMsg": f"delayed order not resolved (status {record.get('status')!r})"}
        trade_ids = [str(t) for t in record.get("associate_trades") or []]
        legs = await self._taker_legs_from_trades(client, clob_id, token_id, trade_ids)
        sell = str(side or "BUY").upper() == "SELL"
        in_cap = (lambda avg: cap - 1e-6 <= avg <= 1.0 + 1e-6) if sell else (lambda avg: 0 < avg <= cap + 1e-6)
        got = sum(quantity for quantity, _ in legs or [])
        estimated = (not legs or abs(got - shares) > 1e-4 * max(1.0, shares)
                     or not in_cap(sum(quantity * price for quantity, price in legs) / got))
        if estimated:
            legs = [(shares, cap)]
        if estimated or not final:
            logger.warning("Delayed order %s (row %s): status %r, %.6f shares, %.6f USDC notional%s",
                           clob_id, order_id, record.get("status"), shares, sum(q * p for q, p in legs),
                           " (estimated at the cap)" if estimated else "")
        fee_terms = await self._live_fee_terms(client, token_id, condition_id)
        return self._booked_taker_fill({**response, "tradeIDs": trade_ids or list(response.get("tradeIDs") or [])},
                                       side, legs, fee_terms, estimated)

    async def _price_matched_answer(self, client: TradingClient, token_id: str, condition_id: Optional[str],
                                    response: Dict[str, Any], side: str) -> Dict[str, Any]:
        """A 'matched' answer: price it from its trades as a delayed one, so the fee is added to the legs' notional
        and never to the answer's own USDC amount (which may hold the fee already). When the trades cannot be read
        or do not add up to the answer's shares, the legs are the answer's average price (`cost_estimated`)."""
        if response.get("feeUsdc") is not None:
            return response
        sell = str(side or "BUY").upper() == "SELL"
        shares = self._safe_float(response.get("makingAmount" if sell else "takingAmount"), 0.0)
        usdc = self._safe_float(response.get("takingAmount" if sell else "makingAmount"), 0.0)
        legs = await self._taker_legs_from_trades(
            client, response.get("orderID"), token_id, [str(t) for t in response.get("tradeIDs") or []])
        estimated = legs is None or abs(sum(q for q, _ in legs) - shares) > 1e-4 * max(1.0, shares)
        if estimated:
            if shares <= 0 or usdc <= 0:
                return response
            legs = [(shares, usdc / shares)]
        fee_terms = await self._live_fee_terms(client, token_id, condition_id)
        return self._booked_taker_fill(response, side, legs, fee_terms, estimated)

    async def _reconcile_unresolved_order(self, order_id: str, order: Dict[str, Any], client: TradingClient,
                                          clob_id: str, active_orders,
                                          stake: Optional[Tuple[Optional[Tuple[str, str]], float]] = None,
                                          from_failed: bool = False) -> None:
        """Read an unresolved order again in the background and book its fill, or close the row if none.

        `stake` is the (key, reserved) daily stake the order still holds; it is settled with the real result, and
        at the latest when this check ends (an order still not final: at the shares its record shows matched).
        `from_failed`: the row is 'failed' (the reconcile after a restart), so a fill is booked on it and a
        no-match changes nothing."""
        loop = asyncio.get_running_loop()
        stake_key, reserved = stake or (None, 0.0)
        side = str(order.get("side", "BUY")).upper()
        settled = False
        record: Dict[str, Any] = {}
        reads: Dict[str, int] = {}
        try:
            polled = await self._poll_order_record(client, clob_id, self.UNRESOLVED_ORDER_RECONCILE_S,
                                                   self.UNRESOLVED_ORDER_POLL_S, reads=reads)
            record = polled[0] or {}
            resolved = await self._resolve_delayed_answer(
                client, order_id, str(order.get("token_id")), {"success": True, "orderID": clob_id},
                side=side, polled=polled, condition_id=order.get("condition_id"))
            if resolved.get("success"):
                self._log_order_event("fill", {**order, "id": order_id}, "live", liquidity="taker",
                                      taking=resolved.get("takingAmount"), making=resolved.get("makingAmount"),
                                      price=self._live_fill_price(side, resolved), fee=resolved.get("feeUsdc"),
                                      reason="reconciled")
                # The stake is the notional: the fee is not counted.
                self._settle_live_stake(stake_key, reserved, self._safe_float(resolved.get("makingAmount"), reserved)
                                        - self._safe_float(resolved.get("feeUsdc"), 0.0))
                settled = True
                fill = {**resolved, "liquidity": "taker"}
                try:
                    booked = await self._handle_successful_execution(
                        order_id, order, fill, active_orders=active_orders, from_failed=from_failed)
                except Exception as exc:
                    booked = {"success": False, "error": str(exc)}
                if booked.get("success"):
                    await self._end_inflight_booked(order.get("strat_id"), order_id)
                    return
                logger.error("Order %s (row %s) filled (taking %s, making %s) but the fill was not saved (%s); "
                             "booked again in the background", clob_id, order_id,
                             resolved.get("takingAmount"), resolved.get("makingAmount"), booked.get("error"))
                if not from_failed:
                    self._spawn_background(self._rebook_unbooked_fill(order_id, order, fill, active_orders, None))
                else:
                    logger.error("Order %s (row %s): check it by hand", clob_id, order_id)
                return
            if not resolved.get("unresolved"):
                self._settle_live_stake(stake_key, reserved, 0.0)
                settled = True
                self._end_inflight(order.get("strat_id"), order_id)
                if from_failed:
                    logger.info("Failed row %s: order %s matched nothing; the row stays failed", order_id, clob_id)
                    return
                await self._live_write(lambda: self.future_orders_service.update_future_order_status(
                    order_id, "cancelled"), f"Cancel of unresolved row {order_id}")
                logger.warning("Unresolved order %s (row %s) matched nothing; row cancelled", clob_id, order_id)
                return
            if reads.get("ok") and not record:
                # Every read that worked shows no order: the exchange does not know this hash (the post never
                # landed). The order cannot fill, so it no longer holds the bot's stop headroom.
                self._end_inflight(order.get("strat_id"), order_id)
                logger.error("Order %s (row %s) is not known to the exchange after %.0fs: check it by hand",
                             clob_id, order_id, self.UNRESOLVED_ORDER_RECONCILE_S)
            else:
                logger.error("Order %s (row %s) still unresolved after %.0fs: check it by hand",
                             clob_id, order_id, self.UNRESOLVED_ORDER_RECONCILE_S)
        except asyncio.CancelledError:
            settled = True          # the worker stops: the row stays for the reconcile after the restart
            raise
        except Exception as e:
            logger.error("Reconcile of order %s (row %s) failed: %s", clob_id, order_id, e, exc_info=True)
        finally:
            if not settled:
                # The check is over: the stake is what the last record shows matched. With no record (no read
                # worked, or the exchange does not know the order) the reservation stays, as it is not known
                # that nothing filled. The in-flight entry stays unless the exchange surely does not know the
                # order: it may still fill, so the stop counts it.
                if record:
                    matched = (self._safe_float(record.get("size_matched"), 0.0)
                               * self._safe_float(record.get("price"), 0.0))
                    self._settle_live_stake(stake_key, reserved, matched)

    def _logged_order_hashes(self, row_ids: List[str]) -> Dict[str, str]:
        """The CLOB id or order hash of the last order that the order log (RECONCILE_LOG_DAYS days) has for each
        row and that has no end in the log: from the signed, ack, error, unresolved and no_fill lines. A send whose
        later line ends it (a 'killed' ack, or a no_fill line with the same send_seq: the row went back to
        'started') gives no hash, so an older order of the row is never read for a newer one that has no line.
        Reads the files in the calling thread."""
        wanted = {str(row_id) for row_id in row_ids}
        found: Dict[str, Tuple[Optional[str], Any]] = {}       # row -> (hash, send_seq) of its last open order
        if not wanted:
            return {}
        today = datetime.datetime.now(datetime.timezone.utc).date()
        for back in range(self.RECONCILE_LOG_DAYS - 1, -1, -1):
            day = (today - datetime.timedelta(days=back)).strftime("%Y-%m-%d")
            path = os.path.join(order_event_log.directory, f"{day}.jsonl")
            try:
                fh = open(path, encoding="utf-8")
            except OSError:
                continue
            with fh:
                for line in fh:
                    if '"order_id"' not in line or not any(row_id in line for row_id in wanted):
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    row_id = str(row.get("order_id"))
                    if row_id not in wanted or row.get("mode") != "live":
                        continue
                    event, send_seq = row.get("event"), row.get("send_seq")
                    ends = (event == "no_fill" and send_seq is not None) or (
                        event == "ack" and row.get("status") == "killed")
                    if ends:
                        last = found.get(row_id)
                        if last is not None and (last[1] is None or send_seq is None or last[1] == send_seq):
                            found[row_id] = (None, None)
                        continue
                    clob_id = row.get("clob_order_id") or row.get("order_hash")
                    if clob_id:
                        found[row_id] = (str(clob_id), send_seq)
        return {row_id: clob_id for row_id, (clob_id, _) in found.items() if clob_id}

    async def reconcile_live_rows_at_startup(self, active_orders=None) -> int:
        """After a restart: read again, in the background, every live row whose result the DB does not know
        (future_orders_service.live_rows_to_reconcile: 'executing' rows and 'failed' rows with a CLOB id, of the
        last 24 h), by its CLOB id, else by the order hash that the order log has for it. A row with neither is
        logged for a person to check. An 'executing' BUY row holds its stake in flight (the stop counts it) until
        its check ends; that entry is set before this returns, so the first order after the restart counts it.
        The order log scan and the checks run in the background (RECONCILE_CONCURRENCY at one time), so the
        monitor start does not wait for them. Returns the number of rows read again."""
        loop = asyncio.get_running_loop()
        try:
            rows = await loop.run_in_executor(self._live_io_executor,
                                              self.future_orders_service.live_rows_to_reconcile)
        except Exception as exc:
            logger.error("Startup reconcile: the live rows could not be read: %s", exc, exc_info=True)
            return 0
        if not rows:
            return 0
        for row in rows:
            if (row.get("status") != "failed" and row.get("strat_id")
                    and str(row.get("side") or "BUY").upper() == "BUY"):
                size = self._safe_float(row.get("order_size_usdc"), 0.0)
                if size > 0:
                    self._live_inflight.setdefault(str(row["strat_id"]), {})[str(row.get("id"))] = size
        self._spawn_background(self._reconcile_startup_rows_logged(rows, active_orders))
        return len(rows)

    async def _reconcile_startup_rows_logged(self, rows: List[Dict[str, Any]], active_orders) -> None:
        try:
            await self._reconcile_startup_rows(rows, active_orders)
        except Exception as exc:
            logger.error("Startup reconcile of live rows failed: %s", exc, exc_info=True)

    async def _reconcile_startup_rows(self, rows: List[Dict[str, Any]], active_orders) -> int:
        """The background part of reconcile_live_rows_at_startup. Returns the number of checks started."""
        loop = asyncio.get_running_loop()
        missing = [str(row.get("id")) for row in rows if not row.get("clob_order_id")]
        logged: Dict[str, str] = {}
        if missing:
            try:
                logged = await loop.run_in_executor(self._live_io_executor, self._logged_order_hashes, missing)
            except Exception as exc:
                logger.warning("Startup reconcile: the order log could not be read: %s", exc)
        limit = asyncio.Semaphore(max(1, self.RECONCILE_CONCURRENCY))

        async def check(*args, **kwargs) -> None:
            async with limit:
                await self._reconcile_unresolved_order(*args, **kwargs)

        started = 0
        for row in rows:
            row_id = str(row.get("id"))
            status = row.get("status")
            clob_id = row.get("clob_order_id") or logged.get(row_id)
            if not clob_id:
                logger.error("Live row %s (status %s, bot %s, market %s) has no CLOB id and no order hash in the "
                             "order log: check it by hand", row_id, status, row.get("strat_id"), row.get("market_slug"))
                self._end_inflight(row.get("strat_id"), row_id)     # no check ends it: a person checks the row
                continue
            client = await self._get_authenticated_client(row.get("user_id"))
            if not client:
                logger.error("Live row %s (order %s): no authenticated client for the reconcile: check it by hand",
                             row_id, clob_id)
                self._end_inflight(row.get("strat_id"), row_id)
                continue
            order = dict(row)
            from_failed = status == "failed"
            stake = None
            buy = str(order.get("side") or "BUY").upper() == "BUY"
            if buy and order.get("strat_id"):
                size = self._safe_float(order.get("order_size_usdc"), 0.0)
                at = order.get("triggered_at") or order.get("updated_at")
                day = self._as_utc(at).strftime("%Y-%m-%d") if isinstance(at, datetime.datetime) else self._utc_day()
                # live_stake_since counts an 'executing' row at its size, a 'failed' one not at all.
                stake = ((str(order["strat_id"]), day), 0.0 if from_failed else size)
            logger.warning("Startup reconcile: live row %s (status %s) is read again as order %s", row_id, status,
                           clob_id)
            self._log_order_event("reconcile", {**order, "id": row_id}, "live", liquidity="taker",
                                  clob_order_id=clob_id, status=status,
                                  reason="clob_id" if row.get("clob_order_id") else "logged_hash")
            self._spawn_background(check(
                row_id, order, client, str(clob_id), active_orders, stake=stake, from_failed=from_failed))
            started += 1
        return started

    async def drain(self, timeout_s: Optional[float] = None) -> int:
        """At shutdown: send no new live order or resting bid, then wait (SHUTDOWN_DRAIN_S at most) for the live
        executions in flight and the background checks to end. Returns the number still running; their rows stay
        for the reconcile after the restart."""
        self._draining = True
        timeout_s = self.SHUTDOWN_DRAIN_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + timeout_s
        current = asyncio.current_task()
        pending: set = set()
        while True:
            # A task can start another (a send starts its reconcile): look again until none is left.
            pending = {task for task in (self._live_executions | self._background_tasks | self._resting_posts)
                       if not task.done() and task is not current}
            left = deadline - time.monotonic()
            if not pending or left <= 0:
                break
            await asyncio.wait(pending, timeout=left)
        if pending:
            logger.error("Shutdown: %d live tasks still running after %.0fs; their rows stay for the startup "
                         "reconcile", len(pending), timeout_s)
        await self._cancel_live_resting_at_shutdown()
        try:
            await asyncio.get_running_loop().run_in_executor(None, order_event_log.flush, 2.0)
        except Exception:
            pass
        return len(pending)

    SHUTDOWN_CANCEL_S = 8.0

    async def _cancel_live_resting_at_shutdown(self) -> int:
        """At shutdown: cancel every live resting bid this process placed and has not seen off the book, so no bid
        rests without an owner until its GTD expiration. Their rows keep the CLOB id; a matched size is booked by
        the strategy after the restart, for RECOVER_RULES only (LabStrategy._recover_live_bids). A cancel that
        failed or got no clear answer is sent again (STOP_CANCEL_RETRY_S apart) inside SHUTDOWN_CANCEL_S; a
        'not_canceled' answer (the bid is matched or gone already) is final. Returns the number of bids cancelled."""
        self._resting_swept = True
        bids = [(key, bid_order) for by_bot in list(self._live_resting.values())
                for key, (bid_order, _) in list(by_bot.items())]
        if not bids:
            return 0
        logger.warning("Shutdown: %d live resting bids are cancelled", len(bids))
        try:
            await asyncio.wait_for(self.cancel_bids_batch(dict(bids), reason="shutdown"), self.SHUTDOWN_CANCEL_S / 2)
        except Exception as exc:
            logger.error("Shutdown: batch cancel of live resting bids failed: %r; single cancels follow", exc)

        async def cancel(key: str, bid_order: Dict[str, Any]) -> None:
            attempt = 0
            if self._live_cancel_status.get(key) in ("canceled", "not_canceled", "no_client"):
                return              # the batch settled it
            while True:
                try:
                    await self.cancel_resting_order(bid_order, key)
                except Exception as exc:
                    logger.error("Shutdown: cancel of live resting bid %s failed: %s", key, exc)
                status = self._live_cancel_status.get(key)
                if status in ("canceled", "not_canceled", "no_client"):
                    return
                attempt += 1
                logger.warning("Shutdown: cancel of live resting bid %s not confirmed (%s); sent again",
                               key, status)
                await asyncio.sleep(self.STOP_CANCEL_RETRY_S * min(attempt, 4))

        try:
            await asyncio.wait_for(asyncio.gather(*(cancel(k, o) for k, o in bids)), self.SHUTDOWN_CANCEL_S)
        except asyncio.TimeoutError:
            logger.error("Shutdown: live resting bid cancels still running after %.0fs", self.SHUTDOWN_CANCEL_S)
        return len(bids)

    def _track_live_execution(self) -> Optional[asyncio.Task]:
        task = asyncio.current_task()
        if task is not None:
            self._live_executions.add(task)
        return task

    def _sent_order_hash(self, client: TradingClient, sent: Dict[str, Any]) -> Optional[str]:
        """The hash of the order whose post began (the CLOB's order id), worked out once. None when no post
        began, the hash cannot be worked out, or an answer showed that the CLOB's id is not this hash."""
        if not sent.get("signed") or not self._order_hash_trusted:
            return None
        if "hash" not in sent:
            try:
                sent["hash"] = client.order_hash(sent["signed"])
            except Exception as exc:
                logger.warning("Order hash could not be worked out: %s", exc)
                sent["hash"] = None
        return sent["hash"]

    def _check_order_hash(self, order_id: str, response: Optional[Dict[str, Any]],
                          sent: Dict[str, Any]) -> Optional[bool]:
        """Whether the answer's order id is the local order hash (None when one is missing). The first
        mismatch stops the read-back by hash: an order with a lost answer is then left failed, as before."""
        answer_id, local = (response or {}).get("orderID"), sent.get("hash")
        if not answer_id or not local:
            return None
        match = str(answer_id).lower() == str(local).lower()
        if not match and self._order_hash_trusted:
            self._order_hash_trusted = False
            logger.error("Order %s: CLOB order id %s is not the local order hash %s; a post whose answer is "
                         "lost is no longer read back by its hash", order_id, answer_id, local)
        return match

    @staticmethod
    def _post_may_have_landed(error: Exception) -> bool:
        """False only when the exchange surely did not take a post that raised: a 4xx answer, a rate limit,
        a check before the send, or a connection that never opened. A timeout, a 5xx, a dropped connection or
        an answer that cannot be read may hide an order the exchange took."""
        if isinstance(error, RequestRejectedError):
            return not (isinstance(error.status, int) and 400 <= error.status < 500)
        if isinstance(error, (RateLimitError, UserInputError)):
            return False
        if isinstance(error, TransportError) and isinstance(
                error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return False
        return True

    async def _read_back_lost_order(self, order_id, order, client, sent, reason, active_orders, loop,
                                    stake=None) -> Optional[Dict[str, Any]]:
        """The exchange may hold the order although its answer is lost (a timeout, a 5xx, 'unmatched'): the
        order is unresolved under its own hash, which is the CLOB's order id, so nothing sends it again and the
        background check books its fill or closes the row. None when the hash is not known."""
        clob_id = await loop.run_in_executor(self._live_io_executor, self._sent_order_hash, client, sent)
        if not clob_id:
            return None
        logger.warning("Order %s for market %s: %s; the order is read back as %s",
                       order_id, order.get("market_slug"), reason, clob_id)
        return await self._handle_unresolved_order(order_id, order, client, {"orderID": clob_id, "errorMsg": reason},
                                                   active_orders, loop, stake=stake)

    @staticmethod
    def _ages_at(price_data: Optional[Dict[str, Any]], at_perf: float) -> Optional[Dict[str, float]]:
        """timing_ages_ms as it was at `at_perf`: a line written after the post keeps the ages of its moment
        (the marks set after that moment are left out)."""
        timing = (price_data or {}).get("_timing")
        if not isinstance(timing, dict):
            return None
        ages = {}
        for key, value in timing.items():
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if value <= at_perf:
                ages[key] = round((at_perf - value) * 1000, 3)
        return ages or None

    @staticmethod
    def _dropped_result() -> Dict[str, Any]:
        return {"success": False, "not_sent": True, "dropped": True,
                "error": "Live order is no longer eligible for execution"}

    @staticmethod
    async def _gate_go(gate: Optional[_SendGate]) -> bool:
        """True when the order may go out: no gate, or the gate gave the go (waits for the claim)."""
        if gate is None:
            return True
        if gate.task is not None and not gate.task.cancelled():
            try:
                await gate.task
            except Exception:
                pass
        return gate.event.is_set() and gate.go

    async def _execute_market_order_with_retries(
        self,
        client: TradingClient,
        token_id: str,
        side: str,
        order_size_usdc: float,
        execution_price_snapshot: float,
        order_id: str,
        price_data: Optional[Dict[str, Any]] = None,
        expiration_time: Optional[int] = None,
        market_slug: Optional[str] = None,
        updown_parameters: Optional[Dict[str, Any]] = None,
        sent: Optional[Dict[str, Any]] = None,
        strat_id: Optional[str] = None,
        user_id: Any = None,
        gate: Optional[_SendGate] = None,
        before_send_log: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Execute a FAK market order with retries and return (response or error).

        `sent` tells the caller what reached the exchange when this raises: "signed" is the order of the attempt
        whose post began (unset before), "answered" is set once that post has an answer, and "hash" is the
        order's hash when known.

        With `gate` (the row's claim runs while the order is signed), the order is posted only after the gate's
        go; on a drop nothing is sent and the result is `dropped`. The send line and the diagnostic are written
        after the post began, with the time and the signal ages of the send moment; `before_send_log` runs just
        before the first send line (for the decision line)."""
        loop = asyncio.get_event_loop()
        sent = {} if sent is None else sent
        response: Optional[Dict[str, Any]] = None
        self._mark_timing(price_data, "execution_retry_started_at")
        # Tick size is token-level, so fetch/cache it once outside the retry loop.
        tick_size = await self._get_tick_size(token_id, client)
        self._mark_timing(price_data, "execution_tick_size_ready_at")
        tick_size_refreshed = False
        # A strategy whose paper model sends one shot (the stale-ask taker) asks for one attempt.
        max_attempts = int((updown_parameters or {}).get("fak_attempts") or self.MAX_MARKET_ORDER_RETRIES)

        attempt_idx = 0
        while attempt_idx < max_attempts:
            attempt_idx += 1
            sent.clear()            # an attempt that is retried matched nothing (or was never posted)
            # On the first attempt, prefer using the websocket snapshot that
            # actually triggered the order to avoid an extra HTTP round-trip
            # and reduce race with the book moving.
            if attempt_idx == 1 and price_data is not None:
                best_bid = price_data.get("best_bid")
                best_ask = price_data.get("best_ask")
                bid_levels = 0
                ask_levels = 0
                last_trade_timestamp = price_data.get("timestamp")
            else:
                order_book = await loop.run_in_executor(
                    self._live_io_executor,
                    lambda: self.polymarket_api.get_order_book(token_id),
                )
                best_bid, best_ask, bid_levels, ask_levels = self._extract_top_of_book(order_book)
                last_trade_timestamp = order_book.get("timestamp")

            now = datetime.datetime.now(datetime.timezone.utc)
            expiration_time_utc = self._as_utc(expiration_time) if expiration_time else None
            lag = None
            if last_trade_timestamp is not None:
                try:
                    lag_ms = (time.time() * 1000) - float(last_trade_timestamp)
                    lag = datetime.timedelta(milliseconds=lag_ms)
                except (TypeError, ValueError):
                    lag = None

            spread = None
            if best_ask is not None and best_bid is not None:
                spread = abs(best_ask - best_bid)

            cap_price = self._compute_market_price_cap(
                side=side,
                best_bid=best_bid,
                best_ask=best_ask,
                tick_size=tick_size,
                spread=spread,
                time_remaining=(expiration_time_utc - now) if expiration_time_utc else None,
                lag=lag,
                trigger_price=execution_price_snapshot,
                slippage_cents=(updown_parameters or {}).get("slippage_cents"),
            )

            attempt_diagnostic = {
                "attempt": attempt_idx,
                "token_id": token_id,
                "side": side,
                "order_size_usdc": order_size_usdc,
                "execution_price_snapshot": execution_price_snapshot,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "bid_levels": bid_levels,
                "ask_levels": ask_levels,
                "tick_size": tick_size,
                "cap_price": cap_price,
                "lag": lag,
                "market_slug": market_slug,
            }

            if cap_price is None:
                logger.info("Order %s execution attempt diagnostic: %s", order_id, attempt_diagnostic)
                logger.warning(
                    f"Order {order_id} immediate-liquidity miss (attempt {attempt_idx}/{max_attempts}): "
                    f"no opposing book side for {side}"
                )
                if not await self._gate_go(gate):
                    return self._dropped_result()
                if before_send_log is not None:
                    before_send_log()       # the decision line: nothing goes out, but the order was decided
                if attempt_idx < max_attempts:
                    await asyncio.sleep(self.RETRY_DELAY_SECONDS)
                    continue
                return {
                    "success": False,
                    "error": "No immediate opposing liquidity in order book at execution time",
                }

            timing_marks: Dict[str, float] = {}
            # One number per send: a row is sent again in a later event of its window (attempt is 1 each time), so
            # send, ack, no_fill and fill pair by send_seq.
            self._live_send_seq += 1
            send_seq = self._live_send_seq
            sent["send_seq"] = send_seq
            sent["cap_price"] = cap_price
            http_timings: Dict[str, Any] = {}
            observing_fills = getattr(self, "_latency_tracking_enabled", False) and user_id is not None
            stream_coverage = fill_latency_stream.coverage(user_id) if observing_fills else None
            job: Dict[str, Any] = {}        # "dropped": the gate said no, nothing was sent

            def _log_send() -> None:
                """The send line (and the diagnostic), written after the post began, with the time and the
                signal ages of the send moment: the gate's go, else the job's start."""
                if job.get("send_logged"):
                    return
                job["send_logged"] = True
                at_perf, at_us = job["submitted_perf"], job["submitted_us"]
                if gate is not None and gate.opened_perf is not None and gate.opened_perf > at_perf:
                    at_perf, at_us = gate.opened_perf, gate.opened_us
                if before_send_log is not None:
                    before_send_log()
                logger.info("Order %s execution attempt diagnostic: %s", order_id, attempt_diagnostic)
                order_event_log.emit(
                    "send", "live", ts_us=at_us, order_id=order_id, strat_id=strat_id, send_seq=send_seq,
                    token_id=token_id, side=side, market_slug=market_slug,
                    liquidity="taker", attempt=attempt_idx, cap_price=cap_price, size_usdc=order_size_usdc,
                    trigger_bid=best_bid, trigger_ask=best_ask, ages_ms=self._ages_at(price_data, at_perf),
                    gate_wait_ms=sent.get("gate_wait_ms"),
                )

            def _create_and_post_market_order() -> tuple[Any, float, float]:
                create_started = time.perf_counter()
                timing_marks["execution_before_create_market_order_at"] = create_started
                sent["executor_queue_ms"] = round((create_started - job["submitted_perf"]) * 1000, 3)
                # Legacy orders used an all-in spend cap. Canonical UpDown
                # budgets match backtesting: notional amount, with fees extra.
                order_obj = client.create_market_order(
                    asset_id=token_id,
                    side=side,
                    amount=order_size_usdc,
                    cap_price=cap_price,
                    max_spend=order_size_usdc if side == "BUY" and updown_parameters is None else None,
                    order_type="FAK",
                )
                create_finished = time.perf_counter()
                timing_marks["execution_after_create_market_order_at"] = create_finished
                create_elapsed = create_finished - create_started
                sent["create_ms"] = round(create_elapsed * 1000, 3)
                if gate is not None:
                    # Signed while the claim ran: post only on the go (the claim took the row, the stop passed).
                    if not gate.wait(self.SEND_GATE_TIMEOUT_S):
                        job["dropped"] = True
                        return _DROPPED, create_elapsed, 0.0
                    sent["gate_wait_ms"] = round((time.perf_counter() - create_finished) * 1000, 3)

                sent["signed"] = order_obj          # from here on the exchange may hold the order
                # The 'signed' line, before the post: a crash in the exchange hold still leaves the order's hash
                # in the log for the startup reconcile. A non-blocking queue put; the fast signer's hash is a
                # dict lookup.
                order_event_log.emit(
                    "signed", "live",
                    ts_us=gate.opened_us if gate is not None and gate.opened_us is not None else None,
                    order_id=order_id, strat_id=strat_id, send_seq=send_seq, token_id=token_id, side=side,
                    liquidity="taker", attempt=attempt_idx, cap_price=cap_price,
                    order_hash=self._sent_order_hash(client, sent),
                )
                post_started = time.perf_counter()
                timing_marks["execution_before_post_order_at"] = post_started
                sent["post_send_us"] = int(time.time() * 1e6)     # wall clock, to set against exchange stamps
                # The answer comes at once; the settlement hashes are looked up after the fill is saved.
                try:
                    if isinstance(client, TradingClient):
                        response = client.post_order(order_obj, http_timings=http_timings)
                    else:
                        response = client.post_order(order_obj)
                    sent["response_order_id"] = (response or {}).get("orderID")
                    sent["answer_success"] = bool((response or {}).get("success"))
                finally:
                    # Kept for the log of a refused post too (a killed FAK: the exchange's hold, then its answer).
                    post_finished = time.perf_counter()
                    timing_marks["execution_after_post_order_at"] = post_finished
                    sent["post_ms"] = round((post_finished - post_started) * 1000, 3)
                    sent["post_recv_us"] = int(time.time() * 1e6)
                    self._sent_order_hash(client, sent)  # after posting; also correlate a lost answer
                post_elapsed = post_finished - post_started
                sent["answered"] = True
                return response, create_elapsed, post_elapsed

            try:
                job["submitted_perf"] = time.perf_counter()
                job["submitted_us"] = time.time_ns() // 1000
                try:
                    response, create_elapsed, post_elapsed = await loop.run_in_executor(
                        self._live_executor,
                        _create_and_post_market_order,
                    )
                finally:
                    if not job.get("dropped"):      # a dropped order has no create or post marks: nothing went out
                        for key, timestamp in timing_marks.items():
                            self._set_timing(price_data, key, timestamp)
                    if "post_ms" in sent:
                        _log_send()
                        order_event_log.emit(
                            "post_timing", "live", order_id=order_id, strat_id=strat_id,
                            send_seq=send_seq, liquidity="taker", attempt=attempt_idx,
                            create_ms=sent.get("create_ms"), executor_queue_ms=sent.get("executor_queue_ms"),
                            post_ms=sent["post_ms"], post_send_us=sent.get("post_send_us"),
                            post_recv_us=sent.get("post_recv_us"), http_timings=http_timings,
                            fill_stream=stream_coverage,
                        )
                        clob_id = sent.get("response_order_id") or sent.get("hash")
                        if observing_fills and clob_id:
                            try:
                                fill_latency_stream.register_submission(
                                    user_id, clob_id, order_id=order_id, send_seq=send_seq, strat_id=strat_id,
                                    post_started_perf=timing_marks["execution_before_post_order_at"],
                                    upload_complete_perf=http_timings.get("upload_complete_at"),
                                    post_finished_perf=timing_marks["execution_after_post_order_at"],
                                )
                            except Exception:
                                logger.debug("Could not correlate passive fill timing", exc_info=True)
                if response is _DROPPED:
                    sent.clear()
                    return self._dropped_result()
                perf_probe.record_order(post_elapsed * 1000)
                order_event_log.emit(
                    "ack", "live", order_id=order_id, strat_id=strat_id, send_seq=send_seq, token_id=token_id,
                    liquidity="taker", attempt=attempt_idx,
                    create_ms=round(create_elapsed * 1000, 3), post_ms=round(post_elapsed * 1000, 3),
                    executor_queue_ms=sent.get("executor_queue_ms"),
                    post_send_us=sent.get("post_send_us"), post_recv_us=sent.get("post_recv_us"),
                    success=(response or {}).get("success"), status=(response or {}).get("status"),
                    clob_order_id=(response or {}).get("orderID"),
                    taking=(response or {}).get("takingAmount"), making=(response or {}).get("makingAmount"),
                    order_hash=sent.get("hash"), hash_match=self._check_order_hash(order_id, response, sent),
                )
                break
            except RequestRejectedError as post_error:
                if not sent.get("signed"):              # raised before any post: the row must be ours to write
                    if not await self._gate_go(gate):
                        sent.clear()
                        return self._dropped_result()
                    _log_send()
                if self._is_fak_no_match_error(post_error):
                    # The exchange held the order and killed it: log it like an ack, with the order's hash (the
                    # CLOB id a kill never answers), so the kill can be set against the exchange's book feed.
                    order_event_log.emit(
                        "ack", "live", order_id=order_id, strat_id=strat_id, send_seq=send_seq, token_id=token_id,
                        liquidity="taker", attempt=attempt_idx, create_ms=sent.get("create_ms"),
                        executor_queue_ms=sent.get("executor_queue_ms"),
                        post_ms=sent.get("post_ms"), post_send_us=sent.get("post_send_us"),
                        post_recv_us=sent.get("post_recv_us"), success=False, status="killed",
                        http_status=error_status(post_error), error=str(post_error)[:200],
                        order_hash=self._sent_order_hash(client, sent),
                    )
                    if attempt_idx < max_attempts:
                        continue
                elif self._is_tick_size_error(post_error) and not self._post_may_have_landed(post_error):
                    # The exchange refused the price for its tick (a 4xx: nothing was placed). The order is not
                    # sent again (its signal is old after the hold); the tick is read again in the background, so
                    # the next order of this token signs on the right grid.
                    logger.warning("Order %s: the exchange refused tick size %.6f for token %s; the tick is read "
                                   "again for the next order. Error: %s", order_id, tick_size, token_id, post_error)
                    self._spawn_background(self._refresh_tick_quietly(token_id, client))
                raise
            except Exception as create_error:
                local = not sent.get("signed")         # raised before any post: nothing was sent
                if local:
                    if not await self._gate_go(gate):
                        sent.clear()
                        return self._dropped_result()
                    _log_send()
                if self._is_tick_size_error(create_error) and not tick_size_refreshed:
                    logger.warning(
                        "Order %s saw stale tick size %.6f for token %s; refreshing from exchange and retrying once. Error: %s",
                        order_id,
                        tick_size,
                        token_id,
                        create_error,
                    )
                    order_event_log.emit(
                        "no_fill", "live", order_id=order_id, strat_id=strat_id, send_seq=send_seq,
                        token_id=token_id, liquidity="taker", attempt=attempt_idx, reason="tick_size_retry",
                        error=str(create_error)[:200])
                    tick_size = await self._get_tick_size(token_id, client, force_refresh=True)
                    tick_size_refreshed = True
                    if local:
                        # The SDK refused the price before the post: sign again at the fresh tick. This does not
                        # use up an attempt, so a one-shot order (fak_attempts 1) is still sent once.
                        attempt_idx -= 1
                    continue
                raise

        if not response:
            if not await self._gate_go(gate):
                return self._dropped_result()
            return {
                "success": False,
                "error": "Order execution failed",
            }

        return response

    async def _handle_successful_execution(
        self,
        order_id: str,
        order: Dict[str, Any],
        response: Dict[str, Any],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
        from_failed: bool = False,
    ) -> Dict[str, Any]:
        """Handle DB updates and optional active_orders update after a successful execution."""
        if not await self._finalize_filled_order(order_id, order, response, active_orders, from_failed=from_failed):
            return {"success": False, "error": "Fill could not be persisted"}

        order_id_clob = response.get("orderID") or response.get("order_id")
        trade_hash = (
            response.get("transactionsHashes")
            or response.get("transaction_hashes")
            or [None]
        )[0]
        shares = future_orders_service._normalize_clob_amount(
            response.get("takingAmount") or response.get("taking_amount"))
        spent = future_orders_service._normalize_clob_amount(
            response.get("makingAmount") or response.get("making_amount"))
        return {
            "success": True,
            "order_id_clob": order_id_clob,
            "trade_hash": trade_hash,
            "shares": None if shares is None else float(shares),
            "spent": None if spent is None else float(spent),
            "fee": float(response.get("feeUsdc") or 0.0),
        }

    async def _backfill_trade_hash(self, order_id: str, client: TradingClient, response: Dict[str, Any]) -> None:
        """Store the settlement hash of a saved live fill once its trades have one. The same reads as
        TradingClient.settlement_hashes (a hash counts once the trade is MINED; a FAILED trade gives none), but each
        read is one short job on the live-io threads with an asyncio sleep between, so no thread waits 30 s."""
        loop = asyncio.get_running_loop()
        try:
            hashes = [str(h) for h in response.get("transactionsHashes") or []]
            pending = [str(t) for t in dict.fromkeys(response.get("tradeIDs") or [])]
            deadline = time.monotonic() + self.SETTLEMENT_TIMEOUT_S
            while pending:
                for trade_id in list(pending):
                    rows = await loop.run_in_executor(self._live_io_executor, client.get_trades, {"id": trade_id})
                    for row in rows or []:
                        if str(row.get("id")) != trade_id:
                            continue
                        if row.get("status") == "FAILED":
                            pending.remove(trade_id)
                        elif row.get("transaction_hash"):
                            hashes.append(str(row["transaction_hash"]))
                            pending.remove(trade_id)
                        break
                if not pending or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(self.SETTLEMENT_POLL_S)
            trade_hash = (list(dict.fromkeys(hashes)) or [None])[0]
            if trade_hash is None:
                logger.warning("No settlement hash for order %s (trades %s)", order_id, response.get("tradeIDs"))
                return
            await loop.run_in_executor(self._live_io_executor, self.future_orders_service.set_trade_hash,
                                       order_id, trade_hash)
        except Exception as e:
            logger.warning("Could not store the settlement hash of order %s: %s", order_id, e)

    async def _handle_failed_execution(
        self,
        order_id: str,
        response: Optional[Dict[str, Any]],
        live: bool = False,
    ) -> Dict[str, Any]:
        """Handle DB updates and error formatting for failed executions."""
        loop = asyncio.get_event_loop()

        await loop.run_in_executor(
            self._live_io_executor if live else None,
            lambda: self.future_orders_service.update_future_order_status(
                order_id,
                "failed",
            ),
        )

        error_message = "Order execution failed"
        if response:
            error_message = response.get("errorMsg", error_message)

        return {"success": False, "error": error_message}

    async def execute_future_order(
        self,
        order_id: str,
        order_data: Optional[Dict[str, Any]] = None,
        price_data: Optional[Dict[str, Any]] = None,
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
    ) -> Dict[str, Any]:
        """Execute a future order by placing a market order via CLOB API.
        If active_orders is provided (e.g. monitor's index), trigger-price reduction
        is applied in memory so the caller can skip refresh_orders().
        """
        loop = asyncio.get_event_loop()
        if price_data is not None and isinstance(price_data.get("_timing"), dict):
            # One price update can trigger several orders, each with a shallow copy of it: give this order marks
            # of its own, so its execution marks never land on another order's line.
            price_data["_timing"] = dict(price_data["_timing"])
        self._mark_timing(price_data, "execution_started_at")

        order = await self._load_order(order_id, order_data)
        if not order:
            return {"success": False, "error": "Order not found"}

        if self._draining and order.get("live_trading") is not False:
            logger.warning("Order %s not executed: the worker is stopping", order_id)
            return {"success": False, "not_sent": True, "error": "worker is stopping: order not sent"}

        if order.get("live_trading") is not False and order.get("strat_id"):
            # A row not marked paper may be live: one DB round trip before the post.
            task = self._track_live_execution()
            try:
                return await self._execute_checked_live(order_id, order, price_data, active_orders, loop)
            finally:
                self._live_executions.discard(task)

        try:
            is_paper = await self._order_is_paper(order)
        except ValueError as exc:
            logger.error("Order %s not executed: %s", order_id, exc)
            return {"success": False, "error": str(exc)}
        self._mark_timing(price_data, "execution_mode_ready_at")
        self._log_decision(order_id, order, price_data, "paper" if is_paper else "live")
        stopped = await self._stop_loss_hit(order, "paper" if is_paper else "live")
        if stopped is not None:
            return self._stop_refusal(order, stopped)
        if is_paper:
            return await self._execute_paper_order(
                order_id,
                order,
                price_data,
                active_orders,
            )

        stake_size = self._safe_float(order.get("order_size_usdc"), 0.0)
        stake_key = await self._reserve_live_stake(order, stake_size)
        if stake_key is None:
            return self._stake_cap_refusal(order_id, order)
        result: Dict[str, Any] = {}
        task = self._track_live_execution()
        try:
            result = await self._execute_live_order(order_id, order, price_data, active_orders, loop,
                                                    stake=(stake_key, stake_size))
            return result
        finally:
            self._live_executions.discard(task)
            # A fill keeps what it spent; nothing sent or nothing matched gives the reservation back.
            self._settle_live_stake(stake_key, stake_size, self._stake_spent(result or {}, stake_size, price_data))

    def _log_decision(self, order_id: str, order: Dict[str, Any], price_data: Optional[Dict[str, Any]], mode: str,
                      at: Optional[Tuple[float, int]] = None) -> None:
        """The decision line. `at` is the (perf_counter, wall clock µs) of the moment the mode was known, for a
        line written later (after the post began)."""
        extra = {} if at is None else {"ts_us": at[1]}
        self._log_order_event(
            "decision",
            {**order, "id": order.get("id") or order_id},
            mode,
            size_usdc=order.get("order_size_usdc"),
            trigger_price=order.get("current_price_snapshot"),
            trigger_bid=(price_data or {}).get("best_bid"),
            trigger_ask=(price_data or {}).get("best_ask"),
            trigger_ts=(price_data or {}).get("timestamp"),
            ages_ms=timing_ages_ms(price_data) if at is None else self._ages_at(price_data, at[0]),
            **extra,
        )

    def _stake_cap_refusal(self, order_id: str, order: Dict[str, Any]) -> Dict[str, Any]:
        logger.warning("Order %s not sent: bot %s reached its daily live stake cap of %.2f USDC",
                       order_id, order.get("strat_id"), self.LIVE_DAILY_STAKE_CAP_USDC)
        self._log_order_event("no_fill", {**order, "id": order_id}, "live", liquidity="taker",
                              reason="daily_stake_cap")
        return {"success": False, "error": "daily live stake cap reached", "stake_cap": True}

    def _not_claimed(self, order_id: str, order: Dict[str, Any]) -> Dict[str, Any]:
        logger.warning("Live order %s not sent: the row is no longer open (status changed, expired, or the "
                       "bot left live trading)", order_id)
        self._log_order_event("no_fill", {**order, "id": order_id}, "live", liquidity="taker",
                              reason="not_claimed")
        return {"success": False, "not_sent": True, "error": "Live order is no longer eligible for execution"}

    async def _execute_checked_live(self, order_id, order, price_data, active_orders, loop) -> Dict[str, Any]:
        """A row not marked paper, with one DB round trip before the post.

        Under the bot's lock: the daily stake is reserved (in memory), the claim (claim_live_order_checked: the
        claim, the bot's mode and its stop-loss inputs in one statement) starts on one live thread, and the order is
        signed on another at the same time. The post starts only when the claim took the row and the stop check
        passed on the claim's data (with the stake of the bot's other orders in flight counted as lost); else the
        signed order is dropped, never sent. Far from the stop, the claim's thread gives the go itself; near it,
        the loop marks the positions at the bids first. A row that was not claimed reads the mode once, as
        before: a bot now paper takes the paper path, a live one gets its stop check and `not_claimed`."""
        strat_id = str(order["strat_id"])
        stake_size = self._safe_float(order.get("order_size_usdc"), 0.0)
        buy = str(order.get("side") or "BUY").upper() == "BUY"
        lock = self._bot_lock(strat_id)
        gate = _SendGate()
        verdict: Dict[str, Any] = {}
        await lock.acquire()
        try:
            stake_key = await self._reserve_live_stake(order, stake_size)
        except BaseException:
            lock.release()
            raise
        if stake_key is None:
            lock.release()
            return await self._live_not_sent(order_id, order, price_data, active_orders,
                                             lambda: self._stake_cap_refusal(order_id, order))
        stake = stake_size if buy else 0.0

        def claim_and_decide() -> Optional[Dict[str, Any]]:
            checked = self.future_orders_service.claim_live_order_checked(order_id, strat_id)
            # The claim's thread gives the go itself when the stop is surely not reached, so the post never waits
            # for the event loop (busy with the rest of the price update); a near or unsure case waits for it.
            if self._surely_clear(checked, strat_id, stake):
                verdict["decided_at"] = (time.perf_counter(), time.time_ns() // 1000)
                gate.open(True)
            return checked

        try:
            claim = loop.run_in_executor(self._live_executor, self._timed_claim(price_data, claim_and_decide))
        except BaseException:
            lock.release()
            self._settle_live_stake(stake_key, stake_size, 0.0)
            raise
        # From here the decision owns the lock: it gives it back with the gate's answer.
        gate.task = _eager_task(self._decide_live_send(order_id, order, claim, gate, verdict, lock, stake, price_data))
        self._live_seen_at = time.monotonic()
        decision_logged: Dict[str, bool] = {}

        def log_decision() -> None:
            if not decision_logged:
                decision_logged["done"] = True
                self._log_decision(order_id, order, price_data, "live", at=verdict.get("decided_at"))

        result: Dict[str, Any] = {}
        try:
            client = await self._get_authenticated_client(order.get("user_id"))
            self._mark_timing(price_data, "execution_auth_ready_at")
            if client:
                result = await self._send_live_order(
                    order_id, order, client, price_data, active_orders, loop, stake=(stake_key, stake_size),
                    gate=gate, before_send_log=log_decision)
            elif await self._gate_go(gate):
                log_decision()
                await loop.run_in_executor(self._live_io_executor,
                                           self.future_orders_service.update_future_order_status,
                                           order_id, "cancelled")
                result = {"success": False, "not_sent": True, "error": "User credentials not found or invalid"}
            if not gate.go or result.get("dropped"):
                # Wait for the decision first: after a gate timeout the claim can still take the row, and the
                # refusal must see that, to give the row back.
                await self._gate_go(gate)
                result = await self._live_refused(order_id, order, price_data, active_orders, verdict)
            return result
        finally:
            await self._gate_go(gate)               # the answer is in: its in-flight entry is set or not
            if not verdict.get("lock_released"):    # the decision never ran (cancelled before its start)
                verdict["lock_released"] = True
                gate.open(False)
                lock.release()
            # A fill keeps what it spent; nothing sent or nothing matched gives the reservation back (a path that
            # never had the go, the paper path of a bot that left live trading included, spent no live stake).
            spent = self._stake_spent(result or {}, stake_size, price_data) if gate.go else 0.0
            self._settle_live_stake(stake_key, stake_size, spent)
            if result.get("success"):
                await self._end_inflight_booked(strat_id, order_id)
            elif not result.get("unresolved"):
                self._end_inflight(strat_id, order_id)

    async def _decide_live_send(self, order_id, order, claim, gate: _SendGate, verdict: Dict[str, Any],
                                lock: asyncio.Lock, stake: float, price_data) -> bool:
        """Wait for the claim, check the stop loss on its data, and give the gate its go or drop. Holds the bot's
        lock (taken by the caller) until the answer, so the stop check and the in-flight stake of one bot never
        race. Never raises: a failed check is a drop."""
        strat_id = str(order["strat_id"])
        go = False
        try:
            try:
                checked = await claim
            except Exception as exc:
                verdict["claim_error"] = exc
                return False
            self._mark_timing(price_data, "execution_claimed_at")
            self._mark_timing(price_data, "execution_mode_ready_at")
            verdict.setdefault("decided_at", (time.perf_counter(), time.time_ns() // 1000))
            verdict["checked"] = checked
            if not checked or not checked.get("claimed"):
                return False
            verdict["claimed"] = True
            if gate.event.is_set() and gate.go:
                # The claim's thread gave the go (see _surely_clear): book the stake in flight before the lock
                # goes back, so the next order of this bot counts it.
                if stake > 0:
                    self._live_inflight.setdefault(strat_id, {})[str(order_id)] = stake
                go = True
                return True
            if checked.get("live_trading") is not True or not checked.get("is_active"):
                return False                # the claim's own check makes this impossible: drop, and look again
            stop_loss = checked.get("stop_loss")
            if stop_loss is not None and float(stop_loss) > 0:
                try:
                    pnl = self._stop_loss_pnl(checked, live=True)
                except _BookReadError as exc:
                    logger.warning("Stop loss check of bot %s: %s; order %s not sent", strat_id, exc, order_id)
                    verdict["stop_error"] = f"stop loss check failed: {exc}"
                    return False
                except Exception as exc:
                    logger.error("Stop loss check of bot %s failed; order %s not sent: %s", strat_id, order_id, exc,
                                 exc_info=True)
                    verdict["stop_error"] = f"stop loss check failed: {exc}"
                    return False
                inflight = self._inflight_stake(strat_id)
                if pnl["total"] <= -float(stop_loss) + 1e-9:
                    verdict["stop"] = pnl
                    return False
                if inflight > 0 and pnl["total"] - inflight <= -float(stop_loss) + 1e-9:
                    verdict["stop_inflight"] = (pnl, inflight)
                    return False
            if stake > 0:
                self._live_inflight.setdefault(strat_id, {})[str(order_id)] = stake
            go = True
            return True
        except Exception as exc:
            logger.error("Live send check of order %s failed: %s", order_id, exc, exc_info=True)
            verdict["stop_error"] = f"stop loss check failed: {exc}"
            return False
        finally:
            gate.open(go)
            if not verdict.get("lock_released"):
                verdict["lock_released"] = True
                lock.release()

    def _surely_clear(self, checked: Optional[Dict[str, Any]], strat_id: str, stake: float) -> bool:
        """In the claim's thread: True when the row is claimed for a live, active bot and its stop loss is surely
        not reached, with every open position counted at 0 (a mark at the bids only adds to it) and the stake of
        its other orders in flight counted as lost. Then the exact check on the loop (_decide_live_send) would
        pass too. False: the loop decides. Reads no book (the books belong to the loop)."""
        try:
            if (not checked or not checked.get("claimed") or checked.get("live_trading") is not True
                    or not checked.get("is_active")):
                return False
            stop_loss = checked.get("stop_loss")
            if stop_loss is None or float(stop_loss) <= 0:
                return True
            worst = (float(checked.get("strat_pnl") or 0.0)
                     - sum(float(position["cost"]) for position in checked.get("positions") or [])
                     - sum(list((self._live_inflight.get(strat_id) or {}).values())))
            return worst > -float(stop_loss) + 1e-9
        except Exception:
            return False

    async def _live_refused(self, order_id, order, price_data, active_orders, verdict) -> Dict[str, Any]:
        """The gate said no (or the signed order timed out): nothing was sent. Give a claimed row back, then
        refuse as the old path would have."""
        loop = asyncio.get_running_loop()
        checked = verdict.get("checked") or {}
        if verdict.get("claimed"):
            await self._release_claimed_order(order_id, live=True)
        if verdict.get("claim_error") is not None:
            logger.error("Live order %s not sent: the row could not be claimed: %s", order_id, verdict["claim_error"])
            return self._not_claimed(order_id, order)
        if not verdict.get("claimed") or checked.get("live_trading") is False or not checked.get("is_active"):
            if verdict.get("claimed") and checked.get("live_trading") is None:
                error = f"Trading mode unavailable for strategy {order.get('strat_id')}"
                logger.error("Order %s not executed: %s", order_id, error)
                return {"success": False, "error": error}
            return await self._live_not_sent(order_id, order, price_data, active_orders,
                                             lambda: self._not_claimed(order_id, order))
        self._log_decision(order_id, order, price_data, "live", at=verdict.get("decided_at"))
        if verdict.get("stop_error"):
            return self._stop_refusal(order, {"error": verdict["stop_error"]})
        if verdict.get("stop") is not None:
            try:
                cancelled = await self._stop_bot(order, self._live_io_executor)
            except Exception as exc:
                logger.error("Stop of bot %s failed: %s", order.get("strat_id"), exc, exc_info=True)
                cancelled = []
            numbers = self._log_stop_loss(order, "live", checked, verdict["stop"], cancelled)
            return self._stop_refusal(order, numbers)
        if verdict.get("stop_inflight") is not None:
            pnl, inflight = verdict["stop_inflight"]
            logger.warning("Order %s of bot %s not sent: total PnL %.2f less %.2f USDC in flight is at its stop "
                           "loss of %.2f USDC", order_id, order.get("strat_id"), pnl["total"], inflight,
                           float(checked["stop_loss"]))
            self._log_order_event("no_fill", {**order, "id": order_id}, "live", liquidity="taker",
                                  reason="stop_loss_inflight", stop_loss=float(checked["stop_loss"]),
                                  inflight_stake=round(inflight, 4), **self._stop_loss_numbers(checked, pnl))
            return {"success": False, "not_sent": True,
                    "error": "stop loss headroom held by orders in flight: order not sent"}
        return self._not_claimed(order_id, order)        # the go came too late for the signed order

    async def _live_not_sent(self, order_id, order, price_data, active_orders,
                             refuse: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        """The checked path sent nothing (the row was not claimed, or the stake cap): read the mode once, as the
        old path did. A bot now paper takes the paper path; a live bot gets its stop check, then `refuse()`."""
        try:
            is_paper = await self._order_is_paper(order)
        except ValueError as exc:
            logger.error("Order %s not executed: %s", order_id, exc)
            return {"success": False, "error": str(exc)}
        self._mark_timing(price_data, "execution_mode_ready_at")
        self._log_decision(order_id, order, price_data, "paper" if is_paper else "live")
        stopped = await self._stop_loss_hit(order, "paper" if is_paper else "live")
        if stopped is not None:
            return self._stop_refusal(order, stopped)
        if is_paper:
            return await self._execute_paper_order(order_id, order, price_data, active_orders)
        return refuse()

    async def _handle_unresolved_order(self, order_id, order, client, response, active_orders, loop,
                                       stake=None) -> Dict[str, Any]:
        """The exchange took the order but its result is not known yet: mark the row 'executing' with the CLOB
        order id (so nothing sends it again, and the expiry keeps the row) and read the order again in the
        background, which also settles the daily stake the order holds."""
        clob_id = response.get("orderID")
        self._log_order_event("unresolved", {**order, "id": order_id}, "live", liquidity="taker",
                              clob_order_id=clob_id, reason=response.get("errorMsg"))
        try:
            await self._live_write(lambda: self.future_orders_service.update_future_order_status(
                order_id, "executing", order_id_clob=clob_id), f"Unresolved mark of order {order_id}")
        except Exception as exc:
            # The row stays 'executing' (claimed) without the id: the check below still runs in this process.
            logger.error("Unresolved order %s (row %s): the CLOB id could not be stored: %s", clob_id, order_id, exc)
        if clob_id:
            self._spawn_background(
                self._reconcile_unresolved_order(order_id, order, client, clob_id, active_orders, stake=stake))
        return {"success": False, "unresolved": True, "order_id_clob": clob_id,
                "error": response.get("errorMsg") or "order result not known"}

    def _spawn_background(self, coro) -> asyncio.Task:
        """A background task that the shutdown awaits (SHUTDOWN_DRAIN_S)."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    @staticmethod
    def _answer_is_refusal(response: Optional[Dict[str, Any]]) -> bool:
        """A 200 answer that refused the order (a RejectedOrder: not enough balance, market not ready, ...): no
        order id, and not 'unmatched' (placed, but the delay failed) or unresolved. Nothing was spent."""
        response = response or {}
        return (response.get("success") is False and not response.get("orderID") and not response.get("unresolved")
                and response.get("code") != "unmatched")

    async def _hold_unbooked_fill(self, order_id, order, response, error, active_orders, stake) -> Dict[str, Any]:
        """A matched order whose fill write still raised after its tries. The order filled, so the row is never
        set to 'failed': it stays 'executing' with its CLOB id (the reconcile after a restart reads it), and the
        fill is booked again in the background. The stake and the in-flight entry stay until then."""
        clob_id = response.get("orderID")
        logger.error("Order %s (row %s) filled (taking %s, making %s) but the fill could not be saved: %s; the "
                     "row stays 'executing' and the fill is booked again", clob_id, order_id,
                     response.get("takingAmount"), response.get("makingAmount"), error)
        self._log_order_event("unbooked", {**order, "id": order_id}, "live", liquidity="taker",
                              clob_order_id=clob_id, taking=response.get("takingAmount"),
                              making=response.get("makingAmount"), error=str(error)[:500])
        try:
            await self._live_write(lambda: self.future_orders_service.update_future_order_status(
                order_id, "executing", order_id_clob=clob_id), f"Unbooked fill mark of order {order_id}")
        except Exception as exc:
            logger.error("Order %s (row %s): the CLOB id could not be stored either: %s", clob_id, order_id, exc)
        self._spawn_background(self._rebook_unbooked_fill(order_id, order, response, active_orders, stake))
        return {"success": False, "unresolved": True, "fill_unsaved": True, "order_id_clob": clob_id,
                "error": f"fill could not be saved: {error}"}

    async def _rebook_unbooked_fill(self, order_id, order, response, active_orders, stake) -> None:
        """Book a known fill again every UNBOOKED_FILL_RETRY_S for UNBOOKED_FILL_RETRY_FOR_S. The stake is the
        fill's notional either way (the order filled); the in-flight entry ends only when the fill is booked."""
        stake_key, reserved = stake or (None, 0.0)
        self._settle_live_stake(stake_key, reserved, self._safe_float(response.get("makingAmount"), reserved)
                                - self._safe_float(response.get("feeUsdc"), 0.0))
        deadline = time.monotonic() + self.UNBOOKED_FILL_RETRY_FOR_S
        while True:
            await asyncio.sleep(self.UNBOOKED_FILL_RETRY_S)
            try:
                booked = await self._handle_successful_execution(order_id, order, response,
                                                                 active_orders=active_orders)
            except Exception as exc:
                booked = {"success": False, "error": str(exc)}
            if booked.get("success"):
                await self._end_inflight_booked(order.get("strat_id"), order_id)
                logger.warning("Fill of order %s (row %s) saved on a later try", response.get("orderID"), order_id)
                return
            if time.monotonic() >= deadline:
                logger.error("Order %s (row %s) filled (taking %s, making %s) but the fill is still not saved "
                             "(%s): the row stays 'executing' for the reconcile after a restart; check it by hand",
                             response.get("orderID"), order_id, response.get("takingAmount"),
                             response.get("makingAmount"), booked.get("error"))
                return

    @staticmethod
    def _stake_spent(result: Dict[str, Any], reserved: float, price_data: Optional[Dict[str, Any]]) -> float:
        """The stake an order used: its fill's notional (the fee is not counted), 0 when nothing went out or
        nothing matched, else all of it (the order may have filled, for example when the fill could not be saved)."""
        if result.get("success"):
            spent = result.get("spent")
            return reserved if spent is None else max(0.0, float(spent) - float(result.get("fee") or 0.0))
        if result.get("unresolved"):
            return reserved                 # held until the background check settles it
        if result.get("no_match") or result.get("rejected") or result.get("not_sent"):
            return 0.0
        posted = "execution_before_create_market_order_at" in ((price_data or {}).get("_timing") or {})
        return reserved if posted or price_data is None else 0.0

    async def _execute_live_order(self, order_id, order, price_data, active_orders, loop,
                                  stake=None) -> Dict[str, Any]:
        # A row with no bot (no stop loss, no mode to read): the claim, then the send.
        # The row is 'executing' before anything else is written or sent: a second trigger, or the monitor after a
        # restart between the post and its result, never sends the same order again. A no-match puts it back to
        # 'started'.
        try:
            claimed = await loop.run_in_executor(
                self._live_executor, self._timed_claim(price_data, self.future_orders_service.claim_live_order, order_id))
            self._mark_timing(price_data, "execution_claimed_at")
        except Exception as exc:
            logger.error("Live order %s not sent: the row could not be claimed: %s", order_id, exc)
            claimed = False
        if not claimed:
            return self._not_claimed(order_id, order)

        client = await self._get_authenticated_client(order.get("user_id"))
        self._mark_timing(price_data, "execution_auth_ready_at")
        if not client:
            await loop.run_in_executor(
                self._live_io_executor,
                self.future_orders_service.update_future_order_status,
                order_id,
                "cancelled",
            )
            return {
                "success": False,
                "not_sent": True,
                "error": "User credentials not found or invalid",
            }
        return await self._send_live_order(order_id, order, client, price_data, active_orders, loop, stake=stake)

    async def _send_live_order(self, order_id, order, client, price_data, active_orders, loop, stake=None,
                               gate: Optional[_SendGate] = None,
                               before_send_log: Optional[Callable[[], None]] = None) -> Dict[str, Any]:
        """Sign and post the FAK of a claimed row (with `gate`: of a row whose claim still runs), and book its
        result."""
        sent: Dict[str, Any] = {}           # what reached the exchange, when the post raises
        try:
            token_id = order.get("token_id")
            side = str(order.get("side", "BUY")).upper()
            order_size_usdc = self._safe_float(order.get("order_size_usdc"), 0.0)
            execution_price_snapshot = self._safe_float(
                order.get("current_price_snapshot"),
                0.0,
            )

            response = await self._execute_market_order_with_retries(
                client=client,
                token_id=token_id,
                side=side,
                order_size_usdc=order_size_usdc,
                execution_price_snapshot=execution_price_snapshot,
                order_id=order_id,
                price_data=price_data,
                expiration_time=order.get("expires_at"),
                market_slug=order.get("market_slug"),
                updown_parameters=parse_snapshot(order.get("updown_parameters")),
                sent=sent,
                strat_id=order.get("strat_id"),
                user_id=order.get("user_id"),
                gate=gate,
                before_send_log=before_send_log,
            )
            if response.get("dropped"):
                return response
            if response.get("success") and str(response.get("status") or "").lower() == "delayed":
                response = await self._resolve_delayed_answer(client, order_id, str(token_id), response, side=side,
                                                              condition_id=order.get("condition_id"))
            elif response.get("success"):
                response = await self._price_matched_answer(client, str(token_id), order.get("condition_id"),
                                                            response, side)
            if response.get("unresolved"):
                return await self._handle_unresolved_order(order_id, order, client, response, active_orders, loop,
                                                           stake=stake)
            if response.get("code") == "unmatched":
                # Placed, but the delay failed: the answer has no order id, so the order is read back by its hash
                # (the read-back logs its result: no no_fill line for it).
                lost = await self._read_back_lost_order(
                    order_id, order, client, sent, "answer 'unmatched' (placed, but the delay failed)",
                    active_orders, loop, stake=stake)
                if lost:
                    return lost
                logger.error("Order %s for market %s: answer 'unmatched' (placed, but the delay failed); "
                             "the fill is unknown and the row is set to failed", order_id, order.get("market_slug"))

            self._log_order_event(
                "fill" if response.get("success") else "no_fill",
                {**order, "id": order_id},
                "live",
                liquidity="taker",
                taking=response.get("takingAmount"),
                making=response.get("makingAmount"),
                price=self._live_fill_price(side, response),
                fee=response.get("feeUsdc"),
                reason=None if response.get("success") else (response.get("error") or response.get("errorMsg")),
                send_seq=sent.get("send_seq"),
            )
            if response.get("success"):
                try:
                    result = await self._handle_successful_execution(
                        order_id, order, {**response, "liquidity": "taker"}, active_orders=active_orders
                    )
                except Exception as exc:
                    # The order filled: never 'failed'. The row stays 'executing' with its CLOB id.
                    return await self._hold_unbooked_fill(order_id, order, {**response, "liquidity": "taker"},
                                                          exc, active_orders, stake)
                if result.get("success") and not result.get("trade_hash") and response.get("tradeIDs"):
                    self._spawn_background(self._backfill_trade_hash(order_id, client, response))
                return result

            if self._answer_is_no_match(response):
                # Same as the raised no-match below: the row goes back to 'started', as a paper release does.
                logger.warning("Order %s for market %s matched nothing: %s",
                               order_id, order.get("market_slug"), response.get("errorMsg"))
                await self._release_claimed_order(order_id, live=True)
                return {"success": False, "no_match": True,
                        "error": f"FAK order matched nothing: {response.get('errorMsg')}"}
            failed = await self._handle_failed_execution(order_id, response, live=True)
            if self._answer_is_refusal(response):
                failed["rejected"] = True           # the exchange refused it: nothing spent
            return failed

        except RequestRejectedError as e:
            if not await self._gate_go(gate):        # raised before the go: the row may not be ours to write
                return self._dropped_result()
            pause = self._venue_pause(e)
            if pause is not None:
                # A taker signal is stale after the pause, so the order is not sent again.
                reason, retry_after = pause
                logger.warning("Order %s refused by a venue pause (%s, retry after %.0fs): %s",
                               order_id, reason, retry_after, e)
                self._log_order_event("no_fill", {**order, "id": order_id}, "live", liquidity="taker",
                                      reason=f"venue_pause:{reason}", send_seq=sent.get("send_seq"))
                await loop.run_in_executor(
                    self._live_io_executor,
                    lambda: self.future_orders_service.update_future_order_status(order_id, "failed"),
                )
                return {"success": False, "rejected": True,
                        "error": f"venue pause ({reason}), retry after {retry_after:.0f}s"}
            if self._is_fak_no_match_error(e):
                logger.warning(
                    "Order %s for market %s found no immediate matching liquidity at submission time: %s",
                    order_id,
                    order.get("market_slug"),
                    e,
                )
                # Every live order ends in this file with a fill or a no_fill line, the kill as the 200 answer.
                # The line carries the stream's book at the answer (book_bid, book_ask): with the cap, how far the
                # ask had moved past the limit when the kill came back.
                cap = sent.get("cap_price")
                ask = self._book_top(order.get("token_id")).get("book_ask")
                self._log_order_event("no_fill", {**order, "id": order_id}, "live", liquidity="taker",
                                      reason="killed", http_status=error_status(e), error=str(e)[:500],
                                      order_hash=sent.get("hash"), send_seq=sent.get("send_seq"), cap_price=cap,
                                      ask_over_cap_c=(None if cap is None or ask is None
                                                      else round((float(ask) - float(cap)) * 100, 2)))
                await self._release_claimed_order(order_id, live=True)
                return {
                    "success": False,
                    "no_match": True,
                    "error": (
                        "FAK market order found no immediate matching liquidity at submission time "
                        "(book moved between trigger and post)."
                        f"Market slug: {order.get('market_slug')}"
                    ),
                }
            return await self._live_post_error(order_id, order, client, sent, e, active_orders, loop, stake)
        except Exception as e:
            if not await self._gate_go(gate):
                return self._dropped_result()
            return await self._live_post_error(order_id, order, client, sent, e, active_orders, loop, stake)

    async def _live_post_error(self, order_id, order, client, sent, error, active_orders, loop,
                               stake=None) -> Dict[str, Any]:
        """An error on the live path (not a venue pause or a no-match). Before any post, nothing was sent: the
        row fails and the stake goes back (`not_sent`). A post the exchange surely refused (a 4xx, a rate limit, a
        connection that never opened) fails and gives the stake back (`rejected`). A post that may have landed (a
        timeout, a 5xx) is read back by its order hash; without the hash it fails and keeps the stake, as does an
        error after the answer (the order may have filled)."""
        logger.error(f"Error executing order {order_id}: {error}", exc_info=True)
        in_flight = bool(sent.get("signed")) and not sent.get("answered")
        self._log_order_event("error", {**order, "id": order_id}, "live", liquidity="taker",
                              error_type=type(error).__name__, error=str(error)[:500],
                              http_status=error_status(error), signed=bool(sent.get("signed")),
                              answered=bool(sent.get("answered")), order_hash=sent.get("hash"),
                              send_seq=sent.get("send_seq"))
        if sent.get("answered") and sent.get("answer_success") and sent.get("response_order_id"):
            # The exchange took the order (an answer with its id): the error came after, so the order may have
            # filled. Never 'failed': the row is unresolved under its CLOB id, and the check books the result.
            return await self._handle_unresolved_order(
                order_id, order, client,
                {"orderID": sent["response_order_id"],
                 "errorMsg": f"error after the answer ({type(error).__name__}: {error})"},
                active_orders, loop, stake=stake)
        landed = in_flight and self._post_may_have_landed(error)
        if landed:
            lost = await self._read_back_lost_order(
                order_id, order, client, sent, f"post failed with no answer ({type(error).__name__}: {error})",
                active_orders, loop, stake=stake)
            if lost:
                return lost
        await loop.run_in_executor(
            self._live_io_executor,
            lambda: self.future_orders_service.update_future_order_status(
                order_id,
                "failed",
            ),
        )
        flag = ({"not_sent": True} if not sent.get("signed") else
                {"rejected": True} if in_flight and not landed else {})
        return {"success": False, "error": str(error), **flag}
    
    async def execute_future_orders_parallel(self, order_ids: List[str]) -> List[Dict[str, Any]]:
        """Execute multiple future orders in parallel.
        
        Args:
            order_ids: List of future order IDs to execute
            
        Returns:
            List of execution result dictionaries
        """

        async def _bounded_execute(oid: str) -> Dict[str, Any]:
            async with self._execution_semaphore:
                return await self.execute_future_order(oid)

        tasks = [_bounded_execute(order_id) for order_id in order_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Convert exceptions to error results
        execution_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                execution_results.append({
                    "success": False,
                    "error": str(result),
                    "order_id": order_ids[i]
                })
            else:
                result["order_id"] = order_ids[i]
                execution_results.append(result)
        
        return execution_results

    # ------------------------------------------------------------------
    # Resting (post-only) limit orders, for strategies that make rather than take.
    # The strategy decides prices and timing; this service places, cancels and reads
    # the orders (paper or live per the bot's toggle) and books the fills on the row.
    # ------------------------------------------------------------------

    RESTING_ORDER_EXPIRY_GRACE_SECONDS = 75
    RESTING_ORDER_MIN_EXPIRY_S = 190
    # A 425 (matching engine restart) on a resting order: wait at most this long, this many times.
    RESTING_RESTART_RETRIES = 2
    RESTING_RESTART_MAX_WAIT_S = 2.0

    # Paper resting bids (from 2026-11-13, research/twin-calibration): with the cancels-ahead model, a level drop at
    # the bid's price that the prints do not explain moves the bid up by PAPER_CANCEL_SHARE x the drop x ahead / level.
    # The model is per order: only a caller that asks for it (place_resting_order(paper_cancels_ahead=True); today the
    # paper touchprobe windows) gets it. Other paper bots keep prints only. The share is fit on 2,972 live ETH 5m touch
    # bids at 20c to 80c (fit half: 0.9 gives 50 fills against 52 live; check half: 49 against 45); it is not checked
    # on other coins or price bands.
    PAPER_CANCELS_AHEAD = False         # the default for an order that does not say
    PAPER_CANCEL_SHARE = 0.9
    # From 2026-11-15 a paper bid joins behind this share of the shown size at its price (the shared fill model,
    # research/common/fill_model.py: fit on the live lab maker bids, research/fill-calibration).
    PAPER_AHEAD_FRACTION = fill_model.QUEUE_SHARE["crypto"]

    def set_order_books(self, order_books) -> None:
        """Share the market stream's books so paper orders join the real queue, and see each book change (the
        cancels ahead of a paper bid that uses that model)."""
        self._order_books = order_books
        self._paper_resting = PaperRestingOrders(order_books, on_event=self._log_paper_resting_event,
                                                 cancels_ahead=self.PAPER_CANCELS_AHEAD,
                                                 ahead_fraction=self.PAPER_AHEAD_FRACTION,
                                                 cancel_share=self.PAPER_CANCEL_SHARE)
        if hasattr(order_books, "on_change"):
            order_books.on_change = self._paper_resting.refresh_levels

    def _book_top(self, token_id: Any) -> Dict[str, Any]:
        """Best bid and ask of a token from the stream's book, for the order event log."""
        if self._order_books is None or token_id is None:
            return {}
        try:
            bid, ask = self._order_books.top(str(token_id))
        except Exception:
            return {}
        return {"book_bid": bid, "book_ask": ask}

    def _log_order_event(self, event: str, order: Dict[str, Any], mode: str, **fields: Any) -> None:
        """One order event-log line with the order's identity and the current top of book; never raises."""
        try:
            token_id = order.get("token_id")
            row = {
                "order_id": order.get("id"),
                "strat_id": order.get("strat_id"),
                "market_slug": order.get("market_slug"),
                "token_id": token_id,
                "side": order.get("side"),
                **self._book_top(token_id),
            }
            row.update({k: (None if isinstance(v, float) and math.isinf(v) else v) for k, v in fields.items()})
            if mode == "paper":
                row.setdefault("fm", fill_model.VERSION)     # the twin version marker (frozen per test window)
            order_event_log.emit(event, mode, **row)
            if event in ("fill", "matched"):
                self._schedule_markouts(row, mode)
        except Exception as exc:
            logger.debug("Order event %s not logged: %s", event, exc)

    MARKOUT_HORIZONS_S = (1, 5, 30, 60)

    def _schedule_markouts(self, row: Dict[str, Any], mode: str) -> None:
        """After a fill, log the book mid 1, 5, 30 and 60 s later (markouts: does the price run away from our fill?)."""
        price = self._safe_float(row.get("price"), None)
        if not price or row.get("token_id") is None:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._log_markouts(row, mode, price))
        except RuntimeError:  # no running loop (a synchronous caller): no markouts
            return
        self._markout_tasks.add(task)
        task.add_done_callback(self._markout_tasks.discard)

    async def _log_markouts(self, row: Dict[str, Any], mode: str, price: float) -> None:
        sign = -1.0 if str(row.get("side") or "BUY").upper() == "SELL" else 1.0
        start = time.monotonic()
        for horizon in self.MARKOUT_HORIZONS_S:
            await asyncio.sleep(max(0.0, start + horizon - time.monotonic()))
            try:
                top = self._book_top(row.get("token_id"))
                bid, ask = top.get("book_bid"), top.get("book_ask")
                mid = (bid + ask) / 2 if bid is not None and ask is not None and math.isfinite(bid + ask) else None
                order_event_log.emit(
                    "markout", mode, order_id=row.get("order_id"), key=row.get("key"), strat_id=row.get("strat_id"),
                    market_slug=row.get("market_slug"), token_id=row.get("token_id"), side=row.get("side"),
                    liquidity=row.get("liquidity"), horizon_s=horizon, fill_price=price,
                    book_bid=bid, book_ask=ask, mid=mid,
                    markout_c=None if mid is None else round(sign * (mid - price) * 100, 3),
                )
            except Exception as exc:
                logger.debug("Markout not logged: %s", exc)

    def _live_fill_price(self, side: str, response: Dict[str, Any]) -> Optional[float]:
        """Average price of a live taker fill, without the fee as paper logs it; else USDC over shares (a BUY
        makes USDC and takes shares)."""
        if self._safe_float(response.get("fillPrice"), 0.0) > 0:
            return float(response["fillPrice"])
        usdc, shares = response.get("makingAmount"), response.get("takingAmount")
        if side == "SELL":
            usdc, shares = shares, usdc
        usdc, shares = self._safe_float(usdc, 0.0), self._safe_float(shares, 0.0)
        return usdc / shares if usdc > 0 and shares > 0 else None

    def _log_paper_resting_event(self, event: str, key: str, order: Any, **fields: Any) -> None:
        """Queue and fill steps of a paper resting bid (callback of PaperRestingOrders)."""
        key = str(key)
        if event == "fill":
            self._resting_first_fill_at.setdefault(key, datetime.datetime.now(datetime.timezone.utc))
        order_id = key[len("paper-"):key.rfind("-")] if key.count("-") >= 2 else None
        self._log_order_event(
            event,
            {"id": order_id, "token_id": order.token_id, "side": "BUY"},
            "paper",
            key=key,
            price=order.price,
            size=order.size,
            filled=order.filled,
            queue_ahead=order.queue_ahead,
            **fields,
        )

    def record_market_trade(self, trade: Dict[str, Any]) -> None:
        """Market-stream trade callback: advance paper resting orders."""
        self._paper_resting.on_trade(trade)

    @staticmethod
    def _is_paper_resting_key(key: str) -> bool:
        return str(key).startswith("paper-")

    # --- fast risk gate (in memory, refreshed in the background) -------------------------------------------------

    @staticmethod
    def wall_us(perf: Optional[float] = None) -> int:
        """Wall clock µs now, or of a perf_counter mark `perf` (the decision timing lines)."""
        now_us = time.time_ns() // 1000
        if perf is None:
            return now_us
        return now_us - int(round((time.perf_counter() - float(perf)) * 1e6))

    def warm_gate(self, order: Dict[str, Any]) -> None:
        """Start a background read of the bot's mode row and stop-loss view when the copy is older than
        GATE_REFRESH_S (one read per bot at a time). Never waits."""
        strat_id = order.get("strat_id")
        if not strat_id:
            return
        entry = self._gate.setdefault(str(strat_id), {"at": float("-inf"), "mode": None, "view": None, "busy": False})
        if entry["busy"] or time.monotonic() - entry["at"] < self.GATE_REFRESH_S:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        entry["busy"] = True
        paper_row = order.get("live_trading") is False

        def read() -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
            mode = None if paper_row else database_service.execute_query(
                "SELECT live_trading, is_active FROM strategy_instance WHERE strat_instance_id = %s",
                (strat_id,), fetch_one=True)
            return mode, self.future_orders_service.stop_loss_view(str(strat_id))

        async def run() -> None:
            asked = time.monotonic()
            try:
                mode, view = await loop.run_in_executor(self._gate_executor, read)
                entry.update(at=asked, mode=mode, view=view)
                if mode is not None and mode.get("live_trading") is not None:
                    if not mode.get("is_active") or mode.get("live_trading") is False:
                        self._sweep_paused_bot(str(strat_id), "paused" if not mode.get("is_active") else "paper")
                    else:
                        self._paused_swept.discard(str(strat_id))
            except Exception as exc:
                logger.warning("Risk gate read of bot %s failed: %s", strat_id, exc)
            finally:
                entry["busy"] = False

        self._spawn_background(run())

    def _fast_gate(self, order: Dict[str, Any], stake: Optional[Dict[str, Any]]) -> Optional[bool]:
        """The pause and stop checks of place_resting_order on the copy in memory: True (paper) or False (live) when
        the order may go; None when the normal path must decide (no fresh copy, or a check that would refuse)."""
        strat_id = order.get("strat_id")
        if not strat_id:
            return None
        entry = self._gate.get(str(strat_id))
        if entry is None or time.monotonic() - entry["at"] > self.GATE_MAX_AGE_S:
            return None
        if order.get("live_trading") is False:
            is_paper = True
        else:
            mode = entry["mode"]
            if not mode or mode.get("live_trading") is None:
                return None
            if mode.get("live_trading") is False:
                is_paper = True
            elif not mode.get("is_active"):
                return None                     # paused: the normal path refuses and logs it
            else:
                is_paper = False
        view = entry["view"]
        if not view:
            return is_paper
        if not view.get("is_active"):
            return None
        if view.get("stop_loss") is None or float(view["stop_loss"]) <= 0:
            return is_paper
        try:
            pnl = self._stop_loss_pnl(view, live=not is_paper)
        except Exception:
            return None
        limit = -float(view["stop_loss"]) + 1e-9
        if pnl["total"] <= limit:
            return None                         # at the stop: the normal path stops the bot
        if stake is not None and pnl["total"] - self._stake_in_flight(str(strat_id), stake) <= limit:
            return None
        return is_paper

    async def place_resting_order(
        self,
        order: Dict[str, Any],
        price: float,
        shares: float,
        exact_price: bool = False,
        paper_cancels_ahead: bool = False,
        expires_s: Optional[float] = None,
        stake_in_flight: bool = False,
        fast_gate: bool = False,
        timing: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Rest a post-only BUY for `shares` at `price` on the order's token; return its id or None.
        `paper_cancels_ahead`: a paper bid also moves up on cancels ahead (PAPER_CANCEL_SHARE); live ignores it.
        `expires_s` (epoch s): the live GTD expiration is set from this time, not from the row's end (a rule that
        stops quoting long before the end: the bid of a dead worker must not rest until then).
        `stake_in_flight`: the stop check also counts the worst loss of this bid and of the bot's other staked bids
        not booked yet (paper and live alike, so a twin keeps the live bot's rule).

        Live, the price is rounded down to the market's tick. With `exact_price` a price that is not on the tick is
        refused instead (a sub-cent bid must not drop to the back of the whole-cent queue). Paper has no tick.
        `fast_gate`: the pause and stop checks read the copy in memory (`_fast_gate`; no DB read before the send) when
        it is fresh and passes; else the normal reads decide. `timing` (a dict): a live post writes its send start,
        send end (signed order handed to the HTTP post) and ack wall-clock µs into it."""
        token_id = str(order.get("token_id"))
        self._resting_refusals.pop(str(order.get("id")), None)
        stake = None
        if stake_in_flight:
            stake = {"market": order.get("condition_id") or order.get("market_slug") or token_id, "token": token_id,
                     "price": float(price), "shares": float(shares)}
        gated = None
        if fast_gate:
            gated = self._fast_gate(order, stake)
            self.warm_gate(order)
        if gated is not None:
            is_paper = gated
        else:
            try:
                is_paper = await self._order_is_paper(order)
            except ValueError as exc:
                logger.error("Resting order for %s not placed: %s", order.get("id"), exc)
                return None
            stopped = await self._stop_loss_hit(order, "paper" if is_paper else "live", stake=stake)
            if stopped is not None:
                if stopped.get("stake"):
                    self._resting_refusals[str(order.get("id"))] = "stake"
                logger.warning("Resting order for %s not placed: %s", order.get("id"),
                               self._stop_refusal(order, stopped)["error"])
                return None
        if is_paper:
            if self._paper_resting.crosses(token_id, price):
                # Post-only, as live: a bid at or above the best ask when it would rest is refused by the exchange.
                self._log_order_event("ack", order, "paper", price=float(price), size=shares, success=False,
                                      reason="post-only: crosses book", liquidity="maker")
                logger.info("Paper resting order for %s at %.3f refused: crosses the book", order.get("id"), price)
                return None
            self._paper_resting_seq += 1
            key = f"paper-{order.get('id')}-{self._paper_resting_seq}"
            placed = self._paper_resting.place(key, token_id, price, shares,
                                               cancels_ahead=True if paper_cancels_ahead else None)
            self._log_order_event(
                "place", order, "paper", key=key, price=placed.price, size=placed.size,
                queue_ahead=placed.queue_ahead, liquidity="maker",
            )
            logger.info(
                "Paper resting order %s token=%s price=%.3f shares=%.2f queue_ahead=%s",
                key, token_id, price, shares, placed.queue_ahead,
            )
            if stake_in_flight:
                self._note_stake(order, key, price, shares)
            return key

        if self._draining:
            logger.warning("Resting order for %s not placed: the worker is stopping", order.get("id"))
            return None
        # The shutdown waits for this post (drain), so a bid that lands while the worker stops is in its cancel sweep.
        # Not the caller's task: that is the strategy loop, which runs on until the monitor stops.
        in_flight = asyncio.get_running_loop().create_future()
        self._resting_posts.add(in_flight)
        try:
            return await self._place_live_resting(order, token_id, price, shares, exact_price, expires_s,
                                                  stake_in_flight, timing)
        finally:
            self._resting_posts.discard(in_flight)
            if not in_flight.done():
                in_flight.set_result(None)

    async def _place_live_resting(self, order: Dict[str, Any], token_id: str, price: float, shares: float,
                                  exact_price: bool, expires_s: Optional[float],
                                  stake_in_flight: bool, timing: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """The live part of place_resting_order (the post-only BUY on the exchange)."""
        client = await self._get_authenticated_client(order.get("user_id"))
        if not client:
            logger.warning("Resting order for %s skipped: no authenticated client", order.get("id"))
            return None
        tick_size = await self._get_tick_size(token_id, client)
        if Decimal(str(price)) % Decimal(str(tick_size)) != 0:
            # Tick size shrinks to 0.001 near the edges of the range; the cached one may predate that.
            tick_size = await self._get_tick_size(token_id, client, force_refresh=True)
        tick = Decimal(str(tick_size))
        limit = float((Decimal(str(price)) / tick).to_integral_value(rounding=ROUND_DOWN) * tick)
        if exact_price and abs(limit - float(price)) > 1e-9:
            self._log_order_event("ack", order, "live", price=float(price), success=False,
                                  reason=f"price not on tick {tick_size}", liquidity="maker")
            logger.warning("Resting order for %s at %.3f refused: not on the market tick %s", order.get("id"), price,
                           tick_size)
            return None
        # GTD so the exchange drops the order shortly after the market ends (or after `expires_s`) even if this
        # worker dies.
        expires_at = order.get("expires_at")
        if expires_s is not None:
            expiration = int(math.ceil(float(expires_s))) + self.RESTING_ORDER_EXPIRY_GRACE_SECONDS
        else:
            expiration = (
                int(self._as_utc(expires_at).timestamp()) + self.RESTING_ORDER_EXPIRY_GRACE_SECONDS
                if expires_at
                else 0
            )

        if expiration:
            # The SDK refuses a GTD expiration less than 180 s ahead; the order is cancelled at the end anyway.
            expiration = max(expiration, int(time.time()) + self.RESTING_ORDER_MIN_EXPIRY_S)

        posted: Dict[str, Any] = {}         # "hash": the order hash, worked out before the post
        marks: Dict[str, float] = {}        # perf_counter marks: thread start, signed (the post_ms split)
        http: Dict[str, Any] = {}           # the libcurl timings of the POST (native sender only)

        def _post() -> Dict[str, Any]:
            marks["thread"] = time.perf_counter()
            if not hasattr(client, "sign_post_only_buy"):
                return client.place_post_only_buy(asset_id=token_id, price=limit, size=shares, expiration=expiration)
            signed = client.sign_post_only_buy(asset_id=token_id, price=limit, size=shares, expiration=expiration)
            try:
                posted["hash"] = client.order_hash(signed)
            except Exception as exc:
                posted["hash"] = None
                logger.warning("Resting order for %s: order hash could not be worked out: %s", order.get("id"), exc)
            posted["signed"] = True             # from here on the exchange may hold the order
            marks["signed"] = time.perf_counter()
            return client.post_order(signed, http_timings=http)

        def _split(done: float) -> Dict[str, Any]:
            """post_ms in parts: the wait for a post thread, the sign, the HTTP post and answer."""
            out: Dict[str, Any] = {}
            if "thread" in marks:
                out["queue_ms"] = round((marks["thread"] - marks.get("submit", started)) * 1000, 3)
                if "signed" in marks:
                    out["sign_ms"] = round((marks["signed"] - marks["thread"]) * 1000, 3)
                    out["http_ms"] = round((done - marks["signed"]) * 1000, 3)
            for name in ("new_connections", "connection_setup_ms", "upload_to_response_headers_ms"):
                if http.get(name) is not None:
                    out[name] = http[name]
            return out

        def log_send() -> None:
            """The send line, written after the post left for its thread (book-keeping after the send)."""
            depth = None
            if self._order_books is not None:
                try:
                    depth = self._order_books.bid_depth(token_id, limit)
                except Exception:
                    depth = None
            self._log_order_event(
                "send", order, "live", price=limit, size=shares, queue_ahead=depth, liquidity="maker",
            )

        def stamp_done() -> None:
            if timing is not None:
                if "signed" in marks:
                    timing["send_end_us"] = self.wall_us(marks["signed"])
                timing["ack_us"] = self.wall_us()

        started = time.perf_counter()
        if timing is not None:
            timing["send_start_us"] = self.wall_us(started)
        response = None
        for attempt in range(self.RESTING_RESTART_RETRIES + 1):
            try:
                marks.clear()
                http.clear()
                marks["submit"] = time.perf_counter()
                sent = asyncio.get_event_loop().run_in_executor(self._resting_post_executor, _post)
                if attempt == 0:
                    log_send()
                response = await sent
                break
            except Exception as e:
                pause = self._venue_pause(e)
                # Post-only orders pass post-only mode; only an engine restart (425) is worth a short wait.
                if pause is not None and pause[0] == "engine_restart" and attempt < self.RESTING_RESTART_RETRIES:
                    await asyncio.sleep(min(pause[1], self.RESTING_RESTART_MAX_WAIT_S))
                    continue
                reason = f"venue_pause:{pause[0]}" if pause is not None else str(e)
                stamp_done()
                self._log_order_event("ack", order, "live", price=limit, success=False, reason=reason,
                                      post_ms=round((time.perf_counter() - started) * 1000, 3), liquidity="maker",
                                      order_hash=posted.get("hash"))
                if posted.get("signed") and posted.get("hash") and self._post_may_have_landed(e):
                    return await self._read_back_lost_resting(order, client, posted["hash"], limit, shares,
                                                              expiration, e)
                logger.warning("Resting order for %s at %.3f rejected: %s", order.get("id"), limit, e)
                return None
        done = time.perf_counter()
        stamp_done()
        perf_probe.record_order((done - started) * 1000)
        key = (response or {}).get("orderID")
        self._log_order_event(
            "ack", order, "live", key=key, price=limit, size=shares, liquidity="maker",
            post_ms=round((done - started) * 1000, 3), **_split(done),
            success=(response or {}).get("success"), status=(response or {}).get("status"),
        )
        logger.info(
            "Live resting order %s for %s price=%.3f shares=%.2f in %.0fms: %s",
            key, order.get("id"), limit, shares, (time.perf_counter() - started) * 1000, response,
        )
        if not key or (response or {}).get("success") is False:
            return None
        fill_latency_stream.note_resting(order.get("user_id"), str(key), started)
        self._track_live_resting(order, key, expiration)
        if stake_in_flight:
            self._note_stake(order, key, limit, shares)
        await self._cancel_if_swept(order, key)
        return key

    async def _cancel_if_swept(self, order: Dict[str, Any], key: str) -> None:
        """A live bid that landed after the shutdown cancel sweep took its list (the drain timed out): cancel it now,
        so it does not rest without an owner."""
        if not self._resting_swept:
            return
        logger.warning("Resting order %s for %s landed after the shutdown sweep: cancelled", key, order.get("id"))
        try:
            await self.cancel_resting_order(order, key)
        except Exception as exc:
            logger.error("Shutdown: cancel of late live resting bid %s failed: %s", key, exc)

    def _track_live_resting(self, order: Dict[str, Any], key: str, expiration: Optional[int]) -> None:
        """Keep a live resting bid for the stop of its bot, and store its CLOB id on the row (in the background), so
        the stop does not cancel the row and its fill can still be booked."""
        now = time.time()
        for bids in list(self._live_resting.values()):      # the exchange took a GTD bid off after its expiration
            for old, (_, ends) in list(bids.items()):
                if ends and ends < now:
                    bids.pop(old, None)
        for strat_id in [k for k, bids in self._live_resting.items() if not bids]:
            self._live_resting.pop(strat_id, None)
        strat_id = str(order.get("strat_id") or "")
        self._live_resting.setdefault(strat_id, {})[str(key)] = (order, float(expiration or 0))
        if order.get("id"):
            self._spawn_background(self._mark_resting_placement(str(order["id"]), str(key)))
        if strat_id in self._paused_swept:
            # The bot was stopped or paused while this post was on its way: the sweep did not see it. Cancel it now.
            logger.warning("Resting order %s of stopped bot %s landed after its cancel sweep: cancelled", key, strat_id)
            self._spawn_background(self._cancel_bids_of_stopped_bot(strat_id, {str(key): order}, reason="late"))

    async def _mark_resting_placement(self, row_id: str, key: str) -> None:
        try:
            await self._live_write(lambda: self.future_orders_service.mark_resting_placement(row_id, key),
                                   f"Resting placement mark of row {row_id}")
        except Exception as exc:
            logger.error("Resting bid %s of row %s: its CLOB id could not be stored on the row: %s", key, row_id, exc)

    async def _read_back_lost_resting(self, order, client, order_hash: str, limit: float, shares: float,
                                      expiration: Optional[int], error: Exception) -> str:
        """A resting post whose answer is lost (a timeout, a 5xx, a dropped connection): the exchange may hold the
        bid. Read its order by its hash. Either way the hash is returned as the key, so the strategy tracks the bid,
        keeps the side blocked and cancels it; when the read does not find the order, it is cancelled at once."""
        loop = asyncio.get_running_loop()
        record: Dict[str, Any] = {}
        for attempt in range(self.RESTING_READ_BACK_TRIES):
            if attempt:
                await asyncio.sleep(self.RESTING_READ_BACK_POLL_S)
            try:
                record = await loop.run_in_executor(self._live_io_executor, client.get_order, order_hash) or {}
            except Exception as exc:
                logger.warning("Resting order %s: read-back failed: %s", order_hash, exc)
                record = {}
            if isinstance(record, dict) and record.get("size_matched") is not None:
                break
        found = isinstance(record, dict) and record.get("size_matched") is not None
        logger.warning("Resting order for %s at %.3f: post failed with no answer (%s: %s); the order %s as %s",
                       order.get("id"), limit, type(error).__name__, error,
                       "exists" if found else "is not found yet and is cancelled", order_hash)
        self._log_order_event("ack", order, "live", key=order_hash, price=limit, size=shares, liquidity="maker",
                              success=found, status=(record or {}).get("status") if found else "unknown",
                              reason="read_back", order_hash=order_hash)
        self._track_live_resting(order, order_hash, expiration)
        if found:
            matched = self._safe_float(record.get("size_matched"), 0.0)
            self._live_read_ok[order_hash] = True
            if matched > 0:
                self._live_matched[order_hash] = matched
                self._resting_first_fill_at.setdefault(order_hash, datetime.datetime.now(datetime.timezone.utc))
            await self._cancel_if_swept(order, order_hash)
        else:
            await self.cancel_resting_order(order, order_hash)
        return order_hash

    async def resting_order_matched(self, order: Dict[str, Any], key: str) -> float:
        """Shares matched so far on a resting order."""
        if self._is_paper_resting_key(key):
            return self._paper_resting.matched(key)
        client = await self._get_authenticated_client(order.get("user_id"))
        if not client:
            self._live_read_ok[key] = False
            return self._live_matched.get(key, 0.0)      # unknown now: keep the last matched size seen, never 0
        try:
            response = await asyncio.get_event_loop().run_in_executor(
                self._live_io_executor, lambda: client.get_order(key))
        except Exception as e:
            logger.warning("Could not read resting order %s: %s", key, e)
            self._live_read_ok[key] = False
            return self._live_matched.get(key, 0.0)
        # Only an order record counts as a read: an empty answer (record not visible yet) says nothing of the fill.
        self._live_read_ok[key] = isinstance(response, dict) and response.get("size_matched") is not None
        if self._live_read_ok[key]:
            self._live_order_status[key] = str(response.get("status") or "").upper()
        # Matched shares only grow: an older read (sent before a newer one came back) never lowers them.
        matched = max(self._safe_float((response or {}).get("size_matched"), 0.0), self._live_matched.get(key, 0.0))
        if matched != self._live_matched.get(key, 0.0):
            self._live_matched[key] = matched
            if matched > 0:
                self._resting_first_fill_at.setdefault(key, datetime.datetime.now(datetime.timezone.utc))
            self._log_order_event("matched", order, "live", key=key, filled=matched,
                                  price=self._safe_float((response or {}).get("price"), None),
                                  liquidity="maker")
        return matched

    async def cancel_resting_order(self, order: Dict[str, Any], key: str) -> float:
        """Cancel a resting order and return the shares it matched before the cancel.

        Live: the cancel runs on its own threads (CANCEL_THREADS). `cancel_ms` counts from this call (queue time
        included); `cancel_queue_ms` is the wait for a thread and `cancel_http_ms` the request alone."""
        if self._is_paper_resting_key(key):
            filled = self._paper_resting.cancel(key)
            self._log_order_event("cancel", order, "paper", key=key, filled=filled, liquidity="maker")
            self._stake_off_book(order, key, filled)
            return filled
        if self._live_cancel_status.get(key) == "canceled":
            if self._ws_final.get(key):
                return self._live_matched.get(key, 0.0)     # the stream gave the final matched size
            return await self.resting_order_matched(order, key)     # off the book already (the stop cancelled it)
        requested = time.perf_counter()
        client = await self._get_authenticated_client(order.get("user_id"))
        if not client:
            self._live_cancel_status[key] = "no_client"
            self._log_order_event("cancel", order, "live", key=key, liquidity="maker", status="no_client")
            return await self.resting_order_matched(order, key)
        timing: Dict[str, Any] = {}

        def _cancel() -> Any:
            # Wall-clock µs around the request, to set against the exchange's book feed (cancels are not held).
            started = time.perf_counter()
            timing["send_us"] = int(time.time() * 1e6)
            try:
                return client.cancel_order(key)
            finally:
                self._cancel_times(timing, requested, started)

        status, error = None, None
        try:
            response = await asyncio.get_running_loop().run_in_executor(self._cancel_executor, _cancel)
        except Exception as e:
            status, error = "error", str(e)[:200]
            logger.warning("Cancel of resting order %s failed: %s", key, e)
        else:
            try:
                status = self._cancel_status(response, key)
            except Exception:
                status = "unknown"
        return await self._settle_cancel(order, key, status, error, timing)

    @staticmethod
    def _cancel_times(timing: Dict[str, Any], requested: float, started: float) -> None:
        done = time.perf_counter()
        timing["cancel_queue_ms"] = round((started - requested) * 1000, 3)
        timing["cancel_http_ms"] = round((done - started) * 1000, 3)
        timing["cancel_ms"] = round((done - requested) * 1000, 3)
        timing["recv_us"] = int(time.time() * 1e6)

    async def _settle_cancel(self, order: Dict[str, Any], key: str, status: Optional[str], error: Optional[str],
                             timing: Dict[str, Any], **fields: Any) -> float:
        """Book the answer of a live cancel (single or batch): its status, the cancel line, the final matched size
        (from the user WebSocket when it confirms the order off the book, else the REST order record). A status that
        is already 'canceled' is never lowered (a second cancel of a gone bid answers not_canceled)."""
        if self._live_cancel_status.get(key) == "canceled" and status != "canceled":
            fields["earlier"] = "canceled"
            status = "canceled"
        self._live_cancel_status[key] = status
        if status == "canceled":
            bids = self._live_resting.get(str(order.get("strat_id") or ""))
            if bids is not None:
                bids.pop(str(key), None)
        self._log_order_event("cancel", order, "live", key=key, liquidity="maker", status=status, error=error,
                              cancel_send_us=timing.get("send_us"), cancel_recv_us=timing.get("recv_us"),
                              cancel_ms=timing.get("cancel_ms"), cancel_queue_ms=timing.get("cancel_queue_ms"),
                              cancel_http_ms=timing.get("cancel_http_ms"), **fields)
        matched = await self._ws_cancel_final(order, key) if status == "canceled" else None
        if matched is None:
            matched = await self.resting_order_matched(order, key)
            if status != "canceled" and self._order_off_book(key):
                # The cancel was not confirmed (not_canceled, unknown, an error) but the order record reads as off
                # the book (canceled, expired, fully matched): the bid no longer rests, so its side and its stake are
                # free.
                status = self._live_cancel_status[key] = "canceled"
                bids = self._live_resting.get(str(order.get("strat_id") or ""))
                if bids is not None:
                    bids.pop(str(key), None)
                self._log_order_event("cancel_gone", order, "live", key=key, liquidity="maker",
                                      order_status=self._live_order_status.get(key), filled=matched)
        if status == "canceled":
            self._stake_off_book(order, key, matched)
        return matched

    async def _ws_cancel_final(self, order: Dict[str, Any], key: str) -> Optional[float]:
        """The final matched size of a cancelled live bid from the user WebSocket (fill_latency_stream), or None when
        the stream cannot say it for sure (a gap, no PONG for 30 s, a FAILED or a missing trade, no event in
        WS_CANCEL_CONFIRM_S): then the REST read decides and the strategy waits LIVE_VERIFY_S as before."""
        self._ws_final.pop(key, None)
        asked = time.perf_counter()
        try:
            matched, why = await fill_latency_stream.wait_resting_final(order.get("user_id"), key,
                                                                        self.WS_CANCEL_CONFIRM_S)
        except Exception as exc:
            matched, why = None, f"error:{type(exc).__name__}"
        known = self._live_matched.get(key, 0.0)
        if matched is not None and matched < known - 1e-9:
            matched, why = None, "below_rest"       # a REST read saw more: the stream missed a fill
        self._log_order_event("cancel_confirm", order, "live", key=key, liquidity="maker",
                              source="ws" if matched is not None else "rest", reason=why, filled=matched,
                              wait_ms=round((time.perf_counter() - asked) * 1000, 3))
        if matched is None:
            return None
        self._ws_final[key] = True
        self._live_read_ok[key] = True
        self._live_order_status[key] = "CANCELED"
        if matched > known + 1e-9:
            self._live_matched[key] = matched
            self._resting_first_fill_at.setdefault(key, datetime.datetime.now(datetime.timezone.utc))
            self._log_order_event("matched", order, "live", key=key, filled=matched, liquidity="maker",
                                  source="ws")
        return matched

    def final_matched(self, key: str) -> float:
        """The matched shares the cancel confirm settled on (the WS final size, or the last REST read)."""
        return self._live_matched.get(str(key), 0.0)

    def cancel_final(self, key: str) -> bool:
        """True when the last cancel of this live bid is confirmed off the book WITH its final matched size (user
        WebSocket): the side is free at once, no LIVE_VERIFY_S read. Paper: always."""
        return self._is_paper_resting_key(key) or bool(self._ws_final.get(str(key)))

    CANCEL_BATCH_MAX = TradingClient.CANCEL_BATCH_MAX

    async def cancel_bids_batch(self, bids: Dict[str, Dict[str, Any]], reason: str = "stop") -> Dict[str, Any]:
        """Cancel live bids in ONE request per account (DELETE /orders, CANCEL_BATCH_MAX ids at most), on the cancel
        threads. Each id is then booked as a single cancel (_settle_cancel: status, final matched size). On an error
        of the batch request, or a client without it, each bid is cancelled on its own. Paper keys cancel at once.
        Returns {key: status}."""
        loop = asyncio.get_running_loop()
        by_user: Dict[Any, List[str]] = {}
        out: Dict[str, Any] = {}
        for key, bid_order in bids.items():
            key = str(key)
            if self._is_paper_resting_key(key) or self._live_cancel_status.get(key) == "canceled":
                await self.cancel_resting_order(bid_order, key)
                out[key] = "canceled"
                continue
            by_user.setdefault(bid_order.get("user_id"), []).append(key)

        async def singles(keys: List[str]) -> None:
            results = await asyncio.gather(*(self.cancel_resting_order(bids[k], k) for k in keys),
                                           return_exceptions=True)
            for k, result in zip(keys, results):
                if isinstance(result, BaseException):
                    logger.warning("Cancel of live bid %s failed: %r", k, result)
                out[k] = self._live_cancel_status.get(k)

        for user_id, keys in by_user.items():
            requested = time.perf_counter()
            client = await self._get_authenticated_client(user_id)
            if not client or not hasattr(client, "cancel_orders"):
                await singles(keys)
                continue
            for i in range(0, len(keys), self.CANCEL_BATCH_MAX):
                chunk = keys[i:i + self.CANCEL_BATCH_MAX]
                timing: Dict[str, Any] = {}

                def _cancel(chunk=chunk, timing=timing, requested=requested) -> Any:
                    started = time.perf_counter()
                    timing["send_us"] = int(time.time() * 1e6)
                    try:
                        return client.cancel_orders(chunk)
                    finally:
                        self._cancel_times(timing, requested, started)

                try:
                    response = await loop.run_in_executor(self._cancel_executor, _cancel)
                except Exception as exc:
                    logger.warning("Batch cancel of %d live bids (%s) failed: %s; single cancels follow",
                                   len(chunk), reason, exc)
                    await singles(chunk)
                    continue

                def status_of(k: str) -> str:
                    try:
                        return self._cancel_status(response, k)
                    except Exception:
                        return "unknown"

                results = await asyncio.gather(
                    *(self._settle_cancel(bids[k], k, status_of(k), None, timing, batch_size=len(chunk),
                                          batch_reason=reason) for k in chunk), return_exceptions=True)
                for k, result in zip(chunk, results):
                    if isinstance(result, BaseException):
                        logger.warning("Batch cancel of live bid %s: booking failed: %r", k, result)
                    out[k] = self._live_cancel_status.get(k)
        return out

    def _sweep_paused_bot(self, strat_id: str, why: str) -> None:
        """A live bot that the risk gate sees paused (is_active 0) or switched to paper: cancel its live bids once
        per pause (one batch request per account), so no bid of a stopped bot rests."""
        strat_id = str(strat_id)
        if strat_id in self._paused_swept:
            return
        bids = {key: bid_order for key, (bid_order, _) in list((self._live_resting.get(strat_id) or {}).items())}
        if not bids:
            return
        self._paused_swept.add(strat_id)
        logger.warning("Bot %s is %s: its %d live resting bids are cancelled", strat_id, why, len(bids))
        self._spawn_background(self._cancel_bids_of_stopped_bot(strat_id, bids, reason=why))

    def _order_off_book(self, key: str) -> bool:
        """True when the last order record read of a live resting order shows it off the book."""
        status = self._live_order_status.get(key, "")
        return status in self.FINAL_ORDER_STATUSES or status.startswith("CANCEL") or status == "EXPIRED"

    def resting_refusal(self, order_id: Any) -> Optional[str]:
        """Why the last resting post of this row was refused before the exchange ("stake"), else None."""
        return self._resting_refusals.get(str(order_id))

    async def read_resting_order(self, order: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
        """The exchange's record of a live resting order: {"price", "size", "matched", "status"}, or None when the
        read failed or found no record. Matched shares only grow, as resting_order_matched."""
        client = await self._get_authenticated_client(order.get("user_id"))
        if not client:
            return None
        try:
            record = await asyncio.get_event_loop().run_in_executor(
                self._live_io_executor, lambda: client.get_order(key))
        except Exception as exc:
            logger.warning("Could not read resting order %s: %s", key, exc)
            return None
        if not isinstance(record, dict) or record.get("size_matched") is None:
            return None
        matched = max(self._safe_float(record.get("size_matched"), 0.0), self._live_matched.get(key, 0.0))
        self._live_read_ok[key] = True
        if matched > 0 and matched != self._live_matched.get(key, 0.0):
            self._live_matched[key] = matched
            self._resting_first_fill_at.setdefault(key, datetime.datetime.now(datetime.timezone.utc))
        return {"price": self._safe_float(record.get("price"), None),
                "size": self._safe_float(record.get("original_size"), None),
                "matched": matched, "status": str(record.get("status") or "")}

    def first_fill_s(self, key: str) -> Optional[float]:
        """Epoch s of the first fill seen on a resting order: the print that filled a paper bid; for a live bid the
        poll that first read a match (the match is up to the poll interval earlier)."""
        at = self._resting_first_fill_at.get(str(key))
        return None if at is None else at.timestamp()

    def matched_read_ok(self, key: str) -> bool:
        """True when the last fill read of this resting order succeeded (always for paper)."""
        return self._is_paper_resting_key(key) or self._live_read_ok.get(key, False)

    def cancel_confirmed(self, key: str) -> bool:
        """True when the last cancel of this resting order is known to have taken it off the book (paper: always).
        A live cancel that failed, or whose answer did not name the order as canceled, may have left it resting."""
        if self._is_paper_resting_key(key):
            return True
        return self._live_cancel_status.get(key) == "canceled"

    @staticmethod
    def _cancel_status(response: Any, key: str) -> str:
        """'canceled' or 'not_canceled' from the CLOB's cancel answer ({"canceled": [...], "not_canceled": {...}})."""
        if not isinstance(response, dict):
            response = getattr(response, "__dict__", None) or {}
        if key in (response.get("canceled") or []):
            return "canceled"
        if key in (response.get("not_canceled") or {}):
            return "not_canceled"
        return "unknown"

    async def record_resting_fills(
        self,
        order_id: str,
        order: Dict[str, Any],
        fills: List[Tuple[str, float, float]],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
    ) -> bool:
        """Book (order key, shares, price) fills on the future order as one filled row."""
        fills = [(key, shares, price) for key, shares, price in fills if shares > 0]
        if not fills:
            return False
        shares = sum(s for _, s, _ in fills)
        cost = sum(s * p for _, s, p in fills)
        fill_price = cost / shares
        paper_fills = [(s, p) for key, s, p in fills if self._is_paper_resting_key(key)]
        observed = [self._resting_first_fill_at[key] for key, _, _ in fills if key in self._resting_first_fill_at]
        # A row aggregates all positive placements; an unknown earlier placement
        # makes the row's first execution time unknown.
        first_fill_at = min(observed) if len(observed) == len(fills) else None
        fill_time_source = (
            "paper_fill" if paper_fills else "live_match_observed"
        ) if first_fill_at is not None else "booking"
        rebate = None
        if paper_fills:
            # Live rebates arrive as a daily payout; paper credits them on the fill.
            rate, exponent = self._paper_fee_info(order.get("token_id"), order.get("condition_id"))
            rebate = sum(
                s * self.PAPER_MAKER_REBATE_SHARE * rate * (p * (1 - p)) ** exponent
                for s, p in paper_fills
            )
            logger.info("Paper maker rebate for order %s: %.4f", order_id, rebate)
            cost -= rebate
            # Paper fills are saved only on a claimed ('executing') order.
            claimed = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self.future_orders_service.claim_paper_order(order_id, require_unexpired=False),
            )
            if not claimed:
                logger.warning("Paper resting fill for order %s skipped: order not claimable", order_id)
                return False
        booking = self._handle_successful_execution(
            order_id,
            order,
            {
                "orderID": fills[0][0],
                "takingAmount": f"{shares:.6f}",
                "makingAmount": f"{cost:.6f}",
                "fillPrice": fill_price,
                # Paper fills store 0 for the column that does not apply; live fills store NULL (unknown).
                "feeUsdc": None if rebate is None else 0.0,
                "rebateUsdc": rebate,
                "liquidity": "maker",
                "fillObservedAt": first_fill_at,
                "fillTimeSource": fill_time_source,
            },
            active_orders=active_orders,
        )
        try:
            result = await booking
        except Exception as exc:
            # The live write was tried LIVE_WRITE_TRIES times. The row stays open with its CLOB id.
            logger.error("Resting fills %s of row %s (%.6f shares, %.6f USDC) could not be saved: %s; check them "
                         "by hand", [key for key, _, _ in fills], order_id, shares, cost, exc, exc_info=True)
            return False
        if result.get("success"):
            stakes = self._resting_stake.get(str(order.get("strat_id") or ""))
            for key, _, _ in fills:
                self._resting_first_fill_at.pop(key, None)
                if stakes is not None:
                    stakes.pop(str(key), None)
        return bool(result.get("success"))


# Singleton instance
order_execution_service = OrderExecutionService()
