from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from _workers.services.common.order_utils import OrderUtils
from _workers.services.strategies.crypto_updown_strategy import CryptoUpDownStrategy
from _services.midpoint_acceleration import RollingMidpointAcceleration
from _services.updown_parameters import parse_snapshot


class CryptoUpDownV2Strategy(CryptoUpDownStrategy):
    """UpDown with a causal order-book midpoint acceleration gate."""

    STRAT_NAME = "crypto_updown_v2"
    STRAT_NAME_SEGMENT = "_crypto_updown_v2_"
    DEFAULT_ACCELERATION_HORIZON_SECONDS = 6
    DEFAULT_MIN_ACCELERATION_CENTS_PER_S2 = 0.0
    LEGACY_RESCUE_TRIGGER_REDUCTION_FACTOR = 0.9

    def __init__(self, monitor_service):
        super().__init__(monitor_service)
        self._midpoint_history: Dict[str, RollingMidpointAcceleration] = {}
        self._acceleration_gate: Dict[str, bool] = {}

    @staticmethod
    def _valid_midpoint_cents(
        price_data_for_order: Dict[str, Any]
    ) -> Optional[Decimal]:
        try:
            best_bid = Decimal(str(price_data_for_order.get("best_bid"))).quantize(
                Decimal("0.000001")
            )
            best_ask = Decimal(str(price_data_for_order.get("best_ask"))).quantize(
                Decimal("0.000001")
            )
        except (InvalidOperation, TypeError, ValueError):
            return None
        if (
            not best_bid.is_finite()
            or not best_ask.is_finite()
            or best_bid < 0
            or best_ask > 1
            or best_bid > best_ask
        ):
            return None
        return (best_bid + best_ask) * Decimal("50")

    def record_price_update(
        self,
        order: Dict[str, Any],
        price_data: Dict[str, Any],
        receipt_time: float,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Record one causal midpoint sample before promotion/trigger filtering."""
        order_id = str(order.get("id") or "")
        if not order_id:
            return

        expires_at = order.get("expires_at")
        expires_at_utc = (
            self.monitor_service._as_utc(expires_at)
            if expires_at is not None and self.monitor_service is not None
            else None
        )
        if not OrderUtils.monitor_window_started(
            expires_at_utc=expires_at_utc,
            monitor_interval=order.get("monitor_interval"),
            now_utc=now_utc or datetime.now(timezone.utc),
        ):
            self._midpoint_history.pop(order_id, None)
            self._acceleration_gate[order_id] = False
            return

        try:
            snapshot = parse_snapshot(order.get("updown_parameters"))
            if snapshot is not None and snapshot.get(
                "min_acceleration_cents_per_s2"
            ) is None:
                self._midpoint_history.pop(order_id, None)
                self._acceleration_gate[order_id] = True
                return
            horizon_raw = (
                (snapshot or {}).get("acceleration_horizon_seconds")
                or order.get("acceleration_horizon_seconds")
                or self.DEFAULT_ACCELERATION_HORIZON_SECONDS
            )
            horizon_number = Decimal(str(horizon_raw))
            if not horizon_number.is_finite():
                raise ValueError
            horizon = int(horizon_number)
            threshold_raw = (
                snapshot.get("min_acceleration_cents_per_s2")
                if snapshot is not None
                else order.get("min_acceleration_cents_per_s2")
            )
            threshold = Decimal(
                str(
                    self.DEFAULT_MIN_ACCELERATION_CENTS_PER_S2
                    if threshold_raw is None
                    else threshold_raw
                )
            )
            if (
                horizon < 1
                or horizon > 120
                or horizon_number != horizon
                or not threshold.is_finite()
                or threshold < 0
                or threshold > 100
            ):
                raise ValueError
            price_data_for_order = OrderUtils.get_price_by_token(
                price_data, order.get("token_id")
            )
        except (InvalidOperation, TypeError, ValueError):
            self._midpoint_history.pop(order_id, None)
            self._acceleration_gate[order_id] = False
            return

        midpoint = self._valid_midpoint_cents(price_data_for_order)
        if midpoint is None:
            self._midpoint_history.pop(order_id, None)
            self._acceleration_gate[order_id] = False
            return

        history = self._midpoint_history.get(order_id)
        if history is None or history.horizon != Decimal(horizon):
            history = RollingMidpointAcceleration(horizon)
            self._midpoint_history[order_id] = history
        history.record(receipt_time, midpoint)
        movement = history.movement(receipt_time)
        if movement is None:
            self._acceleration_gate[order_id] = False
            return
        velocity, acceleration = movement
        self._acceleration_gate[order_id] = velocity > 0 and acceleration >= threshold

    def forget_order(self, order_id: str) -> None:
        self._midpoint_history.pop(str(order_id), None)
        self._acceleration_gate.pop(str(order_id), None)

    def retain_order_ids(self, order_ids) -> None:
        active = {str(order_id) for order_id in order_ids if order_id}
        self._midpoint_history = {
            order_id: history
            for order_id, history in self._midpoint_history.items()
            if order_id in active
        }
        self._acceleration_gate = {
            order_id: allowed
            for order_id, allowed in self._acceleration_gate.items()
            if order_id in active
        }

    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        if not super().check_trigger_condition(
            order, current_price, price_data_for_order
        ):
            return False
        if bool(order.get("is_rescue")):
            return True
        snapshot = parse_snapshot(order.get("updown_parameters"))
        if snapshot is not None and snapshot.get(
            "min_acceleration_cents_per_s2"
        ) is None:
            return True
        return self._acceleration_gate.get(str(order.get("id") or ""), False)

    async def promote_loaded_order(
        self, order: Dict[str, Any], price_data: Dict[str, Any]
    ) -> None:
        """Wait for a complete, uncrossed BBO before fixing initial eligibility."""
        try:
            price_data_for_order = OrderUtils.get_price_by_token(
                price_data, order.get("token_id")
            )
        except (TypeError, ValueError):
            return
        if self._valid_midpoint_cents(price_data_for_order) is None:
            return
        await super().promote_loaded_order(order, price_data)
