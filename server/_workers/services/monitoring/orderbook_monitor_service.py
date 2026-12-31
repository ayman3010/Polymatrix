"""Order book monitor service for checking trigger conditions on future orders."""

from __future__ import annotations
import asyncio
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set
from _core.database_service import database_service
from _workers.services.common.order_utils import OrderUtils
from _workers.services.execution.order_event_log import order_event_log
from _workers.services.monitoring.perf_probe import perf_probe
from _workers.services.monitoring.order_controller import OrderController
from _workers.services.monitoring.price_update_file_log import PriceUpdateFileLog, format_csv_row
from _workers.services.streams.polymarket_data_stream_service import PolymarketDataStreamService
from _services.future_orders_service import future_orders_service
from _services.updown_parameters import parse_snapshot

logger = logging.getLogger(__name__)


# A row that may have reached the exchange: a CLOB id (a sent order, or a live resting bid), or a row of a
# bot that is not paper in 'executing' (claimed before its post: its id comes only with the answer) or
# 'failed' (an error after the answer: the order may have filled). The expiry never deletes such a row.
_MAY_BE_SENT_SQL = """
    (
        (order_id IS NOT NULL AND order_id NOT LIKE 'paper-%')
        OR (polymarket_order_id IS NOT NULL AND polymarket_order_id NOT LIKE 'paper-%')
        OR (
            status IN ('executing', 'failed')
            AND NOT EXISTS (
                SELECT 1 FROM strategy_instance AS si
                WHERE si.strat_instance_id = future_orders.strat_id
                  AND si.live_trading = FALSE
            )
        )
    )"""


