"""Order monitoring controller for dispatching trigger and promotion logic."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from _core.database_service import database_service

if TYPE_CHECKING:
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService

logger = logging.getLogger(__name__)


from _workers.services.strategies.crypto_model_strategy import CryptoModelStrategy
from _workers.services.strategies.crypto_updown_strategy import CryptoUpDownStrategy
from _workers.services.strategies.crypto_updown_v2_strategy import CryptoUpDownV2Strategy
from _workers.services.strategies.lab_strategy import LabStrategy
from _workers.services.strategies.late_favourite_maker_strategy import LateFavouriteMakerStrategy
from _workers.services.strategies.simple_order_strategy import SimpleOrderStrategy
from _workers.services.strategies.updown_maker_strategy import UpDownMakerStrategy
from _workers.services.strategies.order_strategy import OrderStrategy
from _workers.services.strategies.resting_maker_strategy import RestingMakerStrategy, StartedIndex

_CRYPTO_MODEL_SEGMENT = "_crypto_model_"
_CRYPTO_UPDOWN_SEGMENT = "_crypto_updown_"
_CRYPTO_UPDOWN_V2_SEGMENT = "_crypto_updown_v2_"
_LATE_FAVOURITE_MAKER_SEGMENT = LateFavouriteMakerStrategy.STRAT_NAME_SEGMENT
_UPDOWN_MAKER_SEGMENT = UpDownMakerStrategy.STRAT_NAME_SEGMENT
_LAB_SEGMENT = LabStrategy.STRAT_NAME_SEGMENT


class OrderController:
    """Route order-monitoring decisions through a strategy abstraction."""

    DEFAULT_STRATEGY = SimpleOrderStrategy.STRAT_NAME
    CRYPTO_MODEL_STRATEGY = "crypto_model"
    CRYPTO_UPDOWN_KEY = "crypto_updown"
    CRYPTO_UPDOWN_V2_KEY = "crypto_updown_v2"
    LATE_FAVOURITE_MAKER_KEY = LateFavouriteMakerStrategy.STRAT_NAME
    UPDOWN_MAKER_KEY = UpDownMakerStrategy.STRAT_NAME
    LAB_KEY = LabStrategy.STRAT_NAME

    def __init__(self, monitor_service: OrderBookMonitorService):
        self.monitor_service = monitor_service
        self._crypto_updown_strategy = CryptoUpDownStrategy(monitor_service)
        self._crypto_updown_v2_strategy = CryptoUpDownV2Strategy(monitor_service)
        self._crypto_model_strategy = CryptoModelStrategy(monitor_service)
        self._late_favourite_maker_strategy = LateFavouriteMakerStrategy(monitor_service)
        self._updown_maker_strategy = UpDownMakerStrategy(monitor_service)
        self._lab_strategy = LabStrategy(monitor_service)
        self._simple_order_strategy = SimpleOrderStrategy(monitor_service)
        self._default_strategy = self._simple_order_strategy
        self._strategy_registry: Dict[str, OrderStrategy] = {
            self.DEFAULT_STRATEGY: self._simple_order_strategy,
            self.CRYPTO_MODEL_STRATEGY: self._crypto_model_strategy,
            self.CRYPTO_UPDOWN_KEY: self._crypto_updown_strategy,
            self.CRYPTO_UPDOWN_V2_KEY: self._crypto_updown_v2_strategy,
            self.LATE_FAVOURITE_MAKER_KEY: self._late_favourite_maker_strategy,
            self.UPDOWN_MAKER_KEY: self._updown_maker_strategy,
            self.LAB_KEY: self._lab_strategy,
        }
        # strat_name -> strategy; names repeat on every price update and clock turn.
        self._strategy_by_name: Dict[Any, OrderStrategy] = {}
        # Clock turn plan (see _clock_plan) and the started rows per maker segment, kept between turns.
        self._clock_plan_cache: Optional[Tuple[Any, ...]] = None
        self._started_index = StartedIndex()

    def _get_order_strategy(self, order: Dict[str, Any]) -> str:
        """Get strategy name or fallback to default."""
        candidate = order.get("strat_name") or self.DEFAULT_STRATEGY
        return self.registry_key_for_strategy_name(candidate)

    @staticmethod
    def registry_key_for_strategy_name(raw_name: Optional[str]) -> str:
        """Map a strat_name to a registry key.

        Routing rules (checked in order):
          - contains '_crypto_model_'  → CryptoModelStrategy
          - contains '_late_favourite_maker_' → LateFavouriteMakerStrategy
          - contains '_updown_maker_' → UpDownMakerStrategy
          - contains '_lab_' → LabStrategy
          - contains '_crypto_updown_v2_' → CryptoUpDownV2Strategy
          - contains '_crypto_updown_'    → CryptoUpDownStrategy
          - else → SimpleOrderStrategy (default)
        """
        strat_name = str(raw_name or "").strip().lower()
        if _CRYPTO_MODEL_SEGMENT in strat_name:
            return OrderController.CRYPTO_MODEL_STRATEGY
        if _LATE_FAVOURITE_MAKER_SEGMENT in strat_name:
            return OrderController.LATE_FAVOURITE_MAKER_KEY
        if _UPDOWN_MAKER_SEGMENT in strat_name:
            return OrderController.UPDOWN_MAKER_KEY
        if _LAB_SEGMENT in strat_name:
            return OrderController.LAB_KEY
        if _CRYPTO_UPDOWN_V2_SEGMENT in strat_name:
            return OrderController.CRYPTO_UPDOWN_V2_KEY
        if _CRYPTO_UPDOWN_SEGMENT in strat_name:
            return OrderController.CRYPTO_UPDOWN_KEY
        return OrderController.DEFAULT_STRATEGY

    def fetch_strategies_in_active_window(self) -> List[Dict[str, Any]]:
        """Strategy_instance rows whose start_dt / expire_dt include now.

        NULL start_dt / expire_dt means no bound on that side.
        """
        query = """
            SELECT
                s.strat_instance_id,
                s.user_id,
                s.strat_name,
                s.low_bound,
                s.high_bound,
                s.monitor_interval,
                s.start_dt,
                s.expire_dt,
                s.cutoff_interval,
                s.price_increase,
                s.trigger_decrease,
                s.create_dt,
                s.trigger_price,
                s.order_size_usdc,
                s.acceleration_horizon_seconds,
                s.min_acceleration_cents_per_s2,
                s.updown_parameters,
                MAX(fo.expires_at) AS last_order_expires_at
            FROM strategy_instance s
            LEFT JOIN future_orders fo ON fo.strat_id = s.strat_instance_id
            WHERE
                (s.start_dt IS NULL OR s.start_dt - INTERVAL '5 minute' <= NOW())
                AND (s.expire_dt IS NULL OR s.expire_dt - INTERVAL '5 minute' >= NOW())
                AND s.is_active = 1
                AND (
                    s.stop_loss IS NULL
                    OR COALESCE(s.strat_pnl, 0) > -s.stop_loss
                )
            GROUP BY
                s.strat_instance_id, s.user_id, s.strat_name, s.low_bound, s.high_bound,
                s.monitor_interval, s.start_dt, s.expire_dt, s.cutoff_interval,
                s.price_increase, s.trigger_decrease, s.create_dt,
                s.trigger_price, s.order_size_usdc,
                s.acceleration_horizon_seconds, s.min_acceleration_cents_per_s2,
                s.updown_parameters
            ORDER BY s.user_id, s.strat_instance_id
        """
        rows = database_service.execute_query(query, fetch_all=True)
        return list(rows or [])

    def poll_strategy_table(self) -> None:
        """Load active strategy_instance rows and resolve OrderStrategy per row (worker hook).

        Extend later with future-order generation on the resolved instance.
        """
        self.stop_linked_bots_past_stop()
        rows = self.fetch_strategies_in_active_window()
        for row in rows:
            # One bot's failure (a market lookup, a bad name) must not stop the other bots' orders.
            try:
                self.generate_strategy_orders_for_row(row)
            except Exception as e:
                logger.error(
                    "Order generation failed for %s (%s): %s",
                    row.get("strat_name"), row.get("strat_instance_id"), e, exc_info=True,
                )

    def stop_linked_bots_past_stop(self) -> None:
        """A bot whose settled P&L is at its stop loss gets no new rows (fetch_strategies_in_active_window) but stays
        active. For a linked twin that would let the other bot run windows alone, so stop the pair at once."""
        from _services import bot_twins
        from _services.future_orders_service import future_orders_service

        try:
            if not bot_twins.twin_column_exists():
                return
            rows = database_service.execute_query(
                """
                SELECT strat_instance_id FROM strategy_instance
                WHERE is_active = 1 AND twin_id IS NOT NULL
                  AND stop_loss > 0 AND COALESCE(strat_pnl, 0) <= -stop_loss
                """,
                fetch_all=True,
            )
            for row in rows or []:
                cancelled = future_orders_service.stop_strategy(str(row["strat_instance_id"]))
                logger.error("Linked bot %s is at its stop loss on settled P&L: stopped with its twin, %d rows "
                             "cancelled", row["strat_instance_id"], len(cancelled))
        except Exception:
            logger.exception("Could not stop linked bots at their stop loss")

    def generate_strategy_orders_for_row(self, strategy_row: Dict[str, Any]) -> None:
        """Generate future orders for a single strategy_instance row."""
        instance = self._get_strategy_instance({"strat_name": strategy_row.get("strat_name")})
        instance.generate_strategy_orders(strategy_row)

    def get_strategy_instance_for_order(self, order: Dict[str, Any]) -> OrderStrategy:
        """Resolve an order to a reusable strategy instance owned by this controller."""
        return self._get_strategy_instance(order)

    @classmethod
    def strategy_for_order(
        cls,
        order: Dict[str, Any],
        monitor_service: Optional[OrderBookMonitorService] = None,
    ) -> OrderStrategy:
        """Build a concrete strategy instance for a single order outside the monitor service."""
        key = cls.registry_key_for_strategy_name(order.get("strat_name"))
        if key == cls.CRYPTO_MODEL_STRATEGY:
            return CryptoModelStrategy(monitor_service)
        if key == cls.LATE_FAVOURITE_MAKER_KEY:
            return LateFavouriteMakerStrategy(monitor_service)
        if key == cls.UPDOWN_MAKER_KEY:
            return UpDownMakerStrategy(monitor_service)
        if key == cls.LAB_KEY:
            return LabStrategy(monitor_service)
        if key == cls.CRYPTO_UPDOWN_V2_KEY:
            return CryptoUpDownV2Strategy(monitor_service)
        if key == cls.CRYPTO_UPDOWN_KEY:
            return CryptoUpDownStrategy(monitor_service)
        return SimpleOrderStrategy(monitor_service)

    def _get_strategy_instance(self, order: Dict[str, Any]) -> OrderStrategy:
        """Return the concrete strategy implementation for an order."""
        name = order.get("strat_name")
        strategy = self._strategy_by_name.get(name)
        if strategy is None:
            key = self._get_order_strategy(order)
            strategy = self._strategy_registry.get(key, self._default_strategy)
            self._strategy_by_name[name] = strategy
        return strategy

    def triggers_on_price(self, order: Dict[str, Any]) -> bool:
        """False for strategies whose check_trigger_condition never fires (they act on the clock)."""
        return getattr(self._get_strategy_instance(order), "TRIGGERS_ON_PRICE", True)

    def record_price_update(
        self,
        order: Dict[str, Any],
        price_data: Dict[str, Any],
        receipt_time: float,
        now_utc,
    ) -> None:
        """Allow strategies with event history to observe every incoming quote."""
        strategy = self._get_strategy_instance(order)
        recorder = getattr(strategy, "record_price_update", None)
        if recorder is not None:
            recorder(order, price_data, receipt_time, now_utc)

    def record_price_updates(
        self,
        orders: List[Dict[str, Any]],
        price_data: Dict[str, Any],
        receipt_time: float,
        now_utc,
    ) -> None:
        """record_price_update for each order; a strategy that keeps only the quote hears it once."""
        heard = set()
        for order in orders:
            strategy = self._get_strategy_instance(order)
            recorder = getattr(strategy, "record_price_update", None)
            if recorder is None:
                continue
            if getattr(strategy, "RECORDS_QUOTE_ONLY", False):
                if id(strategy) in heard:
                    continue
                heard.add(id(strategy))
            recorder(order, price_data, receipt_time, now_utc)

    def record_crypto_price(self, update: Dict[str, Any]) -> None:
        """Let strategies that use the RTDS crypto streams see every normalized update."""
        for strategy in self._strategy_registry.values():
            recorder = getattr(strategy, "record_crypto_price", None)
            if recorder is not None:
                recorder(update)

    def _clock_plan(self) -> Tuple[Tuple[str, ...], List[Tuple[OrderStrategy, Optional[str]]]]:
        """(maker segments, [(strategy, its maker segment or None)] for each strategy with on_clock), in
        registry order; rebuilt only when the registry holds other strategies."""
        strategies = tuple(self._strategy_registry.values())
        plan = self._clock_plan_cache
        if plan is None or plan[0] != strategies:
            makers = [s for s in strategies if isinstance(s, RestingMakerStrategy)]
            ticks = [
                (s, s.STRAT_NAME_SEGMENT if isinstance(s, RestingMakerStrategy) else None)
                for s in strategies if getattr(s, "on_clock", None) is not None
            ]
            plan = self._clock_plan_cache = (strategies, tuple(s.STRAT_NAME_SEGMENT for s in makers), ticks)
        return plan[1], plan[2]

    async def on_clock(self, now: float) -> None:
        """Give strategies that act on a schedule (resting orders) a regular turn."""
        segments, ticks = self._clock_plan()  # taken before any step runs: a step may add a strategy
        # One pass over the index for all resting-order strategies, instead of one each.
        started = self._started_index.get(
            self.monitor_service.active_orders, segments
        ) if self.monitor_service is not None else None
        for strategy, segment in ticks:
            if started is not None and segment is not None:
                await strategy.on_clock(now, started[segment])
            else:
                await strategy.on_clock(now)

    def forget_order(self, order: Dict[str, Any]) -> None:
        strategy = self._get_strategy_instance(order)
        forgetter = getattr(strategy, "forget_order", None)
        if forgetter is not None and order.get("id"):
            forgetter(order["id"])

    def retain_order_ids(self, order_ids) -> None:
        for strategy in self._strategy_registry.values():
            retain = getattr(strategy, "retain_order_ids", None)
            if retain is not None:
                retain(order_ids)

    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        """Check whether an order's configured trigger condition has fired."""
        return self._get_strategy_instance(order).check_trigger_condition(
            order,
            current_price,
            price_data_for_order,
        )

    def prepare_initial_order_dispatch(self, order: Dict[str, Any]) -> bool:
        strategy = self._get_strategy_instance(order)
        prepare = getattr(strategy, "prepare_initial_order_dispatch", None)
        if prepare is None:
            return True
        return bool(prepare(order, self.monitor_service.active_orders))

    async def promote_loaded_orders_for_condition(
        self, condition_id: str, price_data: Dict[str, Any]
    ) -> None:
        """Promote loaded orders according to their configured strategy."""
        by_token = self.monitor_service.active_orders.get(condition_id)
        if not by_token:
            return

        orders = [order for token_orders in by_token.values() for order in token_orders]
        for order in orders:
            if order.get("status") != "loaded":
                continue
            await self._get_strategy_instance(order).promote_loaded_order(
                order,
                price_data,
            )
