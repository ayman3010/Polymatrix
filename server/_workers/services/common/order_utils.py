from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import math
from typing import Any, Dict, Optional, Tuple


class OrderUtils:
    """Pure helper methods for order price/bounds calculations."""

    @staticmethod
    def extract_order_bounds(order: Dict[str, Any]) -> Tuple[float, float]:
        low_raw = order.get("low_bound")
        high_raw = order.get("high_bound")
        low_bound = 0.0 if low_raw is None else float(low_raw)
        high_bound = 1.0 if high_raw is None else float(high_raw)
        return low_bound, high_bound

    @staticmethod
    def get_price_by_side(
        price_data: Dict[str, Any], order: Dict[str, Any]
    ) -> Optional[float]:
        side = str(order.get("side") or "BUY").upper()
        if side not in {"BUY", "SELL"}:
            return None
        raw = price_data.get("best_ask" if side == "BUY" else "best_bid")
        try:
            price = float(raw)
        except (TypeError, ValueError):
            return None
        return price if math.isfinite(price) and 0 < price < 1 else None

    @staticmethod
    def get_price_by_token(
        price_data: Dict[str, Any], order_token_id: str
    ) -> Dict[str, Any]:
        out = dict(price_data)
        if str(order_token_id) != str(out.get("asset_id", "")):
            orig_bid = out.get("best_bid")
            orig_ask = out.get("best_ask")
            out["best_bid"] = 1.0 - float(orig_ask) if orig_ask is not None else None
            out["best_ask"] = 1.0 - float(orig_bid) if orig_bid is not None else None
        return out

    @staticmethod
    def monitor_window_started(
        expires_at_utc: datetime | None,
        monitor_interval: int | None,
        now_utc: datetime,
    ) -> bool:
        """True once the monitoring window has started (UTC inputs)."""
        if expires_at_utc is None:
            return True
        if monitor_interval is None:
            return True
        return now_utc >= expires_at_utc - timedelta(seconds=int(monitor_interval))

    @staticmethod
    def normalize_order_numeric_fields(order: Dict[str, Any]) -> None:
        """Normalize Decimal fields to float for JSON serialization (in-place)."""
        if isinstance(order.get("trigger_price"), Decimal):
            order["trigger_price"] = float(order["trigger_price"])
        if isinstance(order.get("order_size_usdc"), Decimal):
            order["order_size_usdc"] = float(order["order_size_usdc"])
        if isinstance(order.get("limit_price"), Decimal):
            order["limit_price"] = float(order["limit_price"]) if order.get("limit_price") else None
        if isinstance(order.get("current_price_snapshot"), Decimal):
            order["current_price_snapshot"] = (
                float(order["current_price_snapshot"])
                if order.get("current_price_snapshot")
                else None
            )
        if isinstance(order.get("low_bound"), Decimal):
            order["low_bound"] = float(order["low_bound"])
        if isinstance(order.get("high_bound"), Decimal):
            order["high_bound"] = float(order["high_bound"])
