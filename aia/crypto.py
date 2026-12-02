"""TarelGo AIA — secret encryption and masking.

Endpoint API keys are stored Fernet-encrypted (AES128-CBC + HMAC) under a
master key that lives in data/master.key with 0600 permissions. Nothing
secret ever appears in logs or the UI: the UI shows only the masked form.
"""
import base64

from cryptography.fernet import Fernet, InvalidToken

from . import config

_fernet = None


def fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        path = config.MASTER_KEY_FILE
        if not path.exists():
            path.write_bytes(Fernet.generate_key())
            path.chmod(0o600)
        _fernet = Fernet(path.read_bytes())
    return _fernet


def encrypt(plain: str) -> str:
    if not plain:
        return ""
    return fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def mask(secret: str) -> str:
    """Mask a secret for display: sk-****7f3a style."""
    if not secret:
        return ""
    tail = secret[-4:] if len(secret) >= 12 else "****"
    head = secret[:3] if len(secret) >= 12 else ""
    return f"{head}****{tail}"
