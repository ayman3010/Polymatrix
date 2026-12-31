from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Dict, List, Optional

import logging

from _workers.services.common.order_utils import OrderUtils
from _workers.services.strategies.order_strategy import OrderStrategy
from _services.future_orders_service import future_orders_service
from _services.updown_parameters import parse_snapshot


logger = logging.getLogger(__name__)


class CryptoUpDownStrategy(OrderStrategy):
    """Trigger + loaded promotion logic (current behavior)."""

    STRAT_NAME = "crypto_updown"
    STRAT_NAME_SEGMENT = "_crypto_updown_"
    ORDER_TYPE = "market"
    LEGACY_RESCUE_TRIGGER_REDUCTION_FACTOR = 0.78
    # The order poll runs every 5 minutes and queues the window after a bot's last queued window, so a bot on
    # markets longer than 5 minutes would queue windows faster than it uses them. Queue a window only when it
    # starts at most this far ahead (or further ahead when the bot's rows load earlier than that).
    QUEUE_AHEAD_S = 1800

    @classmethod
    def queue_ahead_s(cls, monitor_interval: Optional[int], market_minutes: int) -> float:
        """How far ahead of now a window may start and still be queued.

        Rows load monitor_interval + 60 s before the window ends and the poll runs every 300 s, so a row must be
        queued more than (monitor_interval + 60 - window length) + 300 s before the window starts.
        """
        load_before_start = float(monitor_interval or 0) + 60 - 60 * market_minutes
        return max(float(cls.QUEUE_AHEAD_S), load_before_start + 360)

    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        order_id = order.get("id")
        trigger_price = float(order.get("trigger_price", 0))
        trigger_condition = order.get("trigger_condition", "above")

        try:
            spread = Decimal(str(price_data_for_order.get("spread"))).quantize(
                Decimal("0.000001")
            )
        except (InvalidOperation, TypeError, ValueError):
            return False
        snapshot = parse_snapshot(order.get("updown_parameters"))
        max_spread = Decimal(
            str(snapshot.get("max_spread_cents", 5) if snapshot else 5)
        ) / Decimal("100")
        if (
            not spread.is_finite()
            or spread < Decimal("0")
            or spread >= max_spread
        ):
            return False

        epsilon = self.monitor_service.TRIGGER_PRICE_EPSILON
        if trigger_condition == "above":
            return current_price + epsilon >= trigger_price
        if trigger_condition == "below":
            return current_price <= trigger_price + epsilon

        logger.warning(
            "Unknown trigger_condition: %s for order %s",
            trigger_condition,
            order_id,
        )
        return False

    async def promote_loaded_order(
        self,
        order: Dict[str, Any],
        price_data: Dict[str, Any],
    ) -> None:
        expires_at = order.get("expires_at")
        monitor_interval = order.get("monitor_interval")
        expires_at_utc = (
            self.monitor_service._as_utc(expires_at) if expires_at is not None else None
        )
        now_utc = datetime.now(timezone.utc)

        if not OrderUtils.monitor_window_started(
            expires_at_utc=expires_at_utc,
            monitor_interval=monitor_interval,
            now_utc=now_utc,
        ):
            return

        order_id = order.get("id")
        try:
            price_data_for_order = OrderUtils.get_price_by_token(
                price_data, order.get("token_id")
            )
            relevant_price = OrderUtils.get_price_by_side(price_data_for_order, order)
        except (TypeError, ValueError):
            return
        if (
            relevant_price is None
            or not math.isfinite(relevant_price)
            or relevant_price <= 0
            or relevant_price >= 1
        ):
            return

        initial_eligible = order.get("initial_eligible")
        if initial_eligible is False:
            return
        if initial_eligible is True:
            if not self.monitor_service._mark_order_as_started(
                order_id, float(relevant_price)
            ):
                return
            order["status"] = "started"
            order["current_price_snapshot"] = float(relevant_price)
            if self.monitor_service._loaded_orders_count > 0:
                self.monitor_service._loaded_orders_count -= 1
            return

        low_bound, high_bound = OrderUtils.extract_order_bounds(order)
        in_bounds = relevant_price > low_bound and relevant_price <= high_bound
        updated = self.monitor_service._record_updown_initial_eligibility(
            order_id,
            in_bounds,
            float(relevant_price),
        )
        if not updated:
            return

        order["initial_eligible"] = bool(updated.get("initial_eligible"))
        order["current_price_snapshot"] = float(relevant_price)
        order["status"] = updated.get("status", order.get("status"))
        if order["status"] == "started":
            if self.monitor_service._loaded_orders_count > 0:
                self.monitor_service._loaded_orders_count -= 1

    def expires_after_end_s(self, strat_name: str) -> int:
        """Seconds the orders live after the market end (subclasses with after-the-end rules override)."""
        return 0

    def rows_per_side(self, strat_name: str, updown_parameters: Optional[Dict[str, Any]]) -> int:
        """Rows made per side and window (one fill per row; subclasses that buy a side more than once override)."""
        return 1

    def generate_strategy_orders(self, strategy_row: Dict[str, Any]) -> None:
        """Create up/down future orders for a crypto up/down market (subclasses may override)."""
        user_id = strategy_row.get("user_id")
        strat_id = strategy_row.get("strat_instance_id")
        strat_name = str(strategy_row.get("strat_name") or "").strip().lower()
        expires_at = strategy_row.get("expire_dt")
        interval = strategy_row.get("monitor_interval")
        order_size_usdc = float(strategy_row.get("order_size_usdc") or 1.0)
        last_order_expires_at = strategy_row.get("last_order_expires_at")
        trigger_price = strategy_row.get("trigger_price")
        trigger_decrease = strategy_row.get("trigger_decrease")
        trigger_condition = strategy_row.get("trigger_condition")
        price_increase = strategy_row.get("price_increase")
        cutoff_interval = strategy_row.get("cutoff_interval")
        start_dt = strategy_row.get("start_dt")
        expire_dt = strategy_row.get("expire_dt")
        create_dt = strategy_row.get("create_dt")
        low_bound = strategy_row.get("low_bound")
        high_bound = strategy_row.get("high_bound")
        acceleration_horizon_seconds = strategy_row.get(
            "acceleration_horizon_seconds"
        )
        min_acceleration_cents_per_s2 = strategy_row.get(
            "min_acceleration_cents_per_s2"
        )
        updown_parameters = parse_snapshot(strategy_row.get("updown_parameters"))

        market_slug, _, market_minutes, market_expires_at, start_ts = self.define_market_props(
            last_order_expires_at,
            strat_name,
        )
        if start_ts - datetime.now(timezone.utc).timestamp() > self.queue_ahead_s(interval, market_minutes):
            return
        token_pair = self.define_market_tokens(market_slug)
        if token_pair is None:
            return
        yes_token, no_token = token_pair

        if expires_at and expires_at < market_expires_at:
            return

        for _ in range(self.rows_per_side(strat_name, updown_parameters)):
            future_orders_service.create_future_order(
                outcome="up",
                order_type=self.ORDER_TYPE,
                user_id=user_id,
                token_id=yes_token,
                side="BUY",
                order_size_usdc=order_size_usdc,
                market_slug=market_slug,
                trigger_price=trigger_price,
                low_bound=low_bound,
                high_bound=high_bound,    
                expires_at=market_expires_at,
                monitor_interval=interval,
                strat_name=strat_name,
                strat_id=strat_id,
                acceleration_horizon_seconds=acceleration_horizon_seconds,
                min_acceleration_cents_per_s2=min_acceleration_cents_per_s2,
                updown_parameters=updown_parameters,
                expires_after_end_s=self.expires_after_end_s(strat_name),
            )
            future_orders_service.create_future_order(
                outcome="down",
                order_type=self.ORDER_TYPE,
                user_id=user_id,
                token_id=no_token,
                side="BUY",
                order_size_usdc=order_size_usdc,
                market_slug=market_slug,
                trigger_price=trigger_price,
                low_bound=low_bound,
                high_bound=high_bound,
                expires_at=market_expires_at,
                monitor_interval=interval,
                strat_name=strat_name,
                strat_id=strat_id,
                acceleration_horizon_seconds=acceleration_horizon_seconds,
                min_acceleration_cents_per_s2=min_acceleration_cents_per_s2,
                updown_parameters=updown_parameters,
                expires_after_end_s=self.expires_after_end_s(strat_name),
            )

        logger.info(
            "Generated strategy orders for market %s for user %s with strat_name %s",
            market_slug,
            user_id,
            strat_name,
        )

    def post_order_execution_strategy_specifics(
        self,
        order_id: str,
        order: Dict[str, Any],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
    ) -> None:
        condition_id = order.get("condition_id")
        filled_token_id = order.get("token_id")
        strat_id = order.get("strat_id")
        market_slug = order.get("market_slug")

        if not condition_id or not filled_token_id or not strat_id or not market_slug:
            return

        snapshot = parse_snapshot(order.get("updown_parameters"))
        if snapshot is not None and not bool(snapshot.get("reversal_enabled", 1)):
            return
        updated_orders = future_orders_service.reduce_trigger_prices_for_market(
            strat_id=strat_id,
            market_slug=market_slug,
            condition_id=condition_id,
            filled_token_id=filled_token_id,
            exclude_order_id=order_id,
            trigger_reduction_factor=float(
                snapshot.get("reversal_multiplier", self.LEGACY_RESCUE_TRIGGER_REDUCTION_FACTOR)
                if snapshot is not None
                else self.LEGACY_RESCUE_TRIGGER_REDUCTION_FACTOR
            ),
            trigger_floor=float(
                snapshot.get("reversal_floor_cents", 70)
                if snapshot is not None
                else 70
            ) / 100,
            order_size_multiplier=float(
                snapshot.get("reversal_budget_multiplier", 1)
                if snapshot is not None
                else 1
            ),
        )

        if active_orders is None:
            return

        by_token = active_orders.get(condition_id)
        if not by_token:
            return

        updated_by_id = {
            updated_order.get("id"): updated_order
            for updated_order in updated_orders or []
            if updated_order.get("id")
        }
        for token_id, orders in by_token.items():
            if token_id == filled_token_id:
                continue

            for order_item in orders:
                updated_order = updated_by_id.get(order_item.get("id"))
                if not updated_order:
                    continue
                was_loaded = order_item.get("status") == "loaded"
                order_item["status"] = updated_order.get("status", "started")
                order_item["trigger_price"] = float(updated_order["trigger_price"])
                order_item["order_size_usdc"] = float(
                    updated_order["order_size_usdc"]
                )
                order_item["is_rescue"] = bool(updated_order.get("is_rescue"))
                if (
                    was_loaded
                    and order_item["status"] == "started"
                    and self.monitor_service is not None
                    and self.monitor_service._loaded_orders_count > 0
                ):
                    self.monitor_service._loaded_orders_count -= 1

    def prepare_initial_order_dispatch(
        self,
        order: Dict[str, Any],
        active_orders: Dict[str, Dict[str, List[Dict[str, Any]]]],
    ) -> bool:
        """Persist one-attempt semantics when canonical reversal is disabled."""
        snapshot = parse_snapshot(order.get("updown_parameters"))
        if snapshot is None or bool(snapshot.get("reversal_enabled", 1)):
            return True
        strat_id = order.get("strat_id")
        market_slug = order.get("market_slug")
        condition_id = order.get("condition_id")
        order_id = order.get("id")
        if not all((strat_id, market_slug, condition_id, order_id)):
            return False
        cancelled = future_orders_service.cancel_other_orders_for_market(
            strat_id=strat_id,
            market_slug=market_slug,
            condition_id=condition_id,
            exclude_order_id=order_id,
        )
        cancelled_ids = {row.get("id") for row in cancelled if row.get("id")}
        if not cancelled_ids:
            return True
        siblings = [
            sibling
            for token_orders in active_orders.get(condition_id, {}).values()
            for sibling in token_orders
            if sibling.get("id") in cancelled_ids
        ]
        for sibling in siblings:
            was_loaded = sibling.get("status") == "loaded"
            sibling["is_active"] = 0
            sibling["status"] = "cancelled"
            if self.monitor_service is not None:
                self.monitor_service._remove_order_from_index(
                    sibling["id"], sibling
                )
                if was_loaded and self.monitor_service._loaded_orders_count > 0:
                    self.monitor_service._loaded_orders_count -= 1
        return True
