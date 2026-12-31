"""Authentication and authorization middleware decorators for Flask routes."""

from functools import wraps
from flask import request, jsonify, g
from _services.auth_service import auth_service


def get_current_user():
    """
    Get the current authenticated user from Flask's g object.
    Should be called after @require_auth decorator.
    
    Returns:
        User dictionary or None
    """
    return getattr(g, 'current_user', None)


def get_clob_client():
    """
    Get CLOB client for current Flask request context.
    
    Returns authenticated client if user is logged in,
    unauthenticated client otherwise.
    
    This uses Flask's g object to cache the client for the duration
    of a single request, so it's only created once per request.
    
    Returns:
        TradingClient instance or None if not in request context
    """
    from _core.service_container import container
    return container.polymarket_api.get_clob_client_for_request()


def require_auth(f):
    """
    Decorator to require JWT authentication for a route.
    
    Usage:
        @app.route('/protected')
        @require_auth
        def protected_route():
            user = get_current_user()
            return jsonify(user)
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Get token from Authorization header
        auth_header = request.headers.get('Authorization')
        
        if not auth_header:
            return jsonify({
                'error': 'Missing authorization header',
                'message': 'Authorization header with Bearer token is required'
            }), 401
        
        # Extract token from "Bearer <token>" format
        try:
            token_type, token = auth_header.split(' ', 1)
            if token_type.lower() != 'bearer':
                raise ValueError("Invalid token type")
        except ValueError:
            return jsonify({
                'error': 'Invalid authorization header format',
                'message': 'Authorization header must be in format: Bearer <token>'
            }), 401
        
        # Verify token and get user
        user = auth_service.get_user_from_token(token)
        
        if not user:
            return jsonify({
                'error': 'Invalid or expired token',
                'message': 'The provided token is invalid or has expired'
            }), 401
        
        # Store user in Flask's g object for use in route handler
        g.current_user = user
        g.current_token = token
        
        return f(*args, **kwargs)
    
    return decorated_function


def require_wallet_ownership(f):
    """
    Decorator to ensure user can only access their own wallet's data.
    Should be used after @require_auth.
    
    Usage:
        @app.route('/wallet/<wallet_address>/data')
        @require_auth
        @require_wallet_ownership
        def get_wallet_data(wallet_address):
            # User can only access their own wallet
            return jsonify(data)
    
    Note: This decorator checks that the wallet_address parameter matches
    the authenticated user's wallet address.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Get current user (must be authenticated)
        user = get_current_user()
        if not user:
            return jsonify({
                'error': 'Authentication required',
                'message': 'User must be authenticated'
            }), 401
        
        # Check if wallet_address is in kwargs (from route parameter)
        wallet_address = kwargs.get('wallet_address')
        
        # Also check request JSON body for wallet_address
        if not wallet_address and request.is_json:
            wallet_address = request.json.get('wallet_address')
        
        # Also check query parameters
        if not wallet_address:
            wallet_address = request.args.get('wallet_address')
        
        if wallet_address:
            # Normalize addresses for comparison
            user_wallet = user.get('wallet_address', '').lower()
            requested_wallet = wallet_address.lower()
            
            if user_wallet != requested_wallet:
                return jsonify({
                    'error': 'Forbidden',
                    'message': 'You can only access your own wallet data'
                }), 403
        
        return f(*args, **kwargs)
    
    return decorated_function


def require_copy_trading_enabled(f):
    """
    Decorator to check if user has copy trading enabled.
    Should be used after @require_auth.
    
    Usage:
        @app.route('/copy-trading/traders')
        @require_auth
        @require_copy_trading_enabled
        def get_copy_traders():
            return jsonify(traders)
    
    Note: This is a placeholder - actual implementation would check
    user's copy trading configuration in the database.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Get current user (must be authenticated)
        user = get_current_user()
        if not user:
            return jsonify({
                'error': 'Authentication required',
                'message': 'User must be authenticated'
            }), 401
        
        # TODO: Check if user has copy trading enabled in database
        # For now, we'll assume all authenticated users can use copy trading
        # This can be enhanced to check a user configuration table
        
        return f(*args, **kwargs)
    
    return decorated_function
