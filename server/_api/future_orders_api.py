"""API route handlers for future orders endpoints."""

from datetime import datetime
from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth, get_current_user
from _services.future_orders_service import future_orders_service


future_orders_bp = Blueprint("future_orders", __name__, url_prefix="/api/future-orders")


def _optional_float(value, default: float) -> float:
    """Coerce JSON body value to float; missing, null, or '' use default."""
    if value is None or value == "":
        return default
    return float(value)


@future_orders_bp.route("", methods=["POST"])
@require_auth
def create_future_order():
    """Create a new future order.
    
    Request body:
        - token_id: str (required)
        - side: str (required) - 'BUY' or 'SELL'
        - trigger_price: float (required) - Price threshold (0-1 range)
        - order_size_usdc: float (required) - Order size in USDC
        - market_slug: str (required) - Market slug (server fetches endDate from market data)
        - condition_id: str (optional)
        - market_title: str (optional)
        - outcome: str (optional) - 'Yes' or 'No'
        - trigger_condition: str (optional) - 'above' or 'below' (default: 'above')
        - order_type: str (optional) - 'market' or 'limit' (default: 'market')
        - limit_price: float (optional) - Required if order_type is 'limit'
        - low_bound: float (optional) - Lower bound of price band (0-1, default 0)
        - high_bound: float (optional) - Upper bound of price band (0-1, default 1)
        - monitor_interval: int (optional) - Window in seconds before expiry during which the order is monitored (NULL = always)
        - strat_name: str (optional) - Strategy-specific runtime key, e.g. `5min_crypto_model_btcusdt`
    
    Note: The endDate is automatically fetched server-side using get_market_by_slug()
    and stored in expires_at. Client should NOT provide expires_at.
    
    Returns:
        JSON response with created order data
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        
        user_id = user.get("id")
        data = request.get_json()
        if not isinstance(data, dict):
            return jsonify({"error": "Request body is required"}), 400

        # Validate required fields (reject missing key or JSON null)
        required_fields = ["token_id", "side", "trigger_price", "order_size_usdc", "market_slug"]
        for field in required_fields:
            if field not in data or data[field] is None:
                return jsonify({"error": f"Missing required field: {field}"}), 400
        if not str(data.get("token_id", "")).strip() or not str(data.get("market_slug", "")).strip():
            return jsonify({"error": "token_id and market_slug must be non-empty strings"}), 400

        # Validate side
        side = data.get("side").upper()
        if side not in ["BUY", "SELL"]:
            return jsonify({"error": "side must be 'BUY' or 'SELL'"}), 400
        
        # Parse trigger price
        try:
            trigger_price = float(data.get("trigger_price"))
            if not (0 <= trigger_price <= 1):
                return jsonify({"error": "trigger_price must be between 0 and 1"}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "trigger_price must be a valid number"}), 400
        
        # Parse order size
        try:
            order_size_usdc = float(data.get("order_size_usdc"))
            if order_size_usdc <= 0:
                return jsonify({"error": "order_size_usdc must be greater than 0"}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "order_size_usdc must be a valid number"}), 400
        
        # Parse optional fields
        trigger_condition = data.get("trigger_condition", "above")
        if trigger_condition not in ["above", "below"]:
            return jsonify({"error": "trigger_condition must be 'above' or 'below'"}), 400
        
        order_type = data.get("order_type", "market")
        if order_type not in ["market", "limit"]:
            return jsonify({"error": "order_type must be 'market' or 'limit'"}), 400
        
        limit_price = None
        if order_type == "limit":
            limit_price = data.get("limit_price")
            if limit_price is None:
                return jsonify({"error": "limit_price is required when order_type is 'limit'"}), 400
            try:
                limit_price = float(limit_price)
                if not (0 <= limit_price <= 1):
                    return jsonify({"error": "limit_price must be between 0 and 1"}), 400
            except (ValueError, TypeError):
                return jsonify({"error": "limit_price must be a valid number"}), 400

        # Parse bounds (optional; omit/null/empty → DB defaults via service)
        try:
            low_bound = _optional_float(data.get("low_bound"), 0.0)
            high_bound = _optional_float(data.get("high_bound"), 1.0)
        except (ValueError, TypeError):
            return jsonify({"error": "low_bound and high_bound must be valid numbers"}), 400
        if not (0.0 <= low_bound <= 1.0 and 0.0 <= high_bound <= 1.0):
            return jsonify({"error": "low_bound and high_bound must be between 0 and 1"}), 400
        if low_bound > high_bound:
            return jsonify({"error": "low_bound cannot be greater than high_bound"}), 400

        # Parse monitor_interval (optional; omit/null/'' → None)
        monitor_interval = data.get("monitor_interval")
        if monitor_interval is not None and monitor_interval != "":
            try:
                monitor_interval = int(monitor_interval)
                if monitor_interval <= 0:
                    return jsonify({"error": "monitor_interval must be a positive integer when provided"}), 400
            except (ValueError, TypeError):
                return jsonify({"error": "monitor_interval must be a valid integer"}), 400
        else:
            monitor_interval = None
        
        # Note: expires_at is NOT accepted from client - it's fetched from market data
        # If client provides expires_at, it will be ignored
        
        # Create order
        try:
            order = future_orders_service.create_future_order(
                user_id=user_id,
                token_id=data.get("token_id"),
                side=side,
                trigger_price=trigger_price,
                order_size_usdc=order_size_usdc,
                market_slug=data.get("market_slug"),  # Required field - used to fetch endDate
                condition_id=data.get("condition_id"),
                market_title=data.get("market_title"),
                outcome=data.get("outcome"),
                trigger_condition=trigger_condition,
                order_type=order_type,
                limit_price=limit_price,
                expires_at=None,  # Will be set from market endDate
                low_bound=low_bound,
                high_bound=high_bound,
                monitor_interval=monitor_interval,
                strat_name=data.get("strat_name"),
                strat_id=data.get("strat_id"),
            )
            
            return jsonify(order), 201
        
        except ValueError as e:
            # Validation error from service
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({"error": f"Failed to create future order: {str(e)}"}), 500
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Internal server error"}), 500


@future_orders_bp.route("", methods=["GET"])
@require_auth
def get_future_orders():
    """Get all future orders for the authenticated user.
    
    Query parameters:
        - status: str (optional) - Filter by status
        - is_active: bool (optional) - Filter by active status
    
    Returns:
        JSON response with list of orders
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        
        user_id = user.get("id")
        
        # Parse query parameters
        status = request.args.get("status")
        is_active = request.args.get("is_active")
        if is_active is not None:
            is_active = is_active.lower() in ["true", "1", "yes"]
        
        orders = future_orders_service.get_user_future_orders(
            user_id=user_id,
            status=status,
            is_active=is_active,
        )
        
        return jsonify(orders), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch future orders"}), 500


