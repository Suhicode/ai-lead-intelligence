import os
import logging
from cryptography.fernet import Fernet
from typing import Optional

logger = logging.getLogger(__name__)

# In a true enterprise scenario, this DEK (Data Encryption Key) would itself
# be fetched from AWS KMS or HashiCorp Vault on application startup.
# For local MVP readiness, we load a Master Key from the environment.
APP_SECRET_KEY = os.environ.get("APP_SECRET_KEY", Fernet.generate_key().decode("utf-8"))

class SecurityManager:
    """
    Handles envelope encryption and decryption of tenant secrets at rest.
    Prevents API keys or LinkedIn sessions from being breached in plain text
    via arbitrary SQL read exploits.
    """
    
    def __init__(self):
        try:
            self._cipher = Fernet(APP_SECRET_KEY.encode("utf-8"))
        except ValueError:
            logger.warning("APP_SECRET_KEY is invalid. Secrets will not decrypt!")
            self._cipher = None

    def encrypt_secret(self, plain_text: str) -> Optional[str]:
        if not plain_text: return None
        if not self._cipher: return plain_text
        
        try:
            encrypted = self._cipher.encrypt(plain_text.encode("utf-8"))
            return encrypted.decode("utf-8")
        except Exception as e:
            logger.error(f"Encryption failed: {e}")
            return None

    def decrypt_secret(self, cipher_text: str) -> Optional[str]:
        if not cipher_text: return None
        if not self._cipher: return cipher_text
        
        try:
            decrypted = self._cipher.decrypt(cipher_text.encode("utf-8"))
            return decrypted.decode("utf-8")
        except Exception as e:
            logger.error(f"Decryption failed: {e}")
            return None

# Singleton
security = SecurityManager()
