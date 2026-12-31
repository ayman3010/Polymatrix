"""Authentication API endpoints for wallet-based authentication."""

from flask import Blueprint, jsonify, request
from _services.auth_service import auth_service
from _middleware.auth_middleware import require_auth, get_current_user

# Create Blueprint for auth routes
auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@auth_bp.route("/register", methods=["POST"])
def register():
    """
    Register a new user with email, password, wallet address, and encrypted credentials.
    Wallet signature is optional but recommended to prove wallet ownership.
    
    Request body:
        {
            "email": "user@example.com",
            "password": "<password>",
            "wallet_address": "0x...",
            "message": "Sign this message...",  // Optional, for wallet verification
            "signature": "0x...",  // Optional, for wallet verification
            "credentials": {  // Optional: only for live trading
                "private_key": "0x...",  // The CLOB API key, secret and passphrase are derived from it
                "funder_address": "0x...",  // Optional
                "signature_type": 2
            },
            "username": "optional_username"
        }
    
    Returns:
        {
            "user_id": "...",
            "wallet_address": "0x...",
            "username": "...",
            "email": "...",
            "access_token": "...",
            "refresh_token": "...",
            "token_type": "Bearer"
        }
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        email = data.get("email")
        password = data.get("password")
        wallet_address = data.get("wallet_address")
        message = data.get("message")
        signature = data.get("signature")
        credentials = data.get("credentials")
        username = data.get("username")
        
        # Validate required fields
        if not email:
            return jsonify({"error": "email is required"}), 400
        
        if not password:
            return jsonify({"error": "password is required"}), 400
        
        if not wallet_address:
            return jsonify({"error": "wallet_address is required"}), 400
        
        # Register user (wallet signature verification happens inside register_user if provided)
        result = auth_service.register_user(
            email=email,
            password=password,
            wallet_address=wallet_address,
            credentials=credentials,
            username=username,
            message=message,
            signature=signature
        )
        
        # Generate tokens for immediate use
        access_token = auth_service.generate_jwt_token(result['user_id'], result['wallet_address'], is_refresh=False)
        refresh_token = auth_service.generate_jwt_token(result['user_id'], result['wallet_address'], is_refresh=True)
        
        return jsonify({
            "user_id": result['user_id'],
            "wallet_address": result['wallet_address'],
            "username": result['username'],
            "email": result.get('email', email),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer"
        }), 201
    
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Registration failed", "message": str(e)}), 500


@auth_bp.route("/login", methods=["POST"])
def login():
    """
    Authenticate user via email and password and return JWT tokens.
    
    Request body:
        {
            "email": "user@example.com",
            "password": "<password>"
        }
    
    Returns:
        {
            "user_id": "...",
            "wallet_address": "0x...",
            "username": "...",
            "email": "...",
            "access_token": "...",
            "refresh_token": "...",
            "token_type": "Bearer"
        }
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        email = data.get("email")
        password = data.get("password")
        
        if not email or not password:
            return jsonify({
                "error": "Missing required fields",
                "message": "email and password are required"
            }), 400
        
        # Authenticate user
        result = auth_service.authenticate_user(email, password)
        
        if not result:
            return jsonify({
                "error": "Authentication failed",
                "message": "Invalid email or password"
            }), 401
        
        return jsonify(result), 200
    
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Login failed", "message": str(e)}), 500