@future_orders_bp.route("/<order_id>", methods=["GET"])
@require_auth
def get_future_order(order_id):
    """Get a specific future order by ID.
    
    Args:
        order_id: Order ID
    
    Returns:
        JSON response with order data
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        
        user_id = user.get("id")
        
        order = future_orders_service.get_future_order(order_id, user_id)
        
        if not order:
            return jsonify({"error": "Order not found"}), 404
        
        return jsonify(order), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch order"}), 500


@future_orders_bp.route("/<order_id>", methods=["DELETE"])
@require_auth
def cancel_future_order(order_id):
    """Cancel a future order.
    
    Args:
        order_id: Order ID
    
    Returns:
        JSON response with cancellation result
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        
        user_id = user.get("id")
        
        success = future_orders_service.cancel_future_order(order_id, user_id)
        
        if not success:
            return jsonify({"error": "Order not found or cannot be cancelled"}), 404
        
        return jsonify({"success": True, "message": "Order cancelled"}), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to cancel order"}), 500


@future_orders_bp.route("/<order_id>", methods=["PATCH"])
@require_auth
def update_future_order(order_id):
    """Update editable fields on a pending future order.
    
    Allows the user to adjust:
      - trigger_price (decimal 0-1 range)
      - order_size_usdc
    
    Only pending orders owned by the authenticated user can be updated.
    
    Request body (all fields optional, at least one required):
        - trigger_price: float (0-1 range)
        - order_size_usdc: float (> 0)
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        
        user_id = user.get("id")
        data = request.get_json(silent=True) or {}
        
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON body"}), 400
        
        raw_trigger_price = data.get("trigger_price")
        raw_order_size = data.get("order_size_usdc")
        
        if raw_trigger_price is None and raw_order_size is None:
            return jsonify({"error": "At least one of trigger_price or order_size_usdc must be provided"}), 400
        
        trigger_price = None
        order_size_usdc = None
        
        if raw_trigger_price is not None:
            try:
                trigger_price = float(raw_trigger_price)
            except (TypeError, ValueError):
                return jsonify({"error": "trigger_price must be a valid number"}), 400
        
        if raw_order_size is not None:
            try:
                order_size_usdc = float(raw_order_size)
            except (TypeError, ValueError):
                return jsonify({"error": "order_size_usdc must be a valid number"}), 400
        
        try:
            order = future_orders_service.update_pending_future_order(
                order_id=order_id,
                user_id=user_id,
                trigger_price=trigger_price,
                order_size_usdc=order_size_usdc,
            )
        except ValueError as e:
            # Validation errors from service
            return jsonify({"error": str(e)}), 400
        
        if not order:
            return jsonify({"error": "Order not found or cannot be updated"}), 404
        
        return jsonify(order), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to update order"}), 500
