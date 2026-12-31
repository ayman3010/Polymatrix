"""Future orders service for managing conditional orders that execute when price targets are reached."""

import logging
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from dotenv.main import logger
from _clients.market_assets import outcome_asset_ids
from _core.database_service import database_service
from _core.service_container import container
from _services.updown_parameters import snapshot_json


class FutureOrdersService:
    """Service for managing future orders (conditional orders that execute at target prices)."""
    
    def __init__(self):
        """Initialize the future orders service."""
        self.polymarket_api = container.polymarket_api
        self.market_service = container.market_service
        self.polymarket_api.set_future_orders_service(self)

    @staticmethod
    def _normalize_clob_amount(amount: Optional[Any]) -> Optional[Decimal]:
        """Normalize CLOB amounts to the six decimal places stored in the DB.

        The client can return already-normalized decimal strings like
        ``1.886791`` or integer-like base-unit strings like ``1886791``.
        Preserve decimal-form values as-is and only scale down large
        integer-like base-unit values.
        """
        if amount in (None, ""):
            return None
        try:
            raw_text = str(amount).strip()
            value = Decimal(raw_text)
            if not value.is_finite() or value < 0:
                return None
            if "." in raw_text or "e" in raw_text.lower():
                return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            if abs(value) >= Decimal("1000000"):
                value = value / Decimal("1000000")
            return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError):
            return None
    
    def _get_best_ask_price(self, token_id: str) -> Optional[float]:
        """Get the best (lowest) ask price from the order book for a token.
        
        Args:
            token_id: The token ID to get the order book for
            
        Returns:
            Best ask price as float (0-1 range), or None if no asks available or market not found
        """
        import logging
        logger = logging.getLogger(__name__)
        
        if not token_id or not token_id.strip():
            logger.warning(f"Invalid token_id provided: {token_id}")
            return None
        
        try:
            order_book = self.polymarket_api.get_order_book(token_id)
            asks = order_book.get("asks", [])
            
            if not asks:
                logger.debug(f"No asks available for token {token_id}")
                return None
            
            # Sort asks by price (ascending) and get the lowest (best) ask
            sorted_asks = sorted(asks, key=lambda x: float(x.get("price", 1.0)))
            best_ask = sorted_asks[0]
            
            return float(best_ask.get("price", 1.0))
        except ValueError as e:
            # Market not found or expired - this is expected for some markets
            logger.debug(f"Market not found or expired for token {token_id}: {e}")
            return None
        except Exception as e:
            logger.warning(f"Error getting best ask price for token {token_id}: {e}")
            return None
    
    def validate_trigger_price(self, token_id: str, trigger_price: float, trigger_condition: str) -> tuple[bool, Optional[str]]:
        """Validate that trigger price is above current best ask (for BUY orders).
        
        Args:
            token_id: The token ID
            trigger_price: The trigger price (0-1 range)
            trigger_condition: 'above' or 'below'
            
        Returns:
            Tuple of (is_valid, error_message)
        """
        import logging
        logger = logging.getLogger(__name__)

        if trigger_price is None:
            return True, None
        
        best_ask = self._get_best_ask_price(token_id)
        
        # If we can't get the current price (e.g., market expired or not yet active),
        # allow the order to be created but log a warning
        # This is acceptable for future orders on markets that may not be active yet
        if best_ask is None:
            logger.warning(f"Unable to fetch current market price for token {token_id}. Order will be created without price validation.")
            return True, None
        
        # For BUY orders with trigger_condition='above', trigger_price must be > best_ask
        # This ensures the order only executes when price moves up (momentum catching)
        if trigger_condition == "above":
            if trigger_price <= best_ask:
                return False, f"Trigger price ({trigger_price:.6f}) must be above current best ask ({best_ask:.6f})"
        
        # For SELL orders with trigger_condition='below', trigger_price must be < best_bid
        # (We'd need to get best bid for SELL orders, but for now focusing on BUY orders)
        
        return True, None
    
    def _fetch_market_metadata(
        self,
        market_slug: str,
        market_title: Optional[str],
        condition_id: Optional[str],
    ) -> tuple[datetime, Optional[str], Optional[str]]:
        """Fetch market data and return (expires_at, market_title, condition_id)."""
        if not market_slug:
            raise ValueError("market_slug is required")
        
        try:
            market_data = self.polymarket_api.get_market_by_slug(market_slug)
            end_date_str = market_data.get("endDate")
            
            if not end_date_str:
                raise ValueError(f"Market {market_slug} missing endDate field")
            
            expires_at = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
            
            if not market_title and market_data.get("question"):
                market_title = market_data.get("question")
            if not condition_id and market_data.get("conditionId"):
                condition_id = market_data.get("conditionId")
            
            return expires_at, market_title, condition_id
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error fetching market data for slug {market_slug}: {e}")
            raise ValueError(f"Failed to fetch market data: {str(e)}")

    def _normalize_and_validate_bounds(
        self,
        low_bound: Optional[float],
        high_bound: Optional[float],
    ) -> tuple[float, float]:
        """Apply defaults and validate low/high bounds."""
        if low_bound is None:
            low_bound = 0.0
        if high_bound is None:
            high_bound = 1.0
        if not (0.0 <= low_bound <= 1.0 and 0.0 <= high_bound <= 1.0):
            raise ValueError("low_bound and high_bound must be between 0 and 1")
        if low_bound > high_bound:
            raise ValueError("low_bound cannot be greater than high_bound")
        return low_bound, high_bound

    def _build_create_order_params(
        self,
        order_id: str,
        user_id: str,
        token_id: str,
        condition_id: Optional[str],
        market_slug: str,
        market_title: Optional[str],
        side: str,
        outcome: Optional[str],
        trigger_price: float,
        trigger_condition: str,
        order_size_usdc: float,
        order_type: str,
        limit_price: Optional[float],
        low_bound: float,
        high_bound: float,
        monitor_interval: Optional[int],
        expires_at: datetime,
        best_ask: Optional[float],
        strat_name: Optional[str],
        strat_id: Optional[str],
        acceleration_horizon_seconds: Optional[int] = None,
        min_acceleration_cents_per_s2: Optional[float] = None,
        is_rescue: bool = False,
        updown_parameters: Optional[Dict[str, Any]] = None,
    ) -> tuple[str, tuple]:
        """Return (query, params) for inserting a new future order."""
        query = """
            INSERT INTO future_orders (
                id, user_id, token_id, condition_id, market_slug, market_title,
                side, outcome, trigger_price, trigger_condition, order_size_usdc,
                order_type, limit_price, low_bound, high_bound, monitor_interval,
                is_active, status, expires_at,
                current_price_snapshot, last_price_check_at, strat_name, strat_id,
                acceleration_horizon_seconds, min_acceleration_cents_per_s2,
                is_rescue, updown_parameters, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s::jsonb, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            )
            RETURNING *
        """
        params = (
            order_id,
            user_id,
            token_id,
            condition_id,
            market_slug,
            market_title,
            side,
            outcome,
            Decimal(str(trigger_price)),
            trigger_condition,
            Decimal(str(order_size_usdc)),
            order_type,
            Decimal(str(limit_price)) if limit_price is not None else None,
            Decimal(str(low_bound)),
            Decimal(str(high_bound)),
            monitor_interval,
            1,  # is_active
            "pending",  # status
            expires_at,
            Decimal(str(best_ask)) if best_ask is not None else None,
            datetime.now(timezone.utc),
            strat_name,
            strat_id,
            acceleration_horizon_seconds,
            (
                Decimal(str(min_acceleration_cents_per_s2))
                if min_acceleration_cents_per_s2 is not None
                else None
            ),
            bool(is_rescue),
            snapshot_json(updown_parameters) if updown_parameters is not None else None,
        )
        return query, params
    
    def create_future_order(
        self,
        user_id: str,
        token_id: str,
        side: str,
        order_size_usdc: float,
        market_slug: str,
        trigger_price: float = 1.0,
        condition_id: Optional[str] = None,
        market_title: Optional[str] = None,
        outcome: Optional[str] = None,
        trigger_condition: str = "above",
        order_type: str = "market",
        limit_price: Optional[float] = None,
        expires_at: Optional[datetime] = None,
        low_bound: float = 0.0,
        high_bound: float = 1.0,
        monitor_interval: Optional[int] = None,
        strat_name: Optional[str] = None,
        strat_id: Optional[str] = None,
        acceleration_horizon_seconds: Optional[int] = None,
        min_acceleration_cents_per_s2: Optional[float] = None,
        is_rescue: bool = False,
        updown_parameters: Optional[Dict[str, Any]] = None,
        expires_after_end_s: int = 0,
    ) -> Dict[str, Any]:
        """Create a new future order.
        
        Args:
            user_id: User ID creating the order
            token_id: Token ID to trade
            side: 'BUY' or 'SELL'
            trigger_price: Price threshold that triggers the order (0-1 range)
            order_size_usdc: Order size in USDC
            market_slug: Market slug (required) - server fetches endDate from market data
            condition_id: Optional condition ID
            market_title: Optional market title
            outcome: Optional outcome ('Yes' or 'No')
            trigger_condition: 'above' or 'below' (default: 'above')
            order_type: 'market' or 'limit' (default: 'market')
            limit_price: Optional limit price if order_type is 'limit'
            expires_at: DEPRECATED - will be overridden by market endDate from market_slug
            strat_name: Optional strategy name
            expires_after_end_s: seconds the order lives after the market endDate (after-the-end rules)
            
        Note:
            The endDate is automatically fetched server-side using get_market_by_slug()
            and stored in the expires_at column. Client should NOT provide expires_at.
            
        Returns:
            Dictionary with created order data
            
        Raises:
            ValueError: If validation fails or market_slug is missing
        """
        if trigger_price is None:
            trigger_price = 1.0
        # Fetch market metadata (expires_at, market_title, condition_id)
        expires_at, market_title, condition_id = self._fetch_market_metadata(
            market_slug=market_slug,
            market_title=market_title,
            condition_id=condition_id,
        )
        if expires_after_end_s:
            expires_at = expires_at + timedelta(seconds=expires_after_end_s)
        
        # Validate trigger price
        is_valid, error_msg = self.validate_trigger_price(token_id, trigger_price, trigger_condition)
        if not is_valid:
            raise ValueError(error_msg)
        
        # Normalize and validate bounds
        low_bound, high_bound = self._normalize_and_validate_bounds(low_bound, high_bound)

        # Generate order ID
        order_id = str(uuid.uuid4())
        
        # Get current price snapshot
        best_ask = self._get_best_ask_price(token_id)
        
        # Build query and params
        query, params = self._build_create_order_params(
            order_id=order_id,
            user_id=user_id,
            token_id=token_id,
            condition_id=condition_id,
            market_slug=market_slug,
            market_title=market_title,
            side=side,
            outcome=outcome,
            trigger_price=trigger_price,
            trigger_condition=trigger_condition,
            order_size_usdc=order_size_usdc,
            order_type=order_type,
            limit_price=limit_price,
            low_bound=low_bound,
            high_bound=high_bound,
            monitor_interval=monitor_interval,
            expires_at=expires_at,
            best_ask=best_ask,
            strat_name=strat_name,
            strat_id=strat_id,
            acceleration_horizon_seconds=acceleration_horizon_seconds,
            min_acceleration_cents_per_s2=min_acceleration_cents_per_s2,
            is_rescue=is_rescue,
            updown_parameters=updown_parameters,
        )

        result = database_service.execute_query(query, params, fetch_one=True)
        
        if not result:
            raise Exception("Failed to create future order")
        
        # Convert Decimal to float for JSON serialization
        if isinstance(result.get("trigger_price"), Decimal):
            result["trigger_price"] = float(result["trigger_price"])
        if isinstance(result.get("order_size_usdc"), Decimal):
            result["order_size_usdc"] = float(result["order_size_usdc"])
        if isinstance(result.get("limit_price"), Decimal):
            result["limit_price"] = float(result["limit_price"]) if result.get("limit_price") else None
        if isinstance(result.get("current_price_snapshot"), Decimal):
            result["current_price_snapshot"] = float(result["current_price_snapshot"]) if result.get("current_price_snapshot") else None
        if isinstance(result.get("low_bound"), Decimal):
            result["low_bound"] = float(result["low_bound"])
        if isinstance(result.get("high_bound"), Decimal):
            result["high_bound"] = float(result["high_bound"])
        if isinstance(result.get("pnl"), Decimal):
            result["pnl"] = float(result["pnl"]) if result.get("pnl") is not None else None
        if isinstance(result.get("taking_amount"), Decimal):
            result["taking_amount"] = float(result["taking_amount"]) if result.get("taking_amount") is not None else None
        if isinstance(result.get("making_amount"), Decimal):
            result["making_amount"] = float(result["making_amount"]) if result.get("making_amount") is not None else None
        
        return result
    
    def get_user_future_orders(
        self,
        user_id: str,
        status: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Get all future orders for a user.
        
        Args:
            user_id: User ID
            status: Optional status filter ('pending', 'loaded', 'started', 'filled', 'cancelled', 'expired')
            is_active: Optional active filter (True/False)
            
        Returns:
            List of future order dictionaries
        """
        query = """
            SELECT *
            FROM future_orders
            WHERE user_id = %s
        """
        params = [user_id]
        
        if status is not None:
            if status == "pending":
                query += " AND status IN ('pending', 'loaded')"
            else:
                query += " AND status = %s"
                params.append(status)
        
        if is_active is not None:
            query += " AND is_active = %s"
            params.append(1 if is_active else 0)
        
        query += " ORDER BY created_at DESC"
        
        orders = database_service.execute_query(query, tuple(params), fetch_all=True)
        
        # Convert Decimal to float for JSON serialization
        for order in orders:
            if isinstance(order.get("trigger_price"), Decimal):
                order["trigger_price"] = float(order["trigger_price"])
            if isinstance(order.get("order_size_usdc"), Decimal):
                order["order_size_usdc"] = float(order["order_size_usdc"])
            if isinstance(order.get("limit_price"), Decimal):
                order["limit_price"] = float(order["limit_price"]) if order.get("limit_price") else None
            if isinstance(order.get("current_price_snapshot"), Decimal):
                order["current_price_snapshot"] = float(order["current_price_snapshot"]) if order.get("current_price_snapshot") else None
            if isinstance(order.get("triggered_price"), Decimal):
                order["triggered_price"] = float(order["triggered_price"]) if order.get("triggered_price") else None
            if isinstance(order.get("low_bound"), Decimal):
                order["low_bound"] = float(order["low_bound"])
            if isinstance(order.get("high_bound"), Decimal):
                order["high_bound"] = float(order["high_bound"])
            if isinstance(order.get("pnl"), Decimal):
                order["pnl"] = float(order["pnl"]) if order.get("pnl") is not None else None
            if isinstance(order.get("taking_amount"), Decimal):
                order["taking_amount"] = float(order["taking_amount"]) if order.get("taking_amount") is not None else None
            if isinstance(order.get("making_amount"), Decimal):
                order["making_amount"] = float(order["making_amount"]) if order.get("making_amount") is not None else None
        
        return orders or []
    
    def get_future_order(self, order_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Get a specific future order by ID.
        
        Args:
            order_id: Order ID
            user_id: Optional user ID to verify ownership
            
        Returns:
            Future order dictionary or None if not found
        """
        query = "SELECT * FROM future_orders WHERE id = %s"
        params = [order_id]
        
        if user_id:
            query += " AND user_id = %s"
            params.append(user_id)
        
        order = database_service.execute_query(query, tuple(params), fetch_one=True)
        
        if not order:
            return None
        
        # Convert Decimal to float for JSON serialization
        if isinstance(order.get("trigger_price"), Decimal):
            order["trigger_price"] = float(order["trigger_price"])
        if isinstance(order.get("order_size_usdc"), Decimal):
            order["order_size_usdc"] = float(order["order_size_usdc"])
        if isinstance(order.get("limit_price"), Decimal):
            order["limit_price"] = float(order["limit_price"]) if order.get("limit_price") else None
        if isinstance(order.get("current_price_snapshot"), Decimal):
            order["current_price_snapshot"] = float(order["current_price_snapshot"]) if order.get("current_price_snapshot") else None
        if isinstance(order.get("triggered_price"), Decimal):
            order["triggered_price"] = float(order["triggered_price"]) if order.get("triggered_price") else None
        if isinstance(order.get("low_bound"), Decimal):
            order["low_bound"] = float(order["low_bound"])
        if isinstance(order.get("high_bound"), Decimal):
            order["high_bound"] = float(order["high_bound"])
        if isinstance(order.get("pnl"), Decimal):
            order["pnl"] = float(order["pnl"]) if order.get("pnl") is not None else None
        if isinstance(order.get("taking_amount"), Decimal):
            order["taking_amount"] = float(order["taking_amount"]) if order.get("taking_amount") is not None else None
        if isinstance(order.get("making_amount"), Decimal):
            order["making_amount"] = float(order["making_amount"]) if order.get("making_amount") is not None else None
        
        return order
    
    def cancel_future_order(self, order_id: str, user_id: str) -> bool:
        """Cancel a future order.
        
        Args:
            order_id: Order ID
            user_id: User ID (must own the order)
            
        Returns:
            True if cancelled successfully, False otherwise
        """
        # Check if order exists and belongs to user
        order = self.get_future_order(order_id, user_id)
        if not order:
            return False
        
        # Only allow cancelling pre-trigger orders.
        if order.get("status") not in ("pending", "loaded"):
            return False
        
        # Update order status
        query = """
            UPDATE future_orders
            SET is_active = 0, status = 'cancelled', updated_at = CURRENT_TIMESTAMP
            WHERE id = %s AND user_id = %s
        """
        
        database_service.execute_query(query, (order_id, user_id))
        return True
    
    def update_pending_future_order(
        self,
        order_id: str,
        user_id: str,
        *,
        trigger_price: Optional[float] = None,
        order_size_usdc: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Allow a user to update trigger_price and/or order_size_usdc for a pending order.
        
        Args:
            order_id: Order ID
            user_id: User ID (must own the order)
            trigger_price: New trigger price in decimal (0-1 range), optional
            order_size_usdc: New order size in USDC, optional
        
        Returns:
            Updated order dictionary, or None if order not found / not editable.
        
        Raises:
            ValueError: If validation fails
        """
        # Nothing to update
        if trigger_price is None and order_size_usdc is None:
            return self.get_future_order(order_id, user_id)
        
        # Check if order exists and belongs to user
        order = self.get_future_order(order_id, user_id)
        if not order:
            return None
        
        # Only allow editing pre-trigger orders.
        if order.get("status") not in ("pending", "loaded"):
            return None
        
        updates = []
        params: list[Any] = []
        
        # Validate and prepare trigger_price
        if trigger_price is not None:
            try:
                trigger_price_val = float(trigger_price)
            except (TypeError, ValueError):
                raise ValueError("trigger_price must be a valid number")
            
            if not (0.0 <= trigger_price_val <= 1.0):
                raise ValueError("trigger_price must be between 0 and 1")
            
            token_id = order.get("token_id")
            trigger_condition = order.get("trigger_condition") or "above"
            
            is_valid, error_msg = self.validate_trigger_price(
                token_id=token_id,
                trigger_price=trigger_price_val,
                trigger_condition=trigger_condition,
            )
            if not is_valid:
                raise ValueError(error_msg)
            
            updates.append("trigger_price = %s")
            params.append(Decimal(str(trigger_price_val)))
        
        # Validate and prepare order_size_usdc
        if order_size_usdc is not None:
            try:
                size_val = float(order_size_usdc)
            except (TypeError, ValueError):
                raise ValueError("order_size_usdc must be a valid number")
            
            if size_val <= 0:
                raise ValueError("order_size_usdc must be greater than 0")
            
            updates.append("order_size_usdc = %s")
            params.append(Decimal(str(size_val)))
        
        if not updates:
            # Should not happen, but return current order for safety
            return self.get_future_order(order_id, user_id)
        
        updates.append("updated_at = CURRENT_TIMESTAMP")
        set_clause = ", ".join(updates)
        
        query = f"""
            UPDATE future_orders
            SET {set_clause}
            WHERE id = %s AND user_id = %s AND status IN ('pending', 'loaded')
        """
        params.extend([order_id, user_id])
        
        database_service.execute_query(query, tuple(params))
        
        # Return fresh copy of the order
        return self.get_future_order(order_id, user_id)
    
    def update_future_order_status(
        self,
        order_id: str,
        status: str,
        triggered_at: Optional[datetime] = None,
        triggered_price: Optional[float] = None,
        order_id_clob: Optional[str] = None,
        trade_hash: Optional[str] = None,
        taking_amount: Optional[Any] = None,
        making_amount: Optional[Any] = None,
        fee_usdc: Optional[float] = None,
        rebate_usdc: Optional[float] = None,
        liquidity: Optional[str] = None,
        fill_time_source: Optional[str] = None,
        from_failed: bool = False,
    ) -> bool:
        """Update future order status (used by execution service).
        
        Args:
            order_id: Order ID
            status: New status ('filled', 'failed', 'cancelled', 'expired', etc.)
            triggered_at: Optional timestamp metadata
            triggered_price: Optional price metadata
            order_id_clob: Optional CLOB order ID (None keeps the stored id: a status change never erases it)
            trade_hash: Optional trade hash
            taking_amount: Optional CLOB taking amount in base units
            making_amount: Optional CLOB making amount in base units
            fee_usdc: Optional taker fee in making_amount (paper and live taker fills)
            rebate_usdc: Optional maker rebate taken off making_amount (paper fills)
            liquidity: Optional 'maker' (resting fill) or 'taker'
            fill_time_source: How a maker fill's triggered_at was measured
            from_failed: Book a fill ('filled' only) on a live row that is 'failed': the reconcile after a
                restart found that the order of the row filled after all.
            
        Returns:
            True if updated successfully, False otherwise
        """

        with_fees = fee_usdc is not None or rebate_usdc is not None or liquidity is not None
        closed = ("'filled', 'cancelled', 'expired'" if from_failed and status == "filled"
                  else "'filled', 'failed', 'cancelled', 'expired'")
        fee_columns = "fee_usdc = %s, rebate_usdc = %s, liquidity = %s," if with_fees else ""
        source_column = "fill_time_source = %s," if fill_time_source is not None else ""
        query = f"""
            UPDATE future_orders AS fo
            SET status = %s,
                triggered_at = %s,
                triggered_price = %s,
                order_id = COALESCE(%s, fo.order_id),
                polymarket_order_id = COALESCE(%s, fo.polymarket_order_id),
                trade_hash = %s,
                taking_amount = %s,
                making_amount = %s,
                {fee_columns}
                {source_column}
                updated_at = CURRENT_TIMESTAMP
            WHERE fo.id = %s
              AND fo.status NOT IN ({closed})
              AND (
                  NOT EXISTS (
                      SELECT 1 FROM strategy_instance si
                      WHERE si.strat_instance_id = fo.strat_id
                        AND si.live_trading = FALSE
                  )
                  OR fo.status = 'executing'
              )
            RETURNING fo.id
        """
        
        params = (
            status,
            triggered_at,
            Decimal(str(triggered_price)) if triggered_price is not None else None,
            order_id_clob,
            order_id_clob,
            trade_hash,
            self._normalize_clob_amount(taking_amount),
            self._normalize_clob_amount(making_amount),
            *((
                None if fee_usdc is None else self._normalize_clob_amount(f"{fee_usdc:.6f}"),
                None if rebate_usdc is None else self._normalize_clob_amount(f"{rebate_usdc:.6f}"),
                liquidity,
            ) if with_fees else ()),
            *((fill_time_source,) if fill_time_source is not None else ()),
            order_id,
        )

        try:
            return bool(database_service.execute_query(query, params, fetch_one=True))
        except Exception as exc:
            if fill_time_source is not None and getattr(exc, "pgcode", None) == "42703" and "fill_time_source" in str(exc):
                logger.warning("Fill timestamp source column missing; saving fill %s without provenance", order_id)
                return self.update_future_order_status(
                    order_id, status, triggered_at=triggered_at, triggered_price=triggered_price,
                    order_id_clob=order_id_clob, trade_hash=trade_hash, taking_amount=taking_amount,
                    making_amount=making_amount, fee_usdc=fee_usdc, rebate_usdc=rebate_usdc,
                    liquidity=liquidity, from_failed=from_failed,
                )
            # Before migration 019 the fee columns are missing; the fill itself must still save.
            if not with_fees or getattr(exc, "pgcode", None) != "42703":
                raise
            logger.warning("Fee columns missing (run migration 019); saving fill %s without them", order_id)
            return self.update_future_order_status(
                order_id,
                status,
                triggered_at=triggered_at,
                triggered_price=triggered_price,
                order_id_clob=order_id_clob,
                trade_hash=trade_hash,
                taking_amount=taking_amount,
                making_amount=making_amount,
                fill_time_source=fill_time_source,
                from_failed=from_failed,
            )

    def set_trade_hash(self, order_id: str, trade_hash: str) -> bool:
        """Store the settlement hash of a saved live fill, found after the fill (it is not overwritten)."""
        return bool(database_service.execute_query(
            "UPDATE future_orders SET trade_hash = %s WHERE id = %s AND trade_hash IS NULL RETURNING id",
            (trade_hash, order_id),
            fetch_one=True,
        ))

    def claim_paper_order(self, order_id: str, require_unexpired: bool = True) -> Optional[Dict[str, Any]]:
        """Atomically claim an eligible paper order before reading its book.

        Resting (maker) fills pass require_unexpired=False: they matched inside the window
        and can be booked just after it closes.
        """
        return database_service.execute_query(
            """
            UPDATE future_orders AS fo
            SET status = 'executing', updated_at = CURRENT_TIMESTAMP
            FROM strategy_instance AS si
            WHERE fo.id = %s
              AND fo.strat_id = si.strat_instance_id
              AND fo.user_id = si.user_id
              AND si.live_trading = FALSE
              AND si.is_active = 1
              AND fo.status = 'started'
              AND fo.is_active = 1
              AND (NOT %s OR fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
            RETURNING fo.*
            """,
            (order_id, require_unexpired),
            fetch_one=True,
        )

    def claim_live_order(self, order_id: str) -> bool:
        """Atomically mark an open live order 'executing' just before its post, so a second trigger, or the
        monitor after a restart between the post and its result, never sends it again. A bot switched to paper or
        deactivated since its mode was read does not post."""
        return bool(database_service.execute_query(
            """
            UPDATE future_orders AS fo
            SET status = 'executing', updated_at = CURRENT_TIMESTAMP
            WHERE fo.id = %s
              AND fo.status = 'started'
              AND fo.is_active = 1
              AND (fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
              AND NOT EXISTS (
                  SELECT 1 FROM strategy_instance si
                  WHERE si.strat_instance_id = fo.strat_id
                    AND (si.live_trading IS NOT TRUE OR COALESCE(si.is_active, 0) <> 1)
              )
            RETURNING fo.id
            """,
            (order_id,),
            fetch_one=True,
        ))

    # The claim of claim_live_order, the bot row and (with a stop loss) its open positions, in one statement on
    # the live lane: one round trip before the sign in place of the mode read, the stop-loss view and the claim.
    # All CTEs read the same snapshot, so the bot values are the ones the claim was checked against.
    _CLAIM_LIVE_CHECKED_SQL = """
        WITH bot AS (
            SELECT si.live_trading, si.is_active, si.stop_loss, si.strat_pnl
            FROM strategy_instance AS si
            WHERE si.strat_instance_id = %s
        ), claimed AS (
            UPDATE future_orders AS fo
            SET status = 'executing', updated_at = CURRENT_TIMESTAMP
            WHERE fo.id = %s
              AND fo.status = 'started'
              AND fo.is_active = 1
              AND (fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)
              AND NOT EXISTS (
                  SELECT 1 FROM strategy_instance si
                  WHERE si.strat_instance_id = fo.strat_id
                    AND (si.live_trading IS NOT TRUE OR COALESCE(si.is_active, 0) <> 1)
              )
            RETURNING fo.id
        ), positions AS (
            SELECT fo.token_id, fo.taking_amount, fo.making_amount, fo.expires_at
            FROM future_orders AS fo, bot
            WHERE bot.stop_loss > 0
              AND fo.strat_id = %s
              AND fo.status = 'filled'
              AND fo.pnl IS NULL
              AND fo.taking_amount IS NOT NULL
              AND fo.making_amount IS NOT NULL
              AND (fo.order_id LIKE 'paper-%%' OR ({held}))
        )
        SELECT EXISTS (SELECT 1 FROM claimed) AS claimed,
               EXISTS (SELECT 1 FROM bot) AS bot_found,
               bot.live_trading, bot.is_active, bot.stop_loss, bot.strat_pnl,
               COALESCE((SELECT json_agg(json_build_object(
                             'token_id', p.token_id, 'taking_amount', p.taking_amount,
                             'making_amount', p.making_amount, 'expires_at', p.expires_at))
                         FROM positions AS p), '[]'::json) AS positions
        FROM (SELECT 1) AS one
        LEFT JOIN bot ON TRUE
        """

    def claim_live_order_checked(self, order_id: str, strat_id: str) -> Optional[Dict[str, Any]]:
        """claim_live_order and the inputs of the stop-loss check in one round trip (live lane).

        Claims the row exactly as claim_live_order does (status 'executing'), and returns the bot's mode and
        stop-loss inputs read in the same statement: {"claimed", "live_trading", "is_active", "stop_loss",
        "strat_pnl", "positions": [{"token_id", "shares", "cost"}]} (positions as stop_loss_view, only when the
        stop loss is above 0). None when the bot is unknown and nothing was claimed; a claimed row of an
        unknown bot returns live_trading None. A caller that does not send after a claim (stop loss reached,
        or a bot not live) gives the row back with release_claimed_order."""
        row = database_service.execute_query(
            self._CLAIM_LIVE_CHECKED_SQL.format(held=self._LIVE_BUY_HELD_SQL),
            (strat_id, order_id, strat_id),
            fetch_one=True,
            lane="live",
        )
        return self._claim_checked_result(row)

    @staticmethod
    def _claim_checked_result(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        claimed = bool(row.get("claimed"))
        if not row.get("bot_found") and not claimed:
            return None
        positions = row.get("positions") or []
        if isinstance(positions, str):
            positions = json.loads(positions)
        stop_loss = row.get("stop_loss")
        live_trading = row.get("live_trading")
        return {
            "claimed": claimed,
            "live_trading": None if live_trading is None else bool(live_trading),
            "is_active": bool(row.get("is_active")),
            "stop_loss": None if stop_loss is None else float(stop_loss),
            "strat_pnl": float(row.get("strat_pnl") or 0.0),
            # The CLOB books a BUY as making USDC (the cost, fee included) and taking shares.
            "positions": [FutureOrdersService._position(p) for p in positions],
        }

    def mark_resting_placement(self, order_id: str, clob_order_id: str) -> bool:
        """Store the CLOB id of a live resting bid on its row (polymarket_order_id; the status stays). The
        stop and the expiry then know that the row may have a bid on the book or a matched size."""
        if not clob_order_id or str(clob_order_id).startswith("paper-"):
            return False
        return bool(database_service.execute_query(
            """
            UPDATE future_orders
            SET polymarket_order_id = %s, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s AND status IN ('pending', 'loaded', 'started')
            RETURNING id
            """,
            (clob_order_id, order_id),
            fetch_one=True,
        ))

    def live_rows_to_reconcile(self) -> List[Dict[str, Any]]:
        """Live rows whose result the DB does not know, for the reconcile after a restart, of the last 24 h (an
        older row was checked at the restarts before, and each check polls the exchange for 60 s): 'executing'
        rows of a bot that is not paper (claimed before its post; it may have no CLOB id yet), and 'failed'
        rows with a CLOB id (an error after the answer: the order may have filled). Each row
        is the full row, its bot's live_trading and clob_order_id (order_id, else polymarket_order_id)."""
        rows = database_service.execute_query(
            """
            SELECT fo.*, si.live_trading,
                   COALESCE(NULLIF(fo.order_id, ''), NULLIF(fo.polymarket_order_id, '')) AS clob_order_id
            FROM future_orders AS fo
            LEFT JOIN strategy_instance AS si ON si.strat_instance_id = fo.strat_id
            WHERE si.live_trading IS DISTINCT FROM FALSE
              AND COALESCE(fo.order_id, '') NOT LIKE 'paper-%%'
              AND fo.updated_at > CURRENT_TIMESTAMP - INTERVAL '24 hours'
              AND (
                  fo.status = 'executing'
                  OR (fo.status = 'failed'
                      AND COALESCE(fo.order_id, fo.polymarket_order_id) IS NOT NULL)
              )
            ORDER BY fo.updated_at
            """,
            fetch_all=True,
        )
        return list(rows or [])

    def release_claimed_order(self, order_id: str) -> bool:
        """Return a claimed order (paper or live) to 'started' after a no-match, as a live FAK no-match leaves it."""
        return bool(
            database_service.execute_query(
                """
                UPDATE future_orders
                SET status = 'started', updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND status = 'executing'
                RETURNING id
                """,
                (order_id,),
                fetch_one=True,
            )
        )

    def update_trigger_price(self, market_slug: str, trigger_price: float) -> bool:

        query = """
            UPDATE future_orders
            SET trigger_price = %s
            WHERE market_slug = %s
        """
        
        database_service.execute_query(query, (trigger_price, market_slug))
        return True

    @staticmethod
    def settlement_prices_from_market(market: Dict[str, Any]) -> Optional[List[tuple[str, Decimal]]]:
        """Token prices of 0 or 1 once Gamma has closed the market."""
        if market.get("closed") is not True:
            return None
        tokens = outcome_asset_ids(market)
        prices = market.get("outcomePrices") or []
        try:
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            if isinstance(prices, str):
                prices = json.loads(prices)
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(tokens, (list, tuple))
            or not isinstance(prices, (list, tuple))
            or not tokens
            or len(tokens) != len(prices)
            or any(not token or isinstance(token, (bool, dict, list)) for token in tokens)
            or len({str(token) for token in tokens}) != len(tokens)
        ):
            return None
        settled: List[tuple[str, Decimal]] = []
        for token, raw_price in zip(tokens, prices):
            try:
                price = Decimal(str(raw_price))
            except (InvalidOperation, TypeError, ValueError):
                return None
            if not price.is_finite() or price not in (0, 1):
                return None
            settled.append((str(token), price))
        if sum(price for _, price in settled) != 1:
            return None
        return settled

    def live_stake_since(self, strat_id: str, utc_day: str) -> float:
        """USDC notional (the fee not counted) of a bot's live BUY fills since the start of `utc_day` (YYYY-MM-DD,
        UTC), plus its live BUY rows still 'executing' (sent or about to be, result not known) at their reserved
        size (order_size_usdc), so a restart keeps the stake of the orders in flight."""
        start = datetime.strptime(utc_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        row = database_service.execute_query(
            """
            SELECT COALESCE(SUM(CASE WHEN fo.status = 'filled'
                                     THEN fo.making_amount - COALESCE(fo.fee_usdc, 0)
                                     ELSE fo.order_size_usdc END), 0) AS spent
            FROM future_orders AS fo
            WHERE fo.strat_id = %s
              AND UPPER(COALESCE(fo.side, 'BUY')) = 'BUY'
              AND (
                  (fo.status = 'filled'
                   AND fo.order_id IS NOT NULL
                   AND fo.order_id NOT LIKE 'paper-%%'
                   AND fo.triggered_at >= %s)
                  OR (fo.status = 'executing'
                      AND COALESCE(fo.order_id, '') NOT LIKE 'paper-%%'
                      AND EXISTS (SELECT 1 FROM strategy_instance AS si
                                  WHERE si.strat_instance_id = fo.strat_id AND si.live_trading = TRUE)
                      AND COALESCE(fo.triggered_at, fo.updated_at) >= %s)
              )
            """,
            (strat_id, start, start),
            fetch_one=True,
        )
        return float((row or {}).get("spent") or 0.0)

    def stop_loss_view(self, strat_id: str) -> Optional[Dict[str, Any]]:
        """The bot's stop loss, whether it is active, its settled PnL and its open positions (BUY fills not
        settled yet and not exited by a live SELL; a SELL's PnL the redemption loop books), for the total-PnL
        stop: {"stop_loss", "is_active", "strat_pnl", "positions": [{"token_id", "shares", "cost"}]}. None when
        the bot is unknown; the positions are not read for a bot without a stop loss."""
        bot = database_service.execute_query(
            "SELECT stop_loss, strat_pnl, is_active FROM strategy_instance WHERE strat_instance_id = %s",
            (strat_id,),
            fetch_one=True,
        )
        if not bot:
            return None
        view = {
            "stop_loss": None if bot.get("stop_loss") is None else float(bot["stop_loss"]),
            "is_active": bool(bot.get("is_active")),
            "strat_pnl": float(bot.get("strat_pnl") or 0.0),
            "positions": [],
        }
        if view["stop_loss"] is None or view["stop_loss"] <= 0:
            return view
        rows = database_service.execute_query(
            f"""
            SELECT fo.token_id, fo.taking_amount, fo.making_amount, fo.expires_at
            FROM future_orders AS fo
            WHERE fo.strat_id = %s
              AND fo.status = 'filled'
              AND fo.pnl IS NULL
              AND fo.taking_amount IS NOT NULL
              AND fo.making_amount IS NOT NULL
              AND (fo.order_id LIKE 'paper-%%' OR ({self._LIVE_BUY_HELD_SQL}))
            """,
            (strat_id,),
            fetch_all=True,
        )
        view["positions"] = [self._position(row) for row in rows or []]
        return view

    @staticmethod
    def _position(row: Dict[str, Any]) -> Dict[str, Any]:
        """An open position of the stop-loss inputs. The CLOB books a BUY as making USDC (the cost, fee included)
        and taking shares. `ends_at` is the end of the row's window (epoch s; None when not known)."""
        ends = row.get("expires_at")
        if isinstance(ends, str):
            try:
                ends = datetime.fromisoformat(ends)
            except ValueError:
                ends = None
        if isinstance(ends, datetime):
            ends = (ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)).timestamp()
        else:
            ends = None
        return {"token_id": str(row.get("token_id")), "shares": float(row["taking_amount"]),
                "cost": float(row["making_amount"]), "ends_at": ends}

    # A row with a live resting bid (its CLOB id, see mark_resting_placement): the bid may rest on the book
    # or have matched shares that are not booked yet.
    _LIVE_RESTING_SQL = """
        fo.polymarket_order_id IS NOT NULL AND fo.polymarket_order_id NOT LIKE 'paper-%%'
        AND NOT EXISTS (
            SELECT 1 FROM strategy_instance AS rs
            WHERE rs.strat_instance_id = fo.strat_id AND rs.live_trading = FALSE
        )"""

    def stop_strategy(self, strat_id: str) -> List[str]:
        """Deactivate a bot at once: is_active 0, and every row of it that has not traded is cancelled, so the
        rows already made for the next windows send nothing. A linked twin stops in the same statement (the pair
        runs the same windows). Returns the cancelled row ids. A row with a live resting bid is not cancelled
        (its fill must still book); stop_strategy_with_resting also returns those rows."""
        return self.stop_strategy_with_resting(strat_id)["cancelled"]

    def stop_strategy_with_resting(self, strat_id: str) -> Dict[str, List[Any]]:
        """stop_strategy, and the rows it did not cancel because they hold a live resting bid:
        {"cancelled": [row ids], "live_resting": [{"row_id", "clob_order_id"}]}. Cancel those bids on the
        exchange; the rows stay 'started', so their fills can still be booked."""
        from _services import bot_twins

        ids = bot_twins.pair_ids(strat_id, create=False)
        # The log row is written only when this statement stopped a bot: the UPDATE's WHERE is checked again
        # after a concurrent stop of the twin, so two stops in the same window log once.
        log_sql, log_params = bot_twins.event_cte("stop_loss", strat_id, ids, changed="stopped")
        marks = bot_twins.placeholders(ids)
        rows = database_service.execute_query(
            f"""
            WITH stopped AS (
                UPDATE strategy_instance SET is_active = 0
                WHERE strat_instance_id IN ({marks}) AND is_active IS DISTINCT FROM 0
                RETURNING strat_instance_id
            ), cancelled AS (
                UPDATE future_orders AS fo
                SET is_active = 0,
                    status = 'cancelled',
                    updated_at = CURRENT_TIMESTAMP
                WHERE fo.strat_id IN ({marks})
                  AND fo.status IN ('pending', 'loaded', 'started')
                  AND NOT ({self._LIVE_RESTING_SQL})
                RETURNING fo.id
            ), resting AS (
                SELECT fo.id, fo.polymarket_order_id
                FROM future_orders AS fo
                WHERE fo.strat_id IN ({marks})
                  AND fo.status IN ('pending', 'loaded', 'started')
                  AND ({self._LIVE_RESTING_SQL})
            ){log_sql}
            SELECT id, NULL AS clob_order_id, 'cancelled' AS kind FROM cancelled
            UNION ALL
            SELECT id, polymarket_order_id, 'live_resting' FROM resting
            """,
            (*ids, *ids, *ids, *log_params),
            fetch_all=True,
        )
        # The P&L chart ends each stopped bot at this time (bot_run, migration 043).
        try:
            from _services.bot_runs import close_bot_run
            for bot_id in ids:
                close_bot_run(bot_id, database_service.execute_query)
        except Exception:
            logger.exception("Could not record the stop of bot %s", strat_id)
        out: Dict[str, List[Any]] = {"cancelled": [], "live_resting": []}
        for r in rows or []:
            if r.get("kind") == "live_resting":
                out["live_resting"].append({"row_id": str(r["id"]), "clob_order_id": r.get("clob_order_id")})
            else:
                out["cancelled"].append(str(r["id"]))
        return out

    def settle_resolved_orders(self) -> int:
        """Write PnL for expired paper fills and live BUY fills from the public resolution (Gamma), the same way
        for both modes. No redemption: the redemption loop still claims live winnings (and sets PnL of the live
        fills this does not cover: a SELL, and a BUY on a token the user also sold live, which was not held to
        the resolution)."""
        rows = database_service.execute_query(
            f"""
            SELECT DISTINCT market_slug
            FROM future_orders AS fo
            WHERE status = 'filled'
              AND pnl IS NULL
              AND (order_id LIKE 'paper-%%' OR ({self._LIVE_BUY_HELD_SQL}))
              AND market_slug IS NOT NULL
              AND expires_at IS NOT NULL
              AND expires_at < CURRENT_TIMESTAMP
            """,
            fetch_all=True,
        )
        token_prices: List[tuple[str, Decimal]] = []
        for row in rows or []:
            slug = row.get("market_slug")
            if not slug:
                continue
            try:
                market = self.polymarket_api.get_market_by_slug(slug)
            except Exception as exc:
                logger.warning("Settlement could not load %s: %s", slug, exc)
                continue
            prices = self.settlement_prices_from_market(market or {})
            if not prices:
                continue
            logger.info("Settling fills for %s", slug)
            token_prices.extend(prices)
        if not token_prices:
            return 0
        self.update_pnl_for_token_prices(token_prices, resolved_market=True)
        return len(token_prices)

    # A live BUY fill held to the resolution: no filled live SELL of the same user on the same token.
    # ('%%' is the escaped '%' of a query with params; run without params it stays '%%', which LIKE reads as '%'.)
    _LIVE_BUY_HELD_SQL = """
        fo.order_id IS NOT NULL AND UPPER(COALESCE(fo.side, 'BUY')) = 'BUY'
        AND NOT EXISTS (
            SELECT 1 FROM future_orders AS s
            WHERE s.user_id = fo.user_id AND s.token_id = fo.token_id AND s.status = 'filled'
              AND UPPER(COALESCE(s.side, 'BUY')) = 'SELL' AND s.order_id NOT LIKE 'paper-%%'
        )"""

    def update_pnl_for_token_prices(
        self, token_prices: List[tuple[str, Any]], *, resolved_market: bool = False
    ) -> bool:
        """Set realized PnL once for filled orders matching resolved token prices.

        resolved_market: prices of a closed market (Gamma): expired paper fills and live BUY fills. Else the
        redemption loop's prices: live fills only. pnl = shares x price - USDC paid is a BUY's PnL; the CLOB
        books a live SELL the other way round (makes shares, takes USDC), so the market path leaves it out."""
        if not token_prices:
            return False

        values_sql: List[str] = []
        params: List[Any] = []
        unique_prices: Dict[str, Decimal] = {}
        bad: set = set()

        # A token with a price other than 0 or 1 (a redeemable position can show a mid price) or two different
        # prices is skipped, so the other tokens of the batch still get their PnL.
        for token_id, price in token_prices:
            if not token_id or token_id in bad:
                continue
            try:
                resolved_price = Decimal(str(price))
            except ArithmeticError:
                resolved_price = Decimal("NaN")
            if not resolved_price.is_finite() or resolved_price not in (0, 1) or (
                    token_id in unique_prices and unique_prices[token_id] != resolved_price):
                logging.getLogger(__name__).warning("PnL update skips token %s: settlement price %r", token_id, price)
                bad.add(token_id)
                unique_prices.pop(token_id, None)
                continue
            unique_prices[token_id] = resolved_price

        for token_id, price in unique_prices.items():
            values_sql.append("(%s, %s)")
            params.extend((token_id, price))

        if not values_sql:
            return False

        row_filter = (
            f"AND fo.expires_at < CURRENT_TIMESTAMP AND (fo.order_id LIKE 'paper-%%' OR ({self._LIVE_BUY_HELD_SQL}))"
            if resolved_market
            else "AND (fo.order_id IS NULL OR fo.order_id NOT LIKE 'paper-%%')"
        )
        query = f"""
            WITH price_map(token_id, price) AS (
                VALUES {", ".join(values_sql)}
            )
            UPDATE future_orders AS fo
            SET pnl = (fo.taking_amount * price_map.price) - fo.making_amount,
                updated_at = CURRENT_TIMESTAMP
            FROM price_map
            WHERE fo.token_id = price_map.token_id
              AND fo.status = 'filled'
              AND fo.pnl IS NULL
              AND fo.making_amount IS NOT NULL
              AND fo.taking_amount IS NOT NULL
              {row_filter}
        """

        database_service.execute_query(query, tuple(params))
        return True

    async def update_pnl_for_token_prices_async(
        self, token_prices: List[tuple[str, Any]]
    ) -> bool:
        """Same as ``update_pnl_for_token_prices`` but runs the DB work in a thread pool."""
        return await asyncio.to_thread(self.update_pnl_for_token_prices, token_prices)
    
    def reduce_trigger_prices_for_market(
        self,
        strat_id: Optional[str],
        market_slug: Optional[str],
        condition_id: str,
        filled_token_id: str,
        exclude_order_id: str,
        trigger_reduction_factor: Optional[float] = None,
        trigger_floor: float = 0.70,
        order_size_multiplier: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Arm and adjust opposite orders for the filled strategy market."""
        from _core.order_constants import (
            ORDER_SIZE_USDC_INCREASE_FACTOR,
            TRIGGER_PRICE_REDUCTION_FACTOR,
        )

        reduction_factor = (
            TRIGGER_PRICE_REDUCTION_FACTOR
            if trigger_reduction_factor is None
            else trigger_reduction_factor
        )
        size_multiplier = (
            ORDER_SIZE_USDC_INCREASE_FACTOR
            if order_size_multiplier is None
            else order_size_multiplier
        )

        if not strat_id or not market_slug or not condition_id or not filled_token_id:
            return []

        query = """
            UPDATE future_orders
            SET trigger_price = GREATEST(trigger_price * %s, %s),
                order_size_usdc = order_size_usdc * %s,
                status = 'started',
                is_rescue = TRUE,
                updated_at = CURRENT_TIMESTAMP
            WHERE condition_id = %s
              AND strat_id = %s
              AND market_slug = %s
              AND token_id != %s
              AND id != %s
              AND is_active = 1
              AND status IN ('loaded', 'started')
              AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)
            RETURNING id, status, trigger_price, order_size_usdc, is_rescue
        """
        rows = database_service.execute_query(
            query,
            (
                reduction_factor,
                trigger_floor,
                size_multiplier,
                condition_id,
                strat_id,
                market_slug,
                filled_token_id,
                exclude_order_id,
            ),
            fetch_all=True,
        )
        return list(rows or [])

    def cancel_other_orders_for_market(
        self,
        *,
        strat_id: str,
        market_slug: str,
        condition_id: str,
        exclude_order_id: str,
    ) -> List[Dict[str, Any]]:
        """Durably prevent another purchase after a no-reversal first attempt."""
        rows = database_service.execute_query(
            """
            UPDATE future_orders
            SET is_active = 0,
                status = 'cancelled',
                updated_at = CURRENT_TIMESTAMP
            WHERE strat_id = %s
              AND market_slug = %s
              AND condition_id = %s
              AND id != %s
              AND is_active = 1
              AND status IN ('pending', 'loaded', 'started')
            RETURNING id
            """,
            (strat_id, market_slug, condition_id, exclude_order_id),
            fetch_all=True,
        )
        return list(rows or [])

# Singleton instance
future_orders_service = FutureOrdersService()
