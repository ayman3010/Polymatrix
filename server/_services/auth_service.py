"""Authentication service for email/password authentication with wallet ownership verification."""

import base64
import hashlib
import threading
import os
import re
import uuid
import jwt
import time
import bcrypt
from datetime import datetime, timedelta
from typing import Optional, Dict, Any
from pathlib import Path
from dotenv import load_dotenv
from eth_account import Account
from eth_account.messages import encode_defunct, _hash_eip191_message
import psycopg2
from psycopg2.extras import RealDictCursor
from _core.encryption_service import encryption_service

# user_id -> (monotonic time read, user row or None): the user lookup of get_user_from_token.
_USER_CACHE: Dict[str, Any] = {}
_USER_CACHE_TTL_S = 60.0

# SHA-256 of every token ended by a logout, until the token expires. The table keeps the list across
# restarts; this set (loaded once) keeps the per-request check off the database.
_REVOKED_TOKENS: set = set()
_REVOKED_LOADED = False
_REVOKED_LOCK = threading.Lock()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load_revoked_tokens() -> None:
    global _REVOKED_LOADED
    if _REVOKED_LOADED:
        return
    with _REVOKED_LOCK:
        if _REVOKED_LOADED:
            return
        from _core.database_service import database_service
        database_service.execute_query(
            "CREATE TABLE IF NOT EXISTS revoked_tokens ("
            " token_hash TEXT PRIMARY KEY, expires_at TIMESTAMP NOT NULL)"
        )
        database_service.execute_query("DELETE FROM revoked_tokens WHERE expires_at < NOW() AT TIME ZONE 'UTC'")
        rows = database_service.execute_query("SELECT token_hash FROM revoked_tokens", fetch_all=True) or []
        _REVOKED_TOKENS.update(row["token_hash"] for row in rows)
        _REVOKED_LOADED = True


API_CREDENTIAL_FIELDS = ("api_key", "api_secret", "api_passphrase")
WALLET_TYPES = {0: "EOA", 1: "Proxy", 2: "Safe", 3: "Deposit Wallet"}
SECRET_FIELDS = ("private_key",) + API_CREDENTIAL_FIELDS
GCM_TAG_BYTES = 16


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _holds_value(stored: Optional[str]) -> bool:
    """True when a stored "<iv>:<ciphertext>" (or a bare ciphertext) encrypts a non-empty value."""
    if not stored:
        return False
    ciphertext = stored.split(":", 1)[1] if ":" in stored else stored
    try:
        return len(base64.b64decode(ciphertext)) > GCM_TAG_BYTES
    except (ValueError, TypeError):
        return True


