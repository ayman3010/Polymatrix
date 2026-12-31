"""AES-256-GCM encryption service for wallet credentials."""

import os
import base64
from typing import Optional
from pathlib import Path
from dotenv import load_dotenv
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

# Load environment variables from .dbenv or .env file at module level
dbenv_path = Path(__file__).parent.parent.parent / '.dbenv'
env_path = Path(__file__).parent.parent.parent / '.env'
if dbenv_path.exists():
    load_dotenv(dotenv_path=dbenv_path)
elif env_path.exists():
    load_dotenv(dotenv_path=env_path)

# A stored credential field is "<iv>:<ciphertext>": each field carries its own IV, because AES-GCM must never
# reuse an IV under one key. Base64 has no ":", so a value without one is a ciphertext written before this,
# with the record's IV (the encryption_iv column).
FIELD_IV_SEPARATOR = ":"


class EncryptionService:
    """Service for encrypting and decrypting sensitive credentials using AES-256-GCM."""
    
    _instance = None
    _lock = None
    
    def __new__(cls):
        if cls._instance is None:
            import threading
            cls._lock = threading.Lock()
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(EncryptionService, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance
    
    def _initialize(self):
        """Initialize encryption key from environment variable."""
        if self._initialized:
            return
        
        # Get encryption key from environment
        encryption_key = os.getenv('ENCRYPTION_KEY')
        
        if not encryption_key:
            raise ValueError(
                "ENCRYPTION_KEY environment variable is required. "
                "Generate a 32-byte key and base64 encode it: "
                "python -c 'import secrets, base64; print(base64.b64encode(secrets.token_bytes(32)).decode())'"
            )
        
        try:
            # Decode base64 key
            self._key = base64.b64decode(encryption_key)
            
            # Verify key is 32 bytes (256 bits) for AES-256
            if len(self._key) != 32:
                raise ValueError(
                    f"ENCRYPTION_KEY must be 32 bytes (256 bits) when decoded. "
                    f"Got {len(self._key)} bytes."
                )
        except Exception as e:
            raise ValueError(f"Invalid ENCRYPTION_KEY format: {e}")
        
        self._initialized = True
    
    def encrypt(self, plaintext: str, iv: Optional[bytes] = None) -> tuple[str, str]:
        """
        Encrypt plaintext using AES-256-GCM.
        
        Args:
            plaintext: The text to encrypt
            iv: Optional initialization vector (16 bytes). If not provided, generates a random one.
        
        Returns:
            Tuple of (encrypted_data_base64, iv_base64)
        """
        if not self._initialized:
            self._initialize()
        
        # Generate random IV if not provided (16 bytes for GCM)
        if iv is None:
            iv = os.urandom(16)
        
        # Convert plaintext to bytes
        plaintext_bytes = plaintext.encode('utf-8')
        
        # Create AES-GCM cipher
        aesgcm = AESGCM(self._key)
        
        # Encrypt (GCM mode automatically handles authentication)
        # Associated data is empty (can be used for additional authentication)
        ciphertext = aesgcm.encrypt(iv, plaintext_bytes, None)
        
        # Return base64-encoded ciphertext and IV
        return (
            base64.b64encode(ciphertext).decode('utf-8'),
            base64.b64encode(iv).decode('utf-8')
        )
    
    def decrypt(self, encrypted_data_base64: str, iv_base64: str) -> str:
        """
        Decrypt ciphertext using AES-256-GCM.
        
        Args:
            encrypted_data_base64: Base64-encoded encrypted data
            iv_base64: Base64-encoded initialization vector
        
        Returns:
            Decrypted plaintext string
        
        Raises:
            ValueError: If decryption fails (invalid key, corrupted data, etc.)
        """
        if not self._initialized:
            self._initialize()
        
        try:
            # Decode base64 inputs
            ciphertext = base64.b64decode(encrypted_data_base64)
            iv = base64.b64decode(iv_base64)
            
            # Create AES-GCM cipher
            aesgcm = AESGCM(self._key)
            
            # Decrypt (GCM mode automatically verifies authentication tag)
            plaintext_bytes = aesgcm.decrypt(iv, ciphertext, None)
            
            # Return decrypted string
            return plaintext_bytes.decode('utf-8')
        
        except Exception as e:
            raise ValueError(f"Decryption failed: {e}")
    
    def encrypt_credentials(self, credentials: dict) -> dict:
        """
        Encrypt all credential fields in a dictionary.
        
        Args:
            credentials: Dictionary with keys like 'private_key', 'api_key', 'api_secret', 'api_passphrase'
        
        Returns:
            Dictionary with encrypted values, each "<iv>:<ciphertext>" with its own IV, plus 'encryption_iv',
            the record IV column that rows written before the per-field IV still need.
        """
        encrypted = {}
        
        for key, value in credentials.items():
            if value is None:
                encrypted[f'encrypted_{key}'] = None
                continue
            encrypted_data, iv = self.encrypt(str(value))
            encrypted[f'encrypted_{key}'] = f"{iv}{FIELD_IV_SEPARATOR}{encrypted_data}"
            encrypted.setdefault('encryption_iv', iv)
        
        return encrypted
    
    def decrypt_field(self, stored: str, record_iv: Optional[str]) -> str:
        """Decrypt one stored field: "<iv>:<ciphertext>", or a ciphertext written with the record's IV."""
        if FIELD_IV_SEPARATOR in stored:
            iv, ciphertext = stored.split(FIELD_IV_SEPARATOR, 1)
            return self.decrypt(ciphertext, iv)
        if not record_iv:
            raise ValueError("Decryption failed: no IV stored for this field")
        return self.decrypt(stored, record_iv)
    
    def decrypt_credentials(self, encrypted_credentials: dict, iv: Optional[str]) -> dict:
        """
        Decrypt all credential fields in a dictionary.
        
        Args:
            encrypted_credentials: Dictionary with encrypted_* keys
            iv: Base64-encoded record IV, for fields stored without their own IV
        
        Returns:
            Dictionary with decrypted values
        
        Raises:
            ValueError: naming the first field that does not decrypt
        """
        decrypted = {}
        
        for key, value in encrypted_credentials.items():
            if not key.startswith('encrypted_'):
                continue
            original_key = key[10:]  # len('encrypted_') = 10
            if value is None:
                decrypted[original_key] = None
                continue
            try:
                decrypted[original_key] = self.decrypt_field(value, iv)
            except Exception as e:
                raise ValueError(f"Failed to decrypt {key}: {e}")
        
        return decrypted


# Singleton instance
encryption_service = EncryptionService()
