"""TarelGo AIA — admin panel security kit.

Layers (frozen in v0.2.0):
  1. Hidden panel path (AIA_ADMIN_PATH), anything else answers 404
  2. Argon2id passphrase (never stored in plain text)
  3. TOTP 2FA (RFC 6238), secret stored Fernet-encrypted in kv
  4. Login rate limiting: 5 fails -> 15 min block, exponential escalation
  5. HMAC-signed session cookie: HttpOnly, SameSite=Strict, Secure option,
     30-minute sliding TTL, scoped to the hidden panel path
  6. CSRF tokens on every POST (session-bound; double-submit on login/setup)
  7. Optional client-IP allowlist
  8. Audit log for every admin action
"""
import base64
import hashlib
import hmac
import io
import json
import secrets
import time
from datetime import datetime, timedelta

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from . import config, crypto, db

_ph = PasswordHasher()
SESSION_COOKIE = "aia_session"
CSRF_COOKIE = "aia_csrf"


# ------------------------------------------------------------------ password
def hash_passphrase(plain: str) -> str:
    return _ph.hash(plain)


def verify_passphrase(stored_hash: str, plain: str) -> bool:
    if not stored_hash:
        return False
    try:
        _ph.verify(stored_hash, plain)
        return True
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def admin_hash_set() -> bool:
    return bool(db.kv_get("admin_hash"))


def set_admin(plain: str) -> None:
    db.kv_set("admin_hash", hash_passphrase(plain))


# ------------------------------------------------------------------ TOTP
def totp_secret() -> str:
    """Return stored TOTP secret (creating it on first call), encrypted at rest."""
    enc = db.kv_get("totp_secret_enc")
    if enc:
        return crypto.decrypt(enc)
    raw = pyotp.random_base32()
    db.kv_set("totp_secret_enc", crypto.encrypt(raw))
    return raw


def totp_confirm(secret: str) -> None:
    db.kv_set("totp_enabled", "1")
    db.kv_set("totp_secret_enc", crypto.encrypt(secret))


def totp_enabled() -> bool:
    return db.kv_get("totp_enabled") == "1"


def totp_uri(secret: str) -> str:
    return pyotp.totp.TOTP(secret).provisioning_uri(
        name="admin@tarelgo-aia", issuer_name="TarelGo AIA"
    )


def totp_qr_datauri(secret: str) -> str:
    import qrcode
    import qrcode.image.svg

    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(totp_uri(secret), image_factory=factory, box_size=12)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode()
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def totp_ok(secret: str, code: str) -> bool:
    try:
        return pyotp.TOTP(secret).verify(code.strip(), valid_window=1)
    except Exception:
        return False


# ------------------------------------------------------------------ sessions
def _server_secret() -> bytes:
    mk = config.MASTER_KEY_FILE.read_bytes()
    return hashlib.sha256(mk + b"aia-session-v2").digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_session(remember: bool = False) -> str:
    """v0.3.5: remember=True issues a long-lived session (SESSION_REMEMBER_DAYS,
    default 30 days) instead of the short sliding-TTL one."""
    days = max(0, int(getattr(config, "SESSION_REMEMBER_DAYS", 0) or 0))
    if remember and days > 0:
        ttl = days * 86400
    else:
        ttl = config.SESSION_TTL_MIN * 60
    payload = {
        "u": "admin",
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl,
        "n": secrets.token_urlsafe(12),
    }
    if ttl > config.SESSION_TTL_MIN * 60:
        payload["r"] = 1
    raw = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_server_secret(), raw.encode(), hashlib.sha256).digest())
    return raw + "." + sig


def session_ttl_sec(sess: dict) -> int:
    """Effective cookie lifetime of one session: remembered sessions live
    SESSION_REMEMBER_DAYS days, plain ones SESSION_TTL_MIN minutes."""
    days = max(0, int(getattr(config, "SESSION_REMEMBER_DAYS", 0) or 0))
    if sess.get("r") == 1 and days > 0:
        return days * 86400
    return config.SESSION_TTL_MIN * 60


def read_session(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    expect = _b64(hmac.new(_server_secret(), raw.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        payload = json.loads(_unb64(raw))
    except Exception:
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


def refresh_session(sess: dict) -> str:
    """Issue a fresh sliding-TTL token for an existing session nonce.
    v0.3.5: the new TTL follows the session's own kind (remembered sessions
    slide across days, plain ones across minutes)."""
    payload = dict(sess)
    payload["iat"] = int(time.time())
    payload["exp"] = int(time.time()) + session_ttl_sec(sess)
    raw = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_server_secret(), raw.encode(), hashlib.sha256).digest())
    return raw + "." + sig


def csrf_for_session(sess: dict) -> str:
    return _b64(hmac.new(_server_secret(), (sess.get("n", "") + "|csrf").encode(), hashlib.sha256).digest())


def new_csrf_pre() -> str:
    return secrets.token_urlsafe(24)


# ------------------------------------------------------------------ rate limit
BASE_BLOCK_MIN = 15


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def login_blocked_until(ip: str) -> datetime | None:
    row = db.one("SELECT blocked_until FROM login_attempts WHERE ip=?", [ip])
    return _parse_dt(row["blocked_until"]) if row else None


def login_register_fail(ip: str) -> None:
    row = db.one("SELECT fails FROM login_attempts WHERE ip=?", [ip])
    fails = (row["fails"] + 1) if row else 1
    blocked_until = ""
    if fails >= 5:
        minutes = BASE_BLOCK_MIN * (2 ** (fails - 5))  # 15, 30, 60, ... minutes
        blocked_until = (datetime.now() + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    db.ex(
        "INSERT INTO login_attempts(ip,fails,blocked_until) VALUES(?,?,?) "
        "ON CONFLICT(ip) DO UPDATE SET fails=excluded.fails, blocked_until=excluded.blocked_until",
        [ip, fails, blocked_until],
    )


def login_register_ok(ip: str) -> None:
    db.ex("DELETE FROM login_attempts WHERE ip=?", [ip])


# ------------------------------------------------------------------ audit
def audit(ip: str, action: str, details: str = "", actor: str = "admin") -> None:
    db.ex("INSERT INTO audit_log(ip,actor,action,details) VALUES(?,?,?,?)", [ip, actor, action, details[:2000]])
