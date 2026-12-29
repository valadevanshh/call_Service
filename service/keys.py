"""The companies' keys, locked with CALL_KEYS_SECRET. The database alone is not enough to read them."""
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _lock() -> AESGCM:
    secret = os.environ.get("CALL_KEYS_SECRET", "")
    if len(secret) < 32:
        raise SystemExit("CALL_KEYS_SECRET is missing or too short")
    return AESGCM(hashlib.sha256(secret.encode()).digest())


def lock(text: str, owner: str) -> bytes:
    """owner (kind:provider) is bound in, so a locked key copied to another row does not open."""
    nonce = os.urandom(12)
    return nonce + _lock().encrypt(nonce, text.encode(), owner.encode())


def unlock(data: bytes, owner: str) -> str:
    try:
        return _lock().decrypt(data[:12], data[12:], owner.encode()).decode()
    except InvalidTag:
        raise RuntimeError(f"the key of {owner} was locked with another CALL_KEYS_SECRET") from None
