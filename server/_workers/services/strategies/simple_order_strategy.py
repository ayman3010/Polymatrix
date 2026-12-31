from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

import logging

from _workers.services.common.order_utils import OrderUtils
from _workers.services.strategies.order_strategy import OrderStrategy


logger = logging.getLogger(__name__)


class SimpleOrderStrategy(OrderStrategy):
    """Basic trigger + bounds promotion strategy with no order generation."""

    STRAT_NAME = "simple_order"

    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        order_id = order.get("id")
        trigger_price = float(order.get("trigger_price", 0))
        trigger_condition = order.get("trigger_condition", "above")

        if price_data_for_order.get("spread", 0) >= 0.1:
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
        price_data_for_order = OrderUtils.get_price_by_token(
            price_data, order.get("token_id")
        )
        relevant_price = OrderUtils.get_price_by_side(price_data_for_order, order)
        if relevant_price is None:
            return

        low_bound, high_bound = OrderUtils.extract_order_bounds(order)
        in_bounds = relevant_price > low_bound and relevant_price <= high_bound
        if in_bounds:
            if not self.monitor_service._mark_order_as_started(
                order_id, float(relevant_price)
            ):
                return
            order["status"] = "started"
            order["current_price_snapshot"] = float(relevant_price)
            if self.monitor_service._loaded_orders_count > 0:
                self.monitor_service._loaded_orders_count -= 1
            return

        if self.monitor_service._cancel_order_if_loaded(order_id):
            self.monitor_service._remove_order_from_index(order_id, order)
            if self.monitor_service._loaded_orders_count > 0:
                self.monitor_service._loaded_orders_count -= 1

    def generate_strategy_orders(self, strategy_row: Dict[str, Any]) -> None:
        pass