def trading_credentials(credentials: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Check the CLOB credentials of a user; None when no private key is given (no live trading).

    Only the private key is needed: the order client derives the CLOB API key, secret and passphrase
    from it. A stored API key is kept when the user gives one; an empty value means "derive".
    """
    credentials = credentials or {}
    private_key = str(credentials.get("private_key") or "").strip()
    if not private_key:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", private_key):
        private_key = "0x" + private_key
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", private_key):
        raise ValueError(
            "The private key must be 0x and 64 hex characters. A value of 42 characters is a wallet address."
        )
    funder = str(credentials.get("funder_address") or "").strip() or None
    if funder and not re.fullmatch(r"0x[0-9a-fA-F]{40}", funder):
        raise ValueError("The funder address must be 0x and 40 hex characters.")
    signature_type = credentials.get("signature_type")
    signature_type = 2 if signature_type in (None, "") else int(signature_type)
    if signature_type not in (0, 1, 2, 3):
        raise ValueError("The signature type must be 0, 1, 2 or 3.")
    cleaned = {"private_key": private_key, "funder_address": funder, "signature_type": signature_type}
    for field in API_CREDENTIAL_FIELDS:
        cleaned[field] = str(credentials.get(field) or "").strip()
    return cleaned


# Load environment variables from .dbenv or .env file at module level
dbenv_path = Path(__file__).parent.parent.parent / '.dbenv'
env_path = Path(__file__).parent.parent.parent / '.env'
if dbenv_path.exists():
    load_dotenv(dotenv_path=dbenv_path)
elif env_path.exists():
    load_dotenv(dotenv_path=env_path)


class AuthService:
    """Service for email/password authentication, JWT token management, and wallet signature verification."""
    
    _instance = None
    _lock = None
    
    def __new__(cls):
        if cls._instance is None:
            import threading
            cls._lock = threading.Lock()
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(AuthService, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance
    
    def _initialize(self):
        """Initialize JWT configuration from environment variables."""
        if self._initialized:
            return
        
        # JWT configuration
        self.jwt_secret = os.getenv('JWT_SECRET_KEY')
        if not self.jwt_secret:
            raise ValueError(
                "JWT_SECRET_KEY environment variable is required. "
                "Generate a strong random key: "
                "python -c 'import secrets; print(secrets.token_urlsafe(32))'"
            )
        
        self.jwt_algorithm = os.getenv('JWT_ALGORITHM', 'HS256')
        self.jwt_expiration = int(os.getenv('JWT_EXPIRATION', '86400'))  # 24 hours default
        # 30 days; each refresh issues a new refresh token, so a session in use does not end.
        self.jwt_refresh_expiration = int(os.getenv('JWT_REFRESH_EXPIRATION', '2592000'))
        
        # EIP-712 domain for message signing
        self.eip712_domain = {
            "name": "Polymarket Copy Trading",
            "version": "1",
            "chainId": 1,  # Ethereum mainnet
        }
        
        # Database connection helper
        self._get_db_connection = self._create_db_connection_helper()
        
        self._initialized = True
    
    def _create_db_connection_helper(self):
        """Create database connection helper function."""
        from pathlib import Path
        from dotenv import load_dotenv
        
        # Load environment variables
        dbenv_path = Path(__file__).parent.parent.parent / '.dbenv'
        env_path = Path(__file__).parent.parent.parent / '.env'
        if dbenv_path.exists():
            load_dotenv(dotenv_path=dbenv_path)
        elif env_path.exists():
            load_dotenv(dotenv_path=env_path)
        
        def get_connection():
            database_url = os.getenv('DATABASE_URL')
            if not database_url:
                # Try individual components
                db_config = {
                    'host': os.getenv('PGHOST'),
                    'port': os.getenv('PGPORT', '5432'),
                    'database': os.getenv('PGDATABASE'),
                    'user': os.getenv('PGUSER'),
                    'password': os.getenv('PGPASSWORD'),
                }
                if not all(db_config.values()):
                    raise ValueError(
                        "Missing database credentials. Set DATABASE_URL or individual PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD"
                    )
                return psycopg2.connect(**db_config, connect_timeout=5)
            else:
                return psycopg2.connect(database_url, connect_timeout=5)
        
        return get_connection
    
    def generate_challenge_message(self, wallet_address: str, nonce: Optional[str] = None) -> str:
        """
        Generate a challenge message for EIP-712 signature verification.
        
        Args:
            wallet_address: The wallet address to generate challenge for
            nonce: Optional nonce for replay protection (if None, generates timestamp-based)
        
        Returns:
            Challenge message string
        """
        if nonce is None:
            nonce = str(int(time.time() * 1000))  # Timestamp in milliseconds
        
        message = f"Sign this message to authenticate with Polymarket Copy Trading.\n\nWallet: {wallet_address}\nNonce: {nonce}\n\nThis request will not trigger a blockchain transaction or cost any gas fees."
        return message
    
    def verify_wallet_signature(self, wallet_address: str, message: str, signature: str) -> bool:
        """
        Verify EIP-712 wallet signature.
        
        Args:
            wallet_address: Expected wallet address (checksummed)
            message: The original message that was signed
            signature: Hex-encoded signature (0x...)
        
        Returns:
            True if signature is valid, False otherwise
        """
        try:
            from web3 import Web3
            # Normalize wallet address to checksum format
            wallet_address = Web3.to_checksum_address(wallet_address)
            
            # Encode message in EIP-191 format
            message_hash = encode_defunct(text=message)
            
            # Recover address from signature
            recovered_address = Account.recover_message(message_hash, signature=signature)
            
            # Compare addresses (case-insensitive comparison)
            return recovered_address.lower() == wallet_address.lower()
        
        except Exception as e:
            # Log error but don't expose details
            print(f"Signature verification failed: {e}")
            return False
    
    def generate_jwt_token(self, user_id: str, wallet_address: str, is_refresh: bool = False) -> str:
        """
        Generate a JWT token for a user.
        
        Args:
            user_id: User ID from database
            wallet_address: Wallet address
            is_refresh: If True, generate refresh token with longer expiration
        
        Returns:
            JWT token string
        """
        if not self._initialized:
            self._initialize()
        
        expiration = self.jwt_refresh_expiration if is_refresh else self.jwt_expiration
        exp_time = datetime.utcnow() + timedelta(seconds=expiration)
        
        payload = {
            'user_id': user_id,
            'wallet_address': wallet_address,
            'exp': exp_time,
            'iat': datetime.utcnow(),
            'type': 'refresh' if is_refresh else 'access',
            'jti': uuid.uuid4().hex,
        }
        
        token = jwt.encode(payload, self.jwt_secret, algorithm=self.jwt_algorithm)
        return token
    
    def verify_jwt_token(self, token: str) -> Optional[Dict[str, Any]]:
        """
        Verify and decode a JWT token.
        
        Args:
            token: JWT token string
        
        Returns:
            Decoded payload if valid, None otherwise
        """
        if not self._initialized:
            self._initialize()
        
        try:
            payload = jwt.decode(token, self.jwt_secret, algorithms=[self.jwt_algorithm])
            _load_revoked_tokens()
            if _token_hash(token) in _REVOKED_TOKENS:
                return None
            return payload
        except jwt.ExpiredSignatureError:
            return None
        except jwt.InvalidTokenError:
            return None
    
    def _hash_password(self, password: str) -> str:
        """Hash a password using bcrypt."""
        salt = bcrypt.gensalt()
        return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')
    
    def _verify_password(self, password: str, password_hash: str) -> bool:
        """Verify a password against a bcrypt hash."""
        try:
            return bcrypt.checkpw(password.encode('utf-8'), password_hash.encode('utf-8'))
        except Exception:
            return False
    
    def register_user(
        self,
        email: str,
        password: str,
        wallet_address: str,
        credentials: Dict[str, str],
        username: Optional[str] = None,
        message: Optional[str] = None,
        signature: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Register a new user with email, password, and encrypted credentials.
        Wallet signature is used to prove ownership of the wallet address.
        
        Args:
            email: User email (required)
            password: User password (required, will be hashed)
            wallet_address: Ethereum wallet address (required)
            credentials: Dictionary with 'private_key', 'api_key', 'api_secret', 'api_passphrase', 'funder_address', 'signature_type'
            username: Optional username
            message: Optional challenge message (for wallet signature verification)
            signature: Optional wallet signature (to prove wallet ownership)
        
        Returns:
            Dictionary with user_id and success status
        """
        if not self._initialized:
            self._initialize()
        
        # Validate required fields
        if not email:
            raise ValueError("Email is required")
        if not password:
            raise ValueError("Password is required")
        if not wallet_address:
            raise ValueError("Wallet address is required")
        credentials = trading_credentials(credentials)
        
        # Verify wallet signature if provided (to prove ownership)
        if message and signature:
            if not self.verify_wallet_signature(wallet_address, message, signature):
                raise ValueError("Invalid wallet signature. Cannot verify wallet ownership.")
        
        # Normalize wallet address
        from web3 import Web3
        wallet_address = Web3.to_checksum_address(wallet_address)
        
        # Hash password
        password_hash = self._hash_password(password)
        
        conn = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            # Check if user already exists by email
            cursor.execute(
                "SELECT id FROM users WHERE email = %s",
                (email,)
            )
            existing = cursor.fetchone()
            if existing:
                raise ValueError("User with this email already exists")
            
            # Check if wallet address is already registered
            cursor.execute(
                "SELECT id FROM users WHERE wallet_address = %s",
                (wallet_address,)
            )
            existing_wallet = cursor.fetchone()
            if existing_wallet:
                raise ValueError("User with this wallet address already exists")
            
            # Generate user ID
            user_id = str(uuid.uuid4())
            
            # Insert user with password hash
            cursor.execute(
                """
                INSERT INTO users (id, email, password_hash, wallet_address, username, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                RETURNING id, wallet_address, username, email, created_at
                """,
                (user_id, email, password_hash, wallet_address, username)
            )
            user = cursor.fetchone()
            
            # Insert encrypted credentials (only with a private key: without one the user cannot trade live)
            if credentials:
                encrypted_creds = encryption_service.encrypt_credentials(credentials)
                iv = encrypted_creds.get('encryption_iv')
                if not iv:
                    raise ValueError("Failed to generate encryption IV")
                cursor.execute(
                    """
                    INSERT INTO user_credentials (
                        id, user_id, encrypted_private_key, encrypted_api_key,
                        encrypted_api_secret, encrypted_api_passphrase, funder_address,
                        signature_type, encryption_iv, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (
                        str(uuid.uuid4()),
                        user_id,
                        encrypted_creds.get('encrypted_private_key'),
                        encrypted_creds.get('encrypted_api_key'),
                        encrypted_creds.get('encrypted_api_secret'),
                        encrypted_creds.get('encrypted_api_passphrase'),
                        credentials.get('funder_address'),
                        int(credentials.get('signature_type', 2)),
                        iv
                    )
                )
            
            conn.commit()
            
            return {
                'user_id': user['id'],
                'wallet_address': user['wallet_address'],
                'username': user['username'],
                'success': True
            }
        
        except Exception as e:
            if conn:
                conn.rollback()
            raise e
        finally:
            if conn:
                cursor.close()
                conn.close()
    
    def authenticate_user(self, email: str, password: str) -> Optional[Dict[str, Any]]:
        """
        Authenticate a user via email and password and return JWT tokens.
        
        Args:
            email: User email
            password: User password
        
        Returns:
            Dictionary with tokens and user info, or None if authentication fails
        """
        if not self._initialized:
            self._initialize()
        
        if not email or not password:
            return None
        
        conn = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            # Find user by email
            cursor.execute(
                """
                SELECT id, email, password_hash, wallet_address, username, is_active, last_login
                FROM users
                WHERE email = %s
                """,
                (email,)
            )
            user = cursor.fetchone()
            
            if not user:
                return None
            
            # Verify password
            if not self._verify_password(password, user['password_hash']):
                return None
            
            if not user['is_active']:
                raise ValueError("User account is inactive")
            
            # Update last login
            cursor.execute(
                "UPDATE users SET last_login = CURRENT_TIMESTAMP WHERE id = %s",
                (user['id'],)
            )
            conn.commit()
            
            # Generate tokens
            access_token = self.generate_jwt_token(user['id'], user['wallet_address'], is_refresh=False)
            refresh_token = self.generate_jwt_token(user['id'], user['wallet_address'], is_refresh=True)
            
            return {
                'user_id': user['id'],
                'wallet_address': user['wallet_address'],
                'username': user['username'],
                'email': user['email'],
                'access_token': access_token,
                'refresh_token': refresh_token,
                'token_type': 'Bearer'
            }
        
        except Exception as e:
            if conn:
                conn.rollback()
            raise e
        finally:
            if conn:
                cursor.close()
                conn.close()
    
    def get_user_from_token(self, token: str) -> Optional[Dict[str, Any]]:
        """
        Get user information from JWT token.
        
        Args:
            token: JWT token string
        
        Returns:
            User dictionary or None if token is invalid
        """
        payload = self.verify_jwt_token(token)
        # A refresh token only buys a new access token; it never opens a route.
        if not payload or payload.get('type') == 'refresh':
            return None
        
        user_id = payload.get('user_id')
        if not user_id:
            return None

        # Every authenticated request lands here. The database is about 0.5 s away from the Mac and
        # a new connection costs more, so the user row is read through the pool and kept for a minute.
        cached = _USER_CACHE.get(user_id)
        if cached and time.monotonic() - cached[0] < _USER_CACHE_TTL_S:
            return dict(cached[1]) if cached[1] else None

        from _core.database_service import database_service
        user = database_service.execute_query(
            """
            SELECT id, wallet_address, username, email, is_active
            FROM users
            WHERE id = %s
            """,
            (user_id,),
            fetch_one=True,
        )
        user = dict(user) if user and user['is_active'] else None
        _USER_CACHE[user_id] = (time.monotonic(), user)
        return dict(user) if user else None
    
    def get_funder_address(self, user_id: str) -> Optional[str]:
        """The user's Polymarket proxy wallet (funder address), without decrypting anything.

        Polymarket keeps the public profile (name, pseudonym, picture) and the positions on
        this address, not on the signing wallet the user logs in with.
        """
        conn = None
        cursor = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute("SELECT funder_address FROM user_credentials WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            return (row or {}).get('funder_address') or None
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def credentials_summary(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Every stored credential field, for the Settings page, without decrypting anything.

        The wallet address and the signature type are shown as they are. For each secret (private key, CLOB API
        key, secret and passphrase) only whether it holds a value: an AES-GCM ciphertext is the value plus a
        16-byte tag, so its length tells an empty field (an API field the order client derives) from a set one.
        """
        conn = None
        cursor = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute(
                """
                SELECT funder_address, signature_type, created_at, updated_at, encrypted_private_key,
                       encrypted_api_key, encrypted_api_secret, encrypted_api_passphrase
                FROM user_credentials WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            signature_type = None if row.get('signature_type') is None else int(row['signature_type'])
            summary = {
                'funder_address': row.get('funder_address') or None,
                'signature_type': signature_type,
                'wallet_type': WALLET_TYPES.get(signature_type),
                'created_at': _iso(row.get('created_at')),
                'updated_at': _iso(row.get('updated_at')),
            }
            for field in SECRET_FIELDS:
                summary[f'{field}_set'] = _holds_value(row.get(f'encrypted_{field}'))
            return summary
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def update_credential_fields(self, user_id: str, fields: Dict[str, Any]) -> None:
        """Change only the fields given: an empty or missing secret keeps the stored one.

        A new private key without new API fields empties them, so the order client derives the API key of the new
        key. With no credentials stored yet, a private key is required (the full save)."""
        fields = fields or {}
        secrets = {f: str(fields.get(f) or '').strip() for f in SECRET_FIELDS}
        if secrets['private_key']:
            secrets['private_key'] = trading_credentials({'private_key': secrets['private_key']})['private_key']
            for field in API_CREDENTIAL_FIELDS:
                secrets.setdefault(field, '')
        changes: Dict[str, Any] = {}
        if 'funder_address' in fields:
            funder = str(fields.get('funder_address') or '').strip() or None
            if funder and not re.fullmatch(r"0x[0-9a-fA-F]{40}", funder):
                raise ValueError("The funder address must be 0x and 40 hex characters.")
            changes['funder_address'] = funder
        if fields.get('signature_type') not in (None, ''):
            signature_type = int(fields['signature_type'])
            if signature_type not in WALLET_TYPES:
                raise ValueError("The signature type must be 0, 1, 2 or 3.")
            changes['signature_type'] = signature_type
        given = {f: v for f, v in secrets.items() if v or (secrets['private_key'] and f in API_CREDENTIAL_FIELDS)}
        if not self._initialized:
            self._initialize()
        conn = None
        cursor = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute("SELECT id FROM user_credentials WHERE user_id = %s", (user_id,))
            exists = cursor.fetchone() is not None
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
        if not exists:
            if not secrets['private_key']:
                raise ValueError("A private key is required for live trading")
            full = {**secrets, 'funder_address': changes.get('funder_address'),
                    'signature_type': changes.get('signature_type', 2)}
            self.update_user_credentials(user_id, full)
            return
        for field, value in given.items():
            encrypted = encryption_service.encrypt_credentials({field: value})
            changes[f'encrypted_{field}'] = encrypted[f'encrypted_{field}']
        if not changes:
            raise ValueError("Nothing to change")
        columns = ", ".join(f"{name} = %s" for name in changes)
        conn = None
        cursor = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE user_credentials SET {columns}, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s",
                (*changes.values(), user_id),
            )
            conn.commit()
        except Exception:
            if conn:
                conn.rollback()
            raise
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
        try:
            from _core.service_container import container
            container.polymarket_api.invalidate_user_client(user_id)
        except Exception as e:
            print(f"Warning: Failed to invalidate cached CLOB client for user {user_id}: {e}")

    def decrypt_credentials(self, user_id: str) -> Optional[Dict[str, str]]:
        """
        Decrypt user credentials (for worker process only).
        
        Args:
            user_id: User ID
        
        Returns:
            Dictionary with decrypted credentials, or None if user not found
        """
        conn = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            cursor.execute(
                """
                SELECT encrypted_private_key, encrypted_api_key, encrypted_api_secret,
                       encrypted_api_passphrase, encryption_iv, funder_address, signature_type
                FROM user_credentials
                WHERE user_id = %s
                """,
                (user_id,)
            )
            creds = cursor.fetchone()
            
            if not creds:
                return None
            
            # Decrypt credentials
            encrypted_dict = {
                'encrypted_private_key': creds['encrypted_private_key'],
                'encrypted_api_key': creds['encrypted_api_key'],
                'encrypted_api_secret': creds['encrypted_api_secret'],
                'encrypted_api_passphrase': creds['encrypted_api_passphrase'],
            }
            
            decrypted = encryption_service.decrypt_credentials(encrypted_dict, creds['encryption_iv'])
            
            # Add non-encrypted fields
            decrypted['funder_address'] = creds['funder_address']
            decrypted['signature_type'] = str(creds['signature_type'])
            
            return decrypted
        
        finally:
            if conn:
                cursor.close()
                conn.close()
    
    def update_user_credentials(self, user_id: str, credentials: Dict[str, str]) -> None:
        """
        Update user's encrypted CLOB credentials.
        
        Args:
            user_id: User ID
            credentials: Dictionary with 'private_key', 'api_key', 'api_secret', 'api_passphrase', 'funder_address', 'signature_type'
        
        Raises:
            ValueError: If user not found or credentials invalid
        """
        if not self._initialized:
            self._initialize()
        credentials = trading_credentials(credentials)
        if not credentials:
            raise ValueError("A private key is required for live trading")
        
        conn = None
        try:
            conn = self._get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            # Check if user exists
            cursor.execute("SELECT id FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            if not user:
                raise ValueError("User not found")
            
            # Check if credentials exist
            cursor.execute("SELECT id FROM user_credentials WHERE user_id = %s", (user_id,))
            existing_creds = cursor.fetchone()
            
            # Encrypt new credentials
            encrypted_creds = encryption_service.encrypt_credentials(credentials)
            iv = encrypted_creds.get('encryption_iv')
            
            if not iv:
                raise ValueError("Failed to generate encryption IV")
            
            if existing_creds:
                # Update existing credentials
                cursor.execute(
                    """
                    UPDATE user_credentials
                    SET encrypted_private_key = %s,
                        encrypted_api_key = %s,
                        encrypted_api_secret = %s,
                        encrypted_api_passphrase = %s,
                        funder_address = %s,
                        signature_type = %s,
                        encryption_iv = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = %s
                    """,
                    (
                        encrypted_creds.get('encrypted_private_key'),
                        encrypted_creds.get('encrypted_api_key'),
                        encrypted_creds.get('encrypted_api_secret'),
                        encrypted_creds.get('encrypted_api_passphrase'),
                        credentials.get('funder_address'),
                        int(credentials.get('signature_type', 2)),
                        iv,
                        user_id
                    )
                )
            else:
                # Insert new credentials (shouldn't happen, but handle it)
                cursor.execute(
                    """
                    INSERT INTO user_credentials (
                        id, user_id, encrypted_private_key, encrypted_api_key,
                        encrypted_api_secret, encrypted_api_passphrase, funder_address,
                        signature_type, encryption_iv, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (
                        str(uuid.uuid4()),
                        user_id,
                        encrypted_creds.get('encrypted_private_key'),
                        encrypted_creds.get('encrypted_api_key'),
                        encrypted_creds.get('encrypted_api_secret'),
                        encrypted_creds.get('encrypted_api_passphrase'),
                        credentials.get('funder_address'),
                        int(credentials.get('signature_type', 2)),
                        iv
                    )
                )
            
            conn.commit()
            
            # Invalidate cached CLOB client for this user (credentials changed)
            try:
                from _core.service_container import container
                container.polymarket_api.invalidate_user_client(user_id)
            except Exception as e:
                # Log but don't fail if cache invalidation fails
                print(f"Warning: Failed to invalidate cached CLOB client for user {user_id}: {e}")
        
        except Exception as e:
            if conn:
                conn.rollback()
            raise e
        finally:
            if conn:
                cursor.close()
                conn.close()
    
    def revoke_tokens(self, *tokens: Optional[str]) -> None:
        """End the given tokens at once (logout). An invalid or expired token is skipped."""
        from _core.database_service import database_service
        for token in tokens:
            if not token:
                continue
            payload = self.verify_jwt_token(token)
            if not payload:
                continue
            token_hash = _token_hash(token)
            database_service.execute_query(
                "INSERT INTO revoked_tokens (token_hash, expires_at) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (token_hash, datetime.utcfromtimestamp(payload['exp'])),
            )
            _REVOKED_TOKENS.add(token_hash)

    def refresh_access_token(self, refresh_token: str) -> Optional[Dict[str, str]]:
        """
        Generate a new access token from a refresh token.
        
        Args:
            refresh_token: Valid refresh token
        
        Returns:
            Dictionary with new access_token and refresh_token, or None if refresh token is invalid
        """
        payload = self.verify_jwt_token(refresh_token)
        if not payload or payload.get('type') != 'refresh':
            return None
        
        user_id = payload.get('user_id')
        wallet_address = payload.get('wallet_address')
        
        if not user_id or not wallet_address:
            return None
        
        # A new access token, and a new refresh token so the session slides forward while in use.
        access_token = self.generate_jwt_token(user_id, wallet_address, is_refresh=False)
        new_refresh_token = self.generate_jwt_token(user_id, wallet_address, is_refresh=True)
        # A refresh token works once, so a copied one stops working after the next refresh.
        self.revoke_tokens(refresh_token)
        
        return {
            'access_token': access_token,
            'refresh_token': new_refresh_token,
            'token_type': 'Bearer'
        }


# Singleton instance
auth_service = AuthService()