class OrderBookMonitorService:
    """Service for monitoring order books and checking trigger conditions for future orders."""
    TRIGGER_PRICE_EPSILON = 1e-6
    EXPIRATION_BUFFER_SECONDS = 0
    CLOCK_INTERVAL_SECONDS = 0.1
    # STRATEGY_CLOCK_ON_EVENTS=1: a crypto price or book update starts the next clock turn at once
    # (no more often than STRATEGY_CLOCK_MIN_GAP_MS), so makers react without waiting for the 100 ms turn.
    CLOCK_ON_EVENTS_ENV = "STRATEGY_CLOCK_ON_EVENTS"
    CLOCK_MIN_GAP_ENV = "STRATEGY_CLOCK_MIN_GAP_MS"
    # Book-triggered orders run on their own tasks from a bounded queue, never inside the market-data consumer: a slow
    # order (the exchange hold, a REST read) must not hold the book updates of the other markets. A trigger that finds
    # the queue full is dropped (its reservation released, logged): the order stays in the index and the next book
    # update of its market triggers it again with the newer price.
    EXECUTION_QUEUE_MAX = 64
    EXECUTION_WORKERS = 8
    # A queued trigger older than this when its worker takes it is dropped (released): it would send on an old book.
    EXECUTION_MAX_WAIT_S = 0.25
    def __init__(self, websocket_service: Optional[PolymarketDataStreamService] = None):
        """Initialize the order book monitor service.
        
        Args:
            websocket_service: Optional WebSocket service instance. If not provided, creates a new one.
        """
        self.websocket_service = websocket_service or PolymarketDataStreamService()
        self.websocket_service.set_price_update_callback(self._on_price_update)
        self.strategy_manager = OrderController(self)
        
        self.active_orders: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}  # condition_id -> token_id -> list of orders
        self._loaded_orders_count = 0
        # Loaded rows waiting to be marked as started (id -> (row, price snapshot)), written in one statement off
        # the event loop: at a window open, one write per row on the loop held it for 30-110 ms.
        self._start_queue: Dict[str, tuple] = {}
        self._starting: Set[str] = set()
        self._start_task: Optional[asyncio.Task] = None
        self._orders_in_flight: Set[str] = set()
        self._v2_initial_reservations: Set[tuple[str, str]] = set()
        # The bounded execution queue of book-triggered orders and its workers (started on the first trigger).
        self._exec_queue: Optional[asyncio.Queue] = None
        self._exec_workers: List[asyncio.Task] = []
        self.exec_dropped = 0
        # Callback signature: (order_id, order_data, price_data)
        self.order_execution_callback: Optional[Callable[[str, Dict[str, Any], Dict[str, Any]], None]] = None
        self.subscription_warmup_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None
        self._subscription_warmup_done = False
        # Called with the condition ids of newly subscribed markets (e.g. to prefetch fees).
        self.market_prefetch_callback: Optional[Callable[[Set[str]], None]] = None
        # Called with (condition id, user id) of live orders in newly subscribed markets, to warm the order path.
        self.live_order_warmup_callback: Optional[Callable[[Set[tuple]], None]] = None
        self.is_running = False
        self._refresh_task: Optional[asyncio.Task] = None
        self._refresh_interval = 60  # Refresh active orders every 60 seconds
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Default to repository root for easier discovery on VPS; allow override via env var.
        _repo_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        )
        self._price_file_log = PriceUpdateFileLog(
            path=os.getenv(
                "PRICE_UPDATES_LOG_PATH",
                os.path.join(_repo_root, "price_updates.csv"),
            ),
            retention=timedelta(
                days=float(os.getenv("PRICE_UPDATES_LOG_RETENTION_DAYS", "7"))
            ),
            prune_interval_s=float(os.getenv("PRICE_UPDATES_LOG_PRUNE_INTERVAL_S", "3600")),
        )
        self._price_log_queue: Optional[asyncio.Queue[str]] = None
        self._price_log_task: Optional[asyncio.Task] = None
        self.crypto_features_by_symbol: Dict[str, Dict[str, Any]] = {}
        # Places, cancels and books resting limit orders for strategies that make (set by the worker).
        self.resting_order_executor: Optional[Any] = None
        # Awaited once at start with active_orders: reads again the live rows whose result the DB does not know
        # (set by the worker; the checks run in the background).
        self.startup_reconcile_callback: Optional[Callable[[Dict[str, Any]], Any]] = None
        self._clock_task: Optional[asyncio.Task] = None
        self._clock_on_events = os.getenv(self.CLOCK_ON_EVENTS_ENV, "").strip().lower() in ("1", "true", "yes")
        self._clock_min_gap_s = max(float(os.getenv(self.CLOCK_MIN_GAP_ENV, "20")), 0.0) / 1000.0
        # Set while a wake is pending (cleared at each turn start); None unless STRATEGY_CLOCK_ON_EVENTS=1.
        self._clock_wake: Optional[asyncio.Event] = None
        self._clock_waiter: Optional[asyncio.Future] = None     # the clock's wait between turns, when waiting
        self._clock_timed_out = False

    def set_order_execution_callback(self, callback: Callable[[str, Dict[str, Any], Dict[str, Any]], None]):
        """Set callback function to be called when an order should be executed.
        
        Args:
            callback: Function that takes (order_id, order_data) as arguments.
                     Can be async or sync - will be handled appropriately.
        """
        self.order_execution_callback = callback

    def set_subscription_warmup_callback(self, callback: Callable[[str, Dict[str, Any]], None]) -> None:
        """Set callback to warm caches when the first token gets subscribed."""
        self.subscription_warmup_callback = callback

    def update_crypto_features(self, symbol: str, snapshot: Dict[str, Any]) -> None:
        """Store the latest model-facing crypto features for one symbol."""
        normalized_symbol = str(symbol).lower()
        self.crypto_features_by_symbol[normalized_symbol] = dict(snapshot)

    async def update_crypto_price(self, update: Dict[str, Any]) -> None:
        """Forward one normalized RTDS crypto price update to the strategies."""
        self.websocket_service.drain()  # strategies may act on this price: give them the latest books
        self.strategy_manager.record_crypto_price(update)
        self._wake_clock()

    def _wake_clock(self) -> None:
        """Start the next strategy clock turn now (only with STRATEGY_CLOCK_ON_EVENTS=1)."""
        if self._clock_wake is not None:
            self._clock_wake.set()
            waiter = self._clock_waiter
            if waiter is not None and not waiter.done():
                waiter.set_result(None)

    def _clock_timeout(self, waiter: asyncio.Future) -> None:
        self._clock_timed_out = True
        if not waiter.done():
            waiter.set_result(None)

    async def _clock_woken(self) -> bool:
        """Wait for a wake or CLOCK_INTERVAL_SECONDS: True when woken, False on the timeout.

        The same as `wait_for(self._clock_wake.wait(), CLOCK_INTERVAL_SECONDS)` (used as is before 3.12), with one
        future and one timer: no wait when a wake is pending, the clock resumes in the loop pass after the
        wake or the timeout, and a timeout that fires before it resumes wins (wait_for's cancel does too)."""
        if sys.version_info < (3, 12):
            # There wait_for runs the wait in its own task: a pending wake still costs a loop pass, and a timeout
            # two more. The turns keep that schedule.
            try:
                await asyncio.wait_for(self._clock_wake.wait(), timeout=self.CLOCK_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                return False
            return True
        if self._clock_wake.is_set():
            return True
        loop = asyncio.get_running_loop()
        waiter = self._clock_waiter = loop.create_future()
        self._clock_timed_out = False
        timer = loop.call_later(self.CLOCK_INTERVAL_SECONDS, self._clock_timeout, waiter)
        try:
            await waiter
        finally:
            timer.cancel()
            self._clock_waiter = None
        return not self._clock_timed_out

    def _cancel_future_orders_not_in_range(self, order_ids: List[str]):
        """Cancel all future orders that are outside their price bounds."""
        try:
            # Always delete expired orders, optionally also delete specific order IDs
            conditions = ["expires_at < CURRENT_TIMESTAMP AND status IN ('pending', 'loaded', 'started')"]
            params = []
            
            if order_ids:
                placeholders = ','.join(['%s'] * len(order_ids))
                conditions.append(f"id IN ({placeholders})")
                params.extend(order_ids)
            
            query = f"""
                DELETE FROM future_orders
                WHERE {' OR '.join(conditions)}
            """
            database_service.execute_query(query, params=tuple(params) if params else None)
        except Exception as e:
            logger.error(f"Error deleting future orders for order ids {order_ids}: {e}")
            return False
        return True

    def _mark_orders_as_loaded(self, order_ids: List[str]) -> List[str]:
        """Mark pending orders as loaded and return rows actually updated."""
        if not order_ids:
            return []

        placeholders = ",".join(["%s"] * len(order_ids))
        query = f"""
            UPDATE future_orders
            SET status = 'loaded', updated_at = CURRENT_TIMESTAMP
            WHERE id IN ({placeholders})
              AND status = 'pending'
            RETURNING id
        """
        try:
            rows = database_service.execute_query(
                query,
                params=tuple(order_ids),
                fetch_all=True,
            )
            return [row["id"] for row in rows or [] if row.get("id")]
        except Exception as e:
            logger.error(f"Error marking future orders as loaded: {e}")
            return []

    def _mark_order_as_started(self, order_id: str, current_price: float) -> bool:
        """Mark one loaded order as started once its monitoring window opens."""
        if not order_id:
            return False

        query = """
            UPDATE future_orders
            SET status = 'started',
                updated_at = CURRENT_TIMESTAMP,
                current_price_snapshot = %s
            WHERE id = %s
              AND status = 'loaded'
            RETURNING id
        """
        try:
            row = database_service.execute_query(
                query,
                params=(current_price, order_id),
                fetch_one=True,
            )
            return bool(row and row.get("id"))
        except Exception as e:
            logger.error(f"Error marking future order {order_id} as started: {e}")
            return False

    def _mark_orders_started(self, rows: List[tuple]) -> Set[str]:
        """Mark loaded orders as started in one statement, from (id, price snapshot) rows; return the ids that were
        still loaded (each as `_mark_order_as_started` does for one)."""
        values_sql = ",".join(["(%s, %s::numeric)"] * len(rows))
        query = f"""
            UPDATE future_orders AS fo
            SET status = 'started',
                updated_at = CURRENT_TIMESTAMP,
                current_price_snapshot = v.snapshot
            FROM (VALUES {values_sql}) AS v(id, snapshot)
            WHERE fo.id = v.id
              AND fo.status = 'loaded'
            RETURNING fo.id
        """
        try:
            found = database_service.execute_query(
                query, params=tuple(value for row in rows for value in row), fetch_all=True
            )
            return {str(row["id"]) for row in found or []}
        except Exception as e:
            logger.error(f"Error marking {len(rows)} future orders as started: {e}")
            return set()

    def queue_order_start(self, order: Dict[str, Any], snapshot: Optional[float]) -> None:
        """Mark a loaded row as started soon, off the event loop; rows queued in the same pass share one write."""
        order_id = str(order.get("id"))
        if not order.get("id") or order_id in self._starting:
            return
        self._starting.add(order_id)
        self._start_queue[order_id] = (order, snapshot)
        if self._start_task is None or self._start_task.done():
            self._start_task = asyncio.create_task(self._flush_order_starts())

    async def _flush_order_starts(self) -> None:
        await asyncio.sleep(0)          # the rest of this promotion pass queues its rows first
        loop = asyncio.get_running_loop()
        while self._start_queue:
            batch, self._start_queue = self._start_queue, {}
            try:
                started = await loop.run_in_executor(
                    None, self._mark_orders_started, [(oid, snapshot) for oid, (_, snapshot) in batch.items()]
                )
            finally:
                self._starting.difference_update(batch)
            for order_id in started:
                order, snapshot = batch[order_id]
                order["status"] = "started"
                order["current_price_snapshot"] = snapshot
                if self._loaded_orders_count > 0:
                    self._loaded_orders_count -= 1

    def _record_updown_initial_eligibility(
        self,
        order_id: str,
        initial_eligible: bool,
        current_price: float,
    ) -> Optional[Dict[str, Any]]:
        """Persist the one-time UpDown bounds decision and arm eligible orders."""
        if not order_id:
            return None

        query = """
            UPDATE future_orders
            SET initial_eligible = %s,
                status = CASE WHEN %s THEN 'started' ELSE status END,
                updated_at = CURRENT_TIMESTAMP,
                current_price_snapshot = %s
            WHERE id = %s
              AND status = 'loaded'
              AND initial_eligible IS NULL
            RETURNING id, status, initial_eligible
        """
        try:
            return database_service.execute_query(
                query,
                params=(
                    initial_eligible,
                    initial_eligible,
                    current_price,
                    order_id,
                ),
                fetch_one=True,
            )
        except Exception as e:
            logger.error(
                "Error recording initial eligibility for UpDown order %s: %s",
                order_id,
                e,
            )
            return None

    def _cancel_order_if_loaded(self, order_id: str) -> bool:
        """Delete one loaded order if it starts out of bounds."""
        if not order_id:
            return False

        query = """
            DELETE FROM future_orders
            WHERE id = %s
              AND status = 'loaded'
            RETURNING id
        """
        try:
            row = database_service.execute_query(
                query,
                params=(order_id,),
                fetch_one=True,
            )
            return bool(row and row.get("id"))
        except Exception as e:
            logger.error(f"Error deleting loaded future order {order_id}: {e}")
            return False

    def _fetch_pending_orders_to_load(self) -> List[Dict[str, Any]]:
        """Fetch pending orders that should be preloaded before their monitor window opens."""
        query = """
            SELECT 
                fo.id, fo.user_id, fo.token_id, fo.condition_id, fo.market_slug, fo.market_title,
                fo.side, fo.outcome, fo.trigger_price, fo.trigger_condition, fo.order_size_usdc,
                fo.order_type, fo.limit_price, fo.is_active, fo.status, fo.expires_at,
                fo.current_price_snapshot, fo.last_price_check_at, fo.low_bound, fo.high_bound,
                fo.monitor_interval, fo.strat_name, fo.strat_id, fo.initial_eligible,
                fo.acceleration_horizon_seconds, fo.min_acceleration_cents_per_s2,
                fo.is_rescue, fo.updown_parameters,
                -- Manual orders (no strategy) stay live; a bot whose strategy row is missing is paper.
                CASE WHEN fo.strat_id IS NULL THEN TRUE
                     ELSE COALESCE(si.live_trading, FALSE) END AS live_trading,
                -- The bot's base stop: the per-market cap of the lab strategy (server/_core/market_cap.py).
                si.stop_loss AS bot_stop_loss
            FROM future_orders fo
            LEFT JOIN strategy_instance si
                ON si.strat_instance_id = fo.strat_id
            WHERE fo.is_active = 1
              AND fo.status = 'pending'
              AND (fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
              AND (
                    fo.monitor_interval IS NULL
                    OR EXTRACT(EPOCH FROM (fo.expires_at - CURRENT_TIMESTAMP)) <= fo.monitor_interval + %s
              )
            ORDER BY fo.created_at ASC
        """
        return database_service.execute_query(
            query,
            params=(self._refresh_interval,),
            fetch_all=True,
        )

    def _fetch_tracked_orders(self) -> List[Dict[str, Any]]:
        """Fetch already loaded/started orders so the worker can rebuild state on startup."""
        query = """
            SELECT 
                fo.id, fo.user_id, fo.token_id, fo.condition_id, fo.market_slug, fo.market_title,
                fo.side, fo.outcome, fo.trigger_price, fo.trigger_condition, fo.order_size_usdc,
                fo.order_type, fo.limit_price, fo.is_active, fo.status, fo.expires_at,
                fo.current_price_snapshot, fo.last_price_check_at, fo.low_bound, fo.high_bound,
                fo.monitor_interval, fo.strat_name, fo.strat_id, fo.initial_eligible,
                fo.acceleration_horizon_seconds, fo.min_acceleration_cents_per_s2,
                fo.is_rescue, fo.updown_parameters,
                -- The CLOB id of a live resting bid placed before a restart (LabStrategy._recover_live_bids).
                fo.polymarket_order_id,
                -- Manual orders (no strategy) stay live; a bot whose strategy row is missing is paper.
                CASE WHEN fo.strat_id IS NULL THEN TRUE
                     ELSE COALESCE(si.live_trading, FALSE) END AS live_trading,
                -- The bot's base stop: the per-market cap of the lab strategy (server/_core/market_cap.py).
                si.stop_loss AS bot_stop_loss
            FROM future_orders fo
            LEFT JOIN strategy_instance si
                ON si.strat_instance_id = fo.strat_id
            WHERE fo.is_active = 1
              AND fo.status IN ('loaded', 'started')
              AND (fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
            ORDER BY fo.created_at ASC
        """
        return database_service.execute_query(query, fetch_all=True)

    def _mark_orders_as_started(
        self,
        priced_rows: List[tuple[str, float]],
        unpriced_ids: List[str],
    ):
        """Mark all future orders as started.

        Deprecated batch helper retained for compatibility with older callers.
        """
        if not priced_rows and not unpriced_ids:
            return
        
        try:
            # Batch update rows that include per-order current_price_snapshot values.
            if priced_rows:
                values_sql = ",".join(["(%s, %s)"] * len(priced_rows))
                flat_params: List[Any] = []
                for order_id, current_price in priced_rows:
                    flat_params.extend([order_id, current_price])
                priced_query = f"""
                    UPDATE future_orders AS fo
                    SET status = 'started',
                        updated_at = CURRENT_TIMESTAMP,
                        current_price_snapshot = v.current_price
                    FROM (VALUES {values_sql}) AS v(id, current_price)
                    WHERE fo.id = v.id
                      AND fo.status = 'pending'
                """
                database_service.execute_query(priced_query, params=tuple(flat_params))

            # One-shot update rows without a price snapshot.
            if unpriced_ids:
                placeholders = ",".join(["%s"] * len(unpriced_ids))
                unpriced_query = f"""
                    UPDATE future_orders
                    SET status = 'started', updated_at = CURRENT_TIMESTAMP
                    WHERE id IN ({placeholders})
                      AND status = 'pending'
                """
                database_service.execute_query(unpriced_query, params=tuple(unpriced_ids))
        except Exception as e:
            logger.error(f"Error marking future orders as started: {e}")
    
    @staticmethod
    def _as_utc(dt: datetime) -> datetime:
        """Normalize datetimes to timezone-aware UTC for safe comparisons."""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @classmethod
    def _window_closed(cls, order: Dict[str, Any], now_utc: datetime) -> bool:
        """True once the order's market window has ended."""
        expires_at = order.get("expires_at")
        if not expires_at:
            return False
        try:
            return cls._as_utc(expires_at) <= now_utc
        except Exception:
            return False

    def _add_or_update_active_order(self, order: Dict[str, Any]) -> bool:
        """Insert or replace one order in the in-memory active index."""
        condition_id = order.get("condition_id")
        token_id = order.get("token_id")
        order_id = order.get("id")
        if not condition_id or not token_id or not order_id:
            logger.warning(
                f"Order {order.get('id')} missing condition_id or token_id, skipping"
            )
            return False

        by_token = self.active_orders.setdefault(condition_id, {})
        token_orders = by_token.setdefault(token_id, [])
        for idx, existing_order in enumerate(token_orders):
            if existing_order.get("id") == order_id:
                token_orders[idx] = order
                return False
        token_orders.append(order)
        return True

    def _recount_loaded_orders(self) -> None:
        """Recompute loaded-order count from the in-memory index."""
        self._loaded_orders_count = sum(
            1
            for by_token in self.active_orders.values()
            for orders in by_token.values()
            for order in orders
            if order.get("status") == "loaded"
        )

    def _collect_subscribed_token_ids_from_active_orders(self) -> Set[str]:
        """Collect one subscribed token per tracked condition from active_orders."""
        token_ids_to_subscribe: Set[str] = set()
        for by_token in self.active_orders.values():
            if by_token:
                token_ids_to_subscribe.add(next(iter(by_token.keys())))
        return token_ids_to_subscribe

    def _get_first_active_order_for_token(self, token_id: str) -> Optional[Dict[str, Any]]:
        """Return one tracked order for a subscribed token."""
        for by_token in self.active_orders.values():
            token_orders = by_token.get(token_id)
            if token_orders:
                return token_orders[0]
        return None

    def _update_subscriptions_from_active_orders(self) -> None:
        """Refresh websocket subscriptions from the canonical in-memory active index."""
        token_ids_to_subscribe = self._collect_subscribed_token_ids_from_active_orders()
        currently_subscribed = self.websocket_service.get_subscribed_assets()
        to_unsubscribe = currently_subscribed - token_ids_to_subscribe
        to_subscribe = token_ids_to_subscribe - currently_subscribed
        if to_unsubscribe:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(
                        self.websocket_service.unsubscribe(list(to_unsubscribe))
                    )
                else:
                    loop.run_until_complete(
                        self.websocket_service.unsubscribe(list(to_unsubscribe))
                    )
            except RuntimeError:
                logger.warning("No event loop available for unsubscription")

        if to_subscribe:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(
                        self.websocket_service.subscribe(list(to_subscribe))
                    )
                else:
                    loop.run_until_complete(
                        self.websocket_service.subscribe(list(to_subscribe))
                    )

                if self.market_prefetch_callback:
                    condition_ids = {
                        str(order.get("condition_id"))
                        for token_id in to_subscribe
                        if (order := self._get_first_active_order_for_token(token_id))
                        and order.get("condition_id")
                    }
                    if condition_ids:
                        self.market_prefetch_callback(condition_ids)

                if self.live_order_warmup_callback:
                    live_pairs = {
                        (str(order.get("condition_id")), order.get("user_id"))
                        for token_id in to_subscribe
                        if (first := self._get_first_active_order_for_token(token_id))
                        for orders in self.active_orders.get(first.get("condition_id"), {}).values()
                        for order in orders
                        if order.get("live_trading") is not False and order.get("user_id")
                    }
                    if live_pairs:
                        self.live_order_warmup_callback(live_pairs)

                first_token_id = next(iter(to_subscribe), None)
                first_order = (
                    self._get_first_active_order_for_token(first_token_id)
                    if first_token_id
                    else None
                )
                if (
                    self.subscription_warmup_callback
                    and not self._subscription_warmup_done
                    and first_token_id
                    and first_order
                ):
                    self._subscription_warmup_done = True
                    if loop.is_running():
                        if asyncio.iscoroutinefunction(self.subscription_warmup_callback):
                            asyncio.create_task(
                                self.subscription_warmup_callback(first_token_id, first_order)
                            )
                        else:
                            loop.run_in_executor(
                                None,
                                self.subscription_warmup_callback,
                                first_token_id,
                                first_order,
                            )
                    else:
                        if asyncio.iscoroutinefunction(self.subscription_warmup_callback):
                            loop.run_until_complete(
                                self.subscription_warmup_callback(first_token_id, first_order)
                            )
                        else:
                            self.subscription_warmup_callback(first_token_id, first_order)
            except RuntimeError:
                logger.warning("No event loop available for subscription")
        self._update_print_assets(token_ids_to_subscribe)

    def _update_print_assets(self, subscribed: Set[str]) -> None:
        """Give the stream's prints connection the other tokens of the tracked markets: the channel sends a token's
        trade prints only to its subscribers, and the paper resting orders need the prints of both tokens."""
        setter = getattr(self.websocket_service, "set_print_assets", None)
        if setter is None:
            return
        paired = {token for by_token in self.active_orders.values() for token in by_token} - subscribed
        if paired == getattr(self.websocket_service, "print_asset_ids", None):
            return
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.create_task(setter(paired))
            else:
                loop.run_until_complete(setter(paired))
        except RuntimeError:
            logger.warning("No event loop available for the print subscription")

    async def _sync_started_orders_from_db(self) -> None:
        """Rebuild in-memory loaded/started orders on startup/manual refresh."""
        started_orders = await asyncio.to_thread(self._fetch_tracked_orders)
        self.active_orders = {}
        for order in started_orders:
            if order.get("id") in self._orders_in_flight:
                continue
            self._add_or_update_active_order(order)
        self.strategy_manager.retain_order_ids(
            order.get("id") for order in started_orders
        )
        self._recount_loaded_orders()

    async def _recover_stale_paper_orders(self) -> None:
        """Re-arm abandoned paper claims after a worker crash or interruption."""
        try:
            rows = await asyncio.to_thread(
                database_service.execute_query,
                """
                UPDATE future_orders AS fo
                SET status = 'started', updated_at = CURRENT_TIMESTAMP
                FROM strategy_instance AS si
                WHERE fo.strat_id = si.strat_instance_id
                  AND si.live_trading = FALSE
                  AND si.is_active = 1
                  AND fo.is_active = 1
                  AND fo.status = 'executing'
                  AND fo.updated_at < CURRENT_TIMESTAMP - INTERVAL '2 minutes'
                  AND (fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
                  AND fo.order_id IS NULL
                  AND fo.taking_amount IS NULL
                  AND fo.making_amount IS NULL
                RETURNING fo.*
                """,
                fetch_all=True,
            )
            for row in rows or []:
                row["live_trading"] = False
                if row.get("id") not in self._orders_in_flight:
                    self._add_or_update_active_order(row)
        except Exception as exc:
            logger.error("Failed to recover stale paper claims: %s", exc)

    async def _update_active_orders_index(self):
        """Discover new pending orders to preload and merge them into active_orders."""
        try:
            # Only database work runs in threads; merge into the live index on the event loop.
            orders = await asyncio.to_thread(self._fetch_pending_orders_to_load)
            order_ids_to_load = [order.get("id") for order in orders if order.get("id")]
            loaded_order_ids = set(
                await asyncio.to_thread(self._mark_orders_as_loaded, order_ids_to_load)
            )

            for order in orders:
                order_id = order.get("id")
                if order_id not in loaded_order_ids or order_id in self._orders_in_flight:
                    continue
                order["status"] = "loaded"
                self._add_or_update_active_order(order)

            self._recount_loaded_orders()
            self._update_subscriptions_from_active_orders()
        except Exception as e:
            logger.error(f"Error updating active future orders index: {e}")
    
    def _check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        """Delegate trigger evaluation to the strategy manager."""
        return self.strategy_manager.check_trigger_condition(
            order,
            current_price,
            price_data_for_order,
        )

    def _remove_order_from_index(self, order_id: str, order: Dict[str, Any]) -> None:
        """Remove a single order from active_orders (nested by condition_id then token_id)."""
        condition_id = order.get("condition_id")
        token_id = order.get("token_id")
        if not condition_id or not token_id or condition_id not in self.active_orders:
            return
        by_token = self.active_orders[condition_id]
        if token_id not in by_token:
            return
        by_token[token_id] = [o for o in by_token[token_id] if o.get("id") != order_id]
        if not by_token[token_id]:
            del by_token[token_id]
        if not by_token:
            del self.active_orders[condition_id]
            logger.debug(f"Removed condition {condition_id} from active_orders (no more orders)")
        self.strategy_manager.forget_order(order)

    async def _log_price_update(self, price_data: Dict[str, Any]) -> None:
        """Queue a raw price update for background log writing."""
        if self._price_log_queue is None:
            return
        try:
            payload = {k: v for k, v in price_data.items() if k != "_timing"}
            self._price_log_queue.put_nowait(format_csv_row(payload))
        except Exception as e:
            self._price_file_log.warn_once(
                f"Failed to queue price update log at {self._price_file_log.path}: {e}"
            )

    async def _price_log_writer_loop(self) -> None:
        """Write queued price updates to disk without blocking price processing."""
        if self._price_log_queue is None:
            return

        loop = asyncio.get_event_loop()

        try:
            while self.is_running or not self._price_log_queue.empty():
                try:
                    first_line = await asyncio.wait_for(self._price_log_queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue

                lines = [first_line]
                while len(lines) < 200:
                    try:
                        lines.append(self._price_log_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break

                await loop.run_in_executor(None, self._price_file_log.append_lines, lines)
        except asyncio.CancelledError:
            if self._price_log_queue.empty():
                raise

            remaining_lines: List[str] = []
            while not self._price_log_queue.empty():
                try:
                    remaining_lines.append(self._price_log_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            if remaining_lines:
                await loop.run_in_executor(None, self._price_file_log.append_lines, remaining_lines)
            raise
        except Exception as e:
            self._price_file_log.warn_once(
                f"Failed to write price updates log at {self._price_file_log.path}: {e}"
            )

    @staticmethod
    def _mark_timing(price_data: Dict[str, Any], key: str) -> None:
        """Attach a monotonic timestamp to price_data for latency analysis."""
        timing = price_data.setdefault("_timing", {})
        timing[key] = time.perf_counter()

    async def _promote_loaded_orders_for_condition(
        self, condition_id: str, price_data: Dict[str, Any]
    ) -> None:
        """Delegate loaded-order promotion to the strategy manager."""
        await self.strategy_manager.promote_loaded_orders_for_condition(
            condition_id,
            price_data,
        )

    async def _on_price_update(self, condition_id: str, price_data: Dict[str, Any]):
        """Handle price update from WebSocket (keyed by condition_id / market).
        Loads all orders for that condition (both tokens), derives the other token's
        prices via complement (token1_best_ask = 1 - token2_best_bid), and processes triggers.
        """
        # await self._log_price_update(price_data)
        self._mark_timing(price_data, "monitor_on_price_update_started_at")

        by_token = self.active_orders.get(condition_id)
        if not by_token:
            logger.debug(f"Price update for condition {condition_id} but no active orders")
            return

        orders = [o for orders in by_token.values() for o in orders]
        if not orders:
            logger.debug(f"Price update for condition {condition_id} but orders list is empty")
            return

        triggered_orders = []
        triggered_order_ids: Set[str] = set()
        receipt_time = float(
            price_data.get("_timing", {}).get("ws_message_parsed_at")
            or time.perf_counter()
        )
        now_utc = datetime.now(timezone.utc)
        controller = self.strategy_manager
        controller.record_price_updates(orders, price_data, receipt_time, now_utc)
        self._wake_clock()
        if self._loaded_orders_count > 0:
            await self._promote_loaded_orders_for_condition(condition_id, price_data)

        for order in orders:
            order_id = order.get("id")
            try:
                order_status = order.get("status")
                if order_status != "started":
                    continue
                if not controller.triggers_on_price(order):
                    continue
                # The refresh loop prunes expired orders only every 60 s; the
                # exchange rejects orders once the window closes.
                if self._window_closed(order, now_utc):
                    continue
                if order_id in self._orders_in_flight:
                    continue
                reservation_key = self._canonical_updown_initial_reservation_key(order)
                if reservation_key is not None and reservation_key in getattr(
                    self, "_v2_initial_reservations", set()
                ):
                    continue
                price_data_for_order = OrderUtils.get_price_by_token(
                    price_data, order.get("token_id")
                )
                relevant_price = OrderUtils.get_price_by_side(
                    price_data_for_order, order
                )
                if relevant_price is None:
                    continue
                if self._check_trigger_condition(order, relevant_price, price_data_for_order):
                    self._mark_timing(price_data_for_order, "monitor_trigger_detected_at")
                    # logger.info(
                    #     f"Trigger condition met for order {order_id}: "
                    #     f"status={order_status}, trigger_price={order.get('trigger_price')}, "
                    #     f"trigger_condition={order.get('trigger_condition')}, side={order.get('side')} "
                    #     f"relevant_price={relevant_price:.6f} "
                    #     f"order title={order.get('market_slug', order.get('market_title'))}"
                    # )
                    if order_id in triggered_order_ids:
                        continue
                    triggered_order_ids.add(order_id)
                    triggered_orders.append((order, relevant_price, price_data_for_order))
            except Exception as e:
                logger.error(
                    f"Error checking trigger condition for order {order_id}: {e}",
                    exc_info=True,
                )

        if triggered_orders:
            v2_counts: Dict[tuple[str, str], int] = {}
            for order, _, _ in triggered_orders:
                key = self._canonical_updown_initial_reservation_key(order)
                if key is not None:
                    v2_counts[key] = v2_counts.get(key, 0) + 1
            triggered_orders = [
                item
                for item in triggered_orders
                if (
                    (key := self._canonical_updown_initial_reservation_key(item[0])) is None
                    or v2_counts.get(key) == 1
                )
            ]
            reservations = getattr(self, "_v2_initial_reservations", None)
            if reservations is None:
                reservations = set()
                self._v2_initial_reservations = reservations
            prepared_orders = []
            for item in triggered_orders:
                try:
                    if self.strategy_manager.prepare_initial_order_dispatch(item[0]):
                        prepared_orders.append(item)
                except Exception as exc:
                    logger.error(
                        "Failed to prepare UpDown order %s for dispatch: %s",
                        item[0].get("id"),
                        exc,
                        exc_info=True,
                    )
            triggered_orders = prepared_orders
            for order, _, _ in triggered_orders:
                key = self._canonical_updown_initial_reservation_key(order)
                if key is not None:
                    reservations.add(key)
            for order, relevant_price, price_data_for_order in triggered_orders:
                self._dispatch_triggered(condition_id, order, relevant_price, price_data_for_order)

    def _start_exec_workers(self) -> asyncio.Queue:
        if self._exec_queue is None:
            self._exec_queue = asyncio.Queue(maxsize=self.EXECUTION_QUEUE_MAX)
        self._exec_workers = [t for t in self._exec_workers if not t.done()]
        while len(self._exec_workers) < self.EXECUTION_WORKERS:
            self._exec_workers.append(asyncio.create_task(self._exec_worker(), name="triggered-order"))
        return self._exec_queue

    def _release_reservation(self, order: Dict[str, Any]) -> None:
        self._orders_in_flight.discard(order.get("id"))
        key = self._canonical_updown_initial_reservation_key(order)
        if key is not None:
            getattr(self, "_v2_initial_reservations", set()).discard(key)

    def _dispatch_triggered(self, condition_id: str, order: Dict[str, Any], price: float,
                            price_data: Dict[str, Any]) -> bool:
        """Reserve a triggered order (in flight) and put it on the execution queue; never awaits. A full queue drops
        the trigger and releases the reservation (the next update triggers it again). The executor's atomic DB claim
        still guards each send. Returns True when queued."""
        order_id = order.get("id")
        if not order_id or order_id in self._orders_in_flight:
            if not order_id:
                self._release_reservation(order)
            return False
        self._orders_in_flight.add(order_id)                # the reservation, before the queue
        self._mark_timing(price_data, "monitor_enqueued_at")
        queue = self._start_exec_workers()
        try:
            queue.put_nowait((order, price, price_data, time.perf_counter()))
        except asyncio.QueueFull:
            self._release_reservation(order)
            self.exec_dropped += 1
            logger.warning("Execution queue full (%d): trigger of order %s on market %s dropped; it triggers again "
                           "on the next update", self.EXECUTION_QUEUE_MAX, order_id, condition_id)
            try:
                order_event_log.emit("dispatch_dropped", "live" if order.get("live_trading") is not False else "paper",
                                     order_id=order_id, strat_id=order.get("strat_id"), condition_id=condition_id,
                                     queue_max=self.EXECUTION_QUEUE_MAX, dropped_total=self.exec_dropped)
            except Exception:
                pass
            return False
        return True

    async def _exec_worker(self) -> None:
        queue = self._exec_queue
        while True:
            order, price, price_data, queued = await queue.get()
            try:
                wait_ms = (time.perf_counter() - queued) * 1000.0
                timing = price_data.get("_timing") if isinstance(price_data, dict) else None
                if isinstance(timing, dict):
                    timing["monitor_queue_wait_ms"] = round(wait_ms, 3)
                perf_probe.record_exec_wait(wait_ms)
                stale = self._stale_trigger(order, wait_ms)
                if stale is not None:
                    self._release_reservation(order)
                    self.exec_dropped += 1
                    logger.warning("Trigger of order %s dropped before the send: %s", order.get("id"), stale)
                    try:
                        order_event_log.emit("dispatch_dropped",
                                             "live" if order.get("live_trading") is not False else "paper",
                                             order_id=order.get("id"), strat_id=order.get("strat_id"), reason=stale,
                                             queue_wait_ms=round(wait_ms, 3))
                    except Exception:
                        pass
                    continue
                await self._handle_triggered_order(order, price, price_data, reserved=True)
            except asyncio.CancelledError:
                self._release_reservation(order)
                raise
            except Exception as exc:
                logger.error("Triggered order %s failed: %s", order.get("id"), exc, exc_info=True)
            finally:
                queue.task_done()

    def _stale_trigger(self, order: Dict[str, Any], wait_ms: float) -> Optional[str]:
        """Why a queued trigger must not send now (None: send): it waited too long (an old book), its row is no longer
        'started' (cancelled meanwhile), or its window closed."""
        if wait_ms > self.EXECUTION_MAX_WAIT_S * 1000.0:
            return f"waited {wait_ms:.0f} ms"
        if order.get("status") not in (None, "started"):
            return f"status {order.get('status')}"
        try:
            if self._window_closed(order, datetime.now(timezone.utc)):
                return "window closed"
        except Exception:
            pass
        return None

    async def _stop_exec_workers(self) -> None:
        workers, self._exec_workers = self._exec_workers, []
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        queue = self._exec_queue
        while queue is not None and not queue.empty():
            order = queue.get_nowait()[0]
            self._release_reservation(order)
            queue.task_done()

    @staticmethod
    def _canonical_updown_initial_reservation_key(
        order: Dict[str, Any],
    ) -> Optional[tuple[str, str]]:
        snapshot = parse_snapshot(order.get("updown_parameters"))
        strat_name = str(order.get("strat_name") or "").lower()
        if (
            snapshot is None
            and "_crypto_updown_v2_" not in strat_name
        ) or bool(order.get("is_rescue")):
            return None
        strat_id = order.get("strat_id")
        market_slug = order.get("market_slug")
        if not strat_id or not market_slug:
            return None
        return str(strat_id), str(market_slug)
    
    async def _handle_triggered_order(self, order: Dict[str, Any], triggered_price: float, price_data: Dict[str, Any],
                                      reserved: bool = False):
        """Handle a triggered order by removing it from monitoring and executing it.
        
        Args:
            order: Future order dictionary
            triggered_price: Price at which order was triggered
            price_data: Full price data dictionary

        Returns the execution callback's result (None when nothing ran), so a strategy can see a no-match.
        """
        order_id = order.get("id")
        if not order_id:
            return None
        if not reserved and order_id in self._orders_in_flight:
            logger.debug(f"Order {order_id} already in flight, skipping duplicate trigger")
            return None
        result = None

        self._orders_in_flight.add(order_id)
        self._mark_timing(price_data, "monitor_handle_triggered_started_at")
        # logger.info(f"Order {order_id} triggered at price {triggered_price}")
        try:
            loop = asyncio.get_event_loop()

            # Capture execution snapshot in memory and remove from monitoring immediately.
            order["current_price_snapshot"] = triggered_price
            self._remove_order_from_index(order_id, order)
            
            # Call execution callback if set - pass order data and the websocket
            # price snapshot that actually triggered this order to avoid an
            # extra order-book HTTP call on the first execution attempt.
            if self.order_execution_callback:
                try:
                    self._mark_timing(price_data, "monitor_execution_callback_started_at")
                    # Check if callback is async
                    if asyncio.iscoroutinefunction(self.order_execution_callback):
                        result = await self.order_execution_callback(order_id, order, price_data)
                    else:
                        # Synchronous callback - run in executor
                        result = await loop.run_in_executor(
                            None,
                            self.order_execution_callback,
                            order_id,
                            order,
                            price_data,
                        )
                except Exception as e:
                    logger.error(f"Error in order execution callback for order {order_id}: {e}", exc_info=True)
            
        except Exception as e:
            logger.error(f"Error handling triggered order {order_id}: {e}", exc_info=True)
        finally:
            self._orders_in_flight.discard(order_id)
            reservation_key = self._canonical_updown_initial_reservation_key(order)
            if reservation_key is not None:
                getattr(self, "_v2_initial_reservations", set()).discard(
                    reservation_key
                )
        return result
    
    def _expire_overdue_orders(self):
        """Delete future orders whose expires_at has passed.

        Runs on every refresh cycle. Removes orders where expires_at is in the
        past and the status is not already 'filled'. An order being sent or whose
        result is not known yet ('executing') stays for 10 minutes after its last
        update, so its fill can still be booked. A row that may have reached the
        exchange (_MAY_BE_SENT_SQL) is never deleted: an open one (a live resting
        bid) becomes 'expired' 3 minutes after the end and keeps its ids, and an 'executing' or
        'failed' one stays as it is for the reconcile (live_rows_to_reconcile).
        """
        try:
            # 3 minutes after the end: the window code books a resting fill just after the end (an 'expired'
            # row cannot book), and the GTD bid is off the book 75 s after the end.
            database_service.execute_query(f"""
                UPDATE future_orders
                SET status = 'expired', updated_at = CURRENT_TIMESTAMP
                WHERE expires_at IS NOT NULL
                    AND expires_at < CURRENT_TIMESTAMP - INTERVAL '3 minutes'
                    AND status IN ('pending', 'loaded', 'started')
                    AND {_MAY_BE_SENT_SQL}
            """)
            query = f"""
                DELETE FROM future_orders
                WHERE expires_at IS NOT NULL
                    AND expires_at < CURRENT_TIMESTAMP
                    AND status != 'filled'
                    AND NOT (
                        status = 'executing'
                        AND updated_at > CURRENT_TIMESTAMP - INTERVAL '10 minutes'
                    )
                    AND NOT {_MAY_BE_SENT_SQL}
            """
            database_service.execute_query(query)
            logger.debug("Deleted overdue future orders")
        except Exception as e:
            logger.error(f"Error deleting overdue future orders: {e}")

    def _remove_expired_orders_from_active_index(self) -> None:
        """Prune expired orders from the in-memory active index."""
        now = datetime.now(timezone.utc)
        expired_orders: List[tuple[str, Dict[str, Any]]] = []

        for by_token in self.active_orders.values():
            for token_orders in by_token.values():
                for order in token_orders:
                    expires_at = order.get("expires_at")
                    if not expires_at:
                        continue
                    try:
                        expires_at_utc = self._as_utc(expires_at)
                    except Exception:
                        continue
                    if expires_at_utc <= now:
                        expired_orders.append((order.get("id"), order))

        if not expired_orders:
            return

        for order_id, order in expired_orders:
            if order_id:
                self._remove_order_from_index(order_id, order)

        self._recount_loaded_orders()
        self._update_subscriptions_from_active_orders()

    async def _refresh_loop(self):
        """Periodically refresh active orders from database."""
        while self.is_running:
            try:
                await asyncio.sleep(self._refresh_interval)
                if self.is_running:
                    await asyncio.to_thread(self._expire_overdue_orders)
                    self._remove_expired_orders_from_active_index()
                    await self._recover_stale_paper_orders()
                    await self._update_active_orders_index()
                    await asyncio.get_running_loop().run_in_executor(
                        None,
                        future_orders_service.settle_resolved_orders,
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in refresh loop: {e}")
    
    async def _clock_loop(self) -> None:
        """Give scheduled strategies a turn several times a second, and after price events when enabled."""
        while self.is_running:
            turn_started = time.monotonic()
            if self._clock_wake is not None:
                self._clock_wake.clear()
            try:
                self.websocket_service.drain()
                await self.strategy_manager.on_clock(time.time())
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in strategy clock: {e}", exc_info=True)
            if self._clock_wake is None:
                await asyncio.sleep(self.CLOCK_INTERVAL_SECONDS)
                continue
            if not await self._clock_woken():
                continue
            gap = self._clock_min_gap_s - (time.monotonic() - turn_started)
            if gap > 0:
                await asyncio.sleep(gap)

    async def start(self):
        """Start the order book monitor service."""
        if self.is_running:
            logger.warning("Order book monitor service already running")
            return
        
        self.is_running = True
        self._loop = asyncio.get_event_loop()
        # self._price_log_queue = asyncio.Queue()
        # self._price_log_task = asyncio.create_task(self._price_log_writer_loop())

        # Expire any overdue orders before loading active set
        await asyncio.to_thread(self._expire_overdue_orders)
        self._remove_expired_orders_from_active_index()
        await self._recover_stale_paper_orders()
        if self.startup_reconcile_callback is not None:
            try:
                await self.startup_reconcile_callback(self.active_orders)
            except Exception as exc:
                logger.error("Startup reconcile of live rows failed: %s", exc, exc_info=True)

        # Load started orders already being monitored, then discover new preload candidates.
        await self._sync_started_orders_from_db()
        await self._update_active_orders_index()
        await self._loop.run_in_executor(
            None,
            future_orders_service.settle_resolved_orders,
        )
        
        # Start WebSocket service
        await self.websocket_service.start()
        
        # Start refresh loop
        self._refresh_task = asyncio.create_task(self._refresh_loop())
        if self._clock_on_events:
            self._clock_wake = asyncio.Event()
        self._clock_task = asyncio.create_task(self._clock_loop())
    
    async def stop(self):
        """Stop the order book monitor service."""
        self.is_running = False
        
        if self._refresh_task:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass

        if self._clock_task:
            self._clock_task.cancel()
            try:
                await self._clock_task
            except asyncio.CancelledError:
                pass

        if self._price_log_task:
            self._price_log_task.cancel()
            try:
                await self._price_log_task
            except asyncio.CancelledError:
                pass

        await self.websocket_service.stop()
        await self._stop_exec_workers()
    
    def refresh_orders(self):
        """Schedule an active-order refresh on the monitor's event loop.
        
        This can be called when new orders are created or existing orders are cancelled.
        """
        if self.is_running and self._loop is not None:
            asyncio.run_coroutine_threadsafe(self._update_active_orders_index(), self._loop)
    
    def get_active_orders_count(self) -> int:
        """Get total count of active orders being monitored."""
        return sum(
            len(orders)
            for by_token in self.active_orders.values()
            for orders in by_token.values()
        )

    def get_monitored_assets(self) -> Set[str]:
        """Get set of token IDs that appear in the active orders index (all tokens, not just subscribed)."""
        token_ids: Set[str] = set()
        for by_token in self.active_orders.values():
            token_ids.update(by_token.keys())
        return token_ids
