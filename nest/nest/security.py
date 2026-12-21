"""nest/security.py — passwords (argon2id), opaque sessions with sliding
TTL, CSRF, and the self-contained SSO JWT (HMAC-SHA256, 60 s, one-time
jti). Stdlib + argon2-cffi only; JWT built by hand to stay dependency-free.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

SESSION_COOKIE = "nest_session"
CSRF_HEADER = "X-Nest-CSRF"
SSO_COOKIE = "nest_sso"

_argon = None


def _argon2():
    global _argon
    if _argon is None:
        from argon2 import PasswordHasher  # the spec names argon2id explicitly
        _argon = PasswordHasher()
    return _argon


# ---------------------------------------------------------------- passwords
def hash_password(plain):
    return _argon2().hash(str(plain))


def verify_password(hashed, plain):
    try:
        return _argon2().verify(str(hashed), str(plain))
    except Exception:
        return False


def new_temp_password():
    """16 chars, unambiguous alphabet — shown ONCE, then must_change=1."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(16))


# ----------------------------------------------------------------- sessions
def new_session_token():
    return secrets.token_urlsafe(32)


def new_csrf():
    return secrets.token_urlsafe(24)


def new_token(size=24):
    return secrets.token_urlsafe(size)


# --------------------------------------------------------------------- JWT
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_encode(payload, key):
    """HS256 JWT: header.payload.signature — self-contained SSO (the spec
    allows ed25519 OR HMAC; HMAC keeps the dependency surface at zero)."""
    header = {"alg": "HS256", "typ": "JWT"}
    seg = (_b64url(json.dumps(header, separators=(",", ":")).encode()) + "." +
           _b64url(json.dumps(payload, separators=(",", ":")).encode()))
    sig = hmac.new(str(key).encode(), seg.encode(), hashlib.sha256).digest()
    return seg + "." + _b64url(sig)


def jwt_decode(token, key):
    """Returns payload dict or None (bad signature / bad shape)."""
    try:
        h, p, s = str(token).split(".")
        seg = (h + "." + p).encode()
        good = hmac.new(str(key).encode(), seg, hashlib.sha256).digest()
        if not hmac.compare_digest(good, _b64url_decode(s)):
            return None
        header = json.loads(_b64url_decode(h))
        if header.get("alg") != "HS256":
            return None
        payload = json.loads(_b64url_decode(p))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def new_jti():
    return secrets.token_urlsafe(16)


def new_tga():
    """tga_ + 8 lowercase base32 — the SAME shape as aia.identity.new_tga,
    generated independently by Nest for each instance node."""
    alpha = "abcdefghijklmnopqrstuvwxyz234567"
    return "tga_" + "".join(alpha[b % 32] for b in os.urandom(8))


# -------------------------------------------------------------------- slug
RESERVED_FALLBACK = {"admin", "api", "www", "auth", "nest", "issuer", "sso"}


def valid_slug(slug, reserved=None):
    """^[a-z0-9-]{3,32}$, no leading/trailing/double dash, not reserved.
    The single gate against path traversal and unit-name injection."""
    import re
    s = str(slug or "").strip().lower()
    if not re.match(r"^[a-z0-9-]{3,32}$", s):
        return False, "slug must match ^[a-z0-9-]{3,32}$"
    if s.startswith("-") or s.endswith("-") or "--" in s:
        return False, "no leading/trailing/double dash"
    res = set(reserved or RESERVED_FALLBACK)
    if s in res:
        return False, "slug is reserved"
    return True, ""