@auth_bp.route("/refresh", methods=["POST"])
def refresh():
    """
    Refresh access token using refresh token.
    
    Request body:
        {
            "refresh_token": "..."
        }
    
    Returns:
        {
            "access_token": "...",
            "token_type": "Bearer"
        }
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        refresh_token = data.get("refresh_token")
        
        if not refresh_token:
            return jsonify({"error": "refresh_token is required"}), 400
        
        # Generate new access token
        result = auth_service.refresh_access_token(refresh_token)
        
        if not result:
            return jsonify({
                "error": "Invalid refresh token",
                "message": "The refresh token is invalid or has expired"
            }), 401
        
        return jsonify(result), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Token refresh failed", "message": str(e)}), 500


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """
    Log out: end the access token (Authorization header) and the refresh token (body) at once.
    No valid token is required, so a logout with an expired access token still ends the refresh token.

    Request body (optional):
        {"refresh_token": "..."}

    Returns:
        {"message": "Logged out successfully"}
    """
    try:
        auth_header = request.headers.get("Authorization") or ""
        access_token = auth_header.split(" ", 1)[1] if auth_header.lower().startswith("bearer ") else None
        refresh_token = (request.get_json(silent=True) or {}).get("refresh_token")
        auth_service.revoke_tokens(access_token, refresh_token)
        return jsonify({"message": "Logged out successfully"}), 200

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Logout failed", "message": str(e)}), 500


@auth_bp.route("/me", methods=["GET"])
@require_auth
def get_current_user_info():
    """
    Get current authenticated user information.
    
    Returns:
        {
            "user_id": "...",
            "wallet_address": "0x...",
            "profile_wallet": "0x... (proxy wallet with the Polymarket profile, else wallet_address)",
            "username": "...",
            "email": "..."
        }
    """
    try:
        user = get_current_user()
        
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        # The Polymarket profile and positions live on the proxy (funder) wallet when there is one.
        try:
            funder = auth_service.get_funder_address(user.get("id"))
        except Exception:
            funder = None
        return jsonify({
            "user_id": user.get("id"),
            "wallet_address": user.get("wallet_address"),
            "profile_wallet": funder or user.get("wallet_address"),
            "username": user.get("username"),
            "email": user.get("email")
        }), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to get user info", "message": str(e)}), 500


@auth_bp.route("/credentials", methods=["GET"])
@require_auth
def get_credentials_summary():
    """Every stored credential field: the wallet (funder) address, signature type and wallet type, whether each
    secret (private key, API key, secret, passphrase) holds a value, and the dates. Never a secret value.

    Returns:
        {"stored": false} or {"stored": true, "funder_address": "0x...", "signature_type": 3,
         "wallet_type": "Deposit Wallet", "private_key_set": true, "api_key_set": false, "api_secret_set": false,
         "api_passphrase_set": false, "created_at": "...", "updated_at": "..."}
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not found"}), 404
        summary = auth_service.credentials_summary(user['id'])
        return jsonify({"stored": False} if summary is None else {"stored": True, **summary}), 200
    except Exception as e:
        return jsonify({"error": "Failed to read credentials", "message": str(e)}), 500


@auth_bp.route("/credentials", methods=["PUT"])
@require_auth
def update_credentials():
    """
    Update user's CLOB credentials: only the fields given change.

    Request body:
        {
            "credentials": {
                "private_key": "0x...",     // Empty or missing: keep. A new key empties the API fields (derived)
                "api_key": "...", "api_secret": "...", "api_passphrase": "...",   // Empty or missing: keep
                "funder_address": "0x...",  // "" clears it; missing keeps it
                "signature_type": 3         // 0 EOA, 1 Proxy, 2 Safe, 3 Deposit Wallet
            }
        }
    The first save needs a private key.
    
    Returns:
        {
            "message": "Credentials updated successfully"
        }
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        data = request.get_json()
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        credentials = data.get("credentials")
        if not credentials:
            return jsonify({"error": "credentials are required"}), 400
        
        # Only the fields given change; an empty secret keeps the stored one.
        auth_service.update_credential_fields(user['id'], credentials)
        
        return jsonify({"message": "Credentials updated successfully"}), 200
    
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to update credentials", "message": str(e)}), 500


@auth_bp.route("/challenge", methods=["POST"])
def get_challenge():
    """
    Generate a challenge message for wallet signature verification (used during registration).
    
    Request body:
        {
            "wallet_address": "0x..."
        }
    
    Returns:
        {
            "message": "Sign this message...",
            "nonce": "..."
        }
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        wallet_address = data.get("wallet_address")
        
        if not wallet_address:
            return jsonify({"error": "wallet_address is required"}), 400
        
        # Generate challenge message
        message = auth_service.generate_challenge_message(wallet_address)
        
        # Extract nonce from message (for reference)
        import re
        nonce_match = re.search(r'Nonce: (\S+)', message)
        nonce = nonce_match.group(1) if nonce_match else None
        
        return jsonify({
            "message": message,
            "nonce": nonce
        }), 200
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to generate challenge", "message": str(e)}), 500
