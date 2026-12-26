# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — auth-connect: Sign in with Google / Apple ID bridge.

The AUTHENTICATION category of the integrations wave. OIDC ID tokens
minted by Google and Apple are verified LOCALLY — RSA RS256 signature
check implemented on the standard library only (pure `pow` RSA + PKCS#1
v1.5 padding compare, hmac.compare_digest), public keys pulled from the
vendor JWKS endpoints:

    Google    https://www.googleapis.com/oauth2/v3/certs
              issuer https://accounts.google.com
    Apple     https://appleid.apple.com/auth/keys
              issuer https://appleid.apple.com

Actions (all return (ok, detail), never raise):
    auth_providers         catalog + the audience config each one needs
    auth_jwks              list the vendor's current signing keys
    auth_verify_id_token   FULL verification (RS256 signature, kid, iss,
                           exp, aud) — claims land in vars["auth"]["claims"]
    auth_decode_claims     UNSAFE decode (no signature check), clearly
                           labeled, for debugging only

Security posture: aud is enforced — auth_verify_id_token REFUSES unless
the expected audience (your OAuth client id / Apple Services ID) is
configured on the Plugins page; alg is pinned to RS256 (HS256/none
downgrades refused); token length and charset capped; every refusal is
audited as custom.auth.refused. No secrets needed — verification is
public-key work. The network door is ONE function (_http_request) so
tests run offline against a canned JWKS with a real RSA key.
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import time

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-auth-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_TOKEN_CHARS = 8192
DEFAULT_CLOCK_SKEW_S = 60
_MAX_SKEW = 300
# PKCS#1 DigestInfo prefix for SHA-256 (RFC 8017 §9.2 note 1)
_DIGEST_INFO_SHA256 = bytes.fromhex(
    "3031300d060960864801650304020105000420")

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_KID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SUB_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")

PROVIDERS = {
    "google": {
        "label": "Sign in with Google (OIDC)",
        "jwks": "https://www.googleapis.com/oauth2/v3/certs",
        "issuer": "https://accounts.google.com",
        "aud_config": "google_aud",
        "aud_format": "the OAuth client id your web app received",
    },
    "apple": {
        "label": "Sign in with Apple (OIDC)",
        "jwks": "https://appleid.apple.com/auth/keys",
        "issuer": "https://appleid.apple.com",
        "aud_config": "apple_aud",
        "aud_format": "your Apple Services ID (client identifier)",
    },
}


class _Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------ helpers
def _int_or(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 — unset config falls back
        return default


def _skew() -> int:
    return max(0, min(_int_or(_cfg("clock_skew_s",
                               str(DEFAULT_CLOCK_SKEW_S)),
                      DEFAULT_CLOCK_SKEW_S), _MAX_SKEW))


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["auth"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.auth.refused", {"plugin": "auth-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


# ------------------------------------------------------- JWT & RSA (stdlib)
def _b64u_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except (binascii.Error, ValueError):
        raise _Refused("token is not valid base64url")


def _b64u_json(segment: str) -> dict:
    raw = _b64u_decode(segment)
    try:
        value = json.loads(raw.decode())
    except (ValueError, UnicodeDecodeError):
        raise _Refused("token segment is not JSON")
    if not isinstance(value, dict):
        raise _Refused("token segment must be a JSON object")
    return value


def _rsa_verify_rs256(signature: bytes, message: bytes, n: int,
                      e: int) -> bool:
    """RSASSA-PKCS1-v1_5 verify with SHA-256 (RFC 8017 §8.2.2), stdlib.

    em = pow(sig, e, n) reassembled to k bytes must be
    0x00 0x01 PS 0x00 DigestInfo || H, PS all-FF (>= 8 bytes).
    """
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    if em[:2] != b"\x00\x01":
        return False
    sep = em.find(b"\x00", 2)
    if sep < 2 + 8:                       # PS must be at least 8 bytes
        return False
    tail = em[sep + 1:]
    digest_info_len = len(_DIGEST_INFO_SHA256) + 32
    if len(tail) != digest_info_len:
        return False
    if tail[:-32] != _DIGEST_INFO_SHA256:
        return False
    return hmac.compare_digest(tail[-32:],
                               hashlib.sha256(message).digest())


def _token_parts(params: dict) -> tuple[str, dict, dict, bytes, bytes]:
    """Split + parse the JWT; returns (provider_name, header, claims,
    signing_input, signature). Signature is NOT verified here."""
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        raise _Refused(f"unknown provider {provider[:40]!r} — supported: "
                       f"{', '.join(sorted(PROVIDERS))}")
    token = str(params.get("id_token") or "").strip().strip('"')
    if not token:
        _emit_refused()
        raise _Refused("'id_token' is empty")
    if len(token) > MAX_TOKEN_CHARS:
        _emit_refused()
        raise _Refused(f"token exceeds {MAX_TOKEN_CHARS} characters")
    if not _TOKEN_RE.match(token):
        _emit_refused()
        raise _Refused("token is not a three-segment JWT (header.payload."
                       "signature, base64url only)")
    try:
        header = _b64u_json(token.split(".")[0])
        claims = _b64u_json(token.split(".")[1])
    except _Refused as refused:
        _emit_refused()
        refused.reason = f"malformed token — {refused.reason}"
        raise
    signature = _b64u_decode(token.split(".")[2])
    signing_input = token.rsplit(".", 1)[0].encode()
    return provider, header, claims, signing_input, signature


def _expected_aud(provider: str) -> str:
    aud = _cfg(PROVIDERS[provider]["aud_config"], "").strip()
    if not aud:
        _emit_refused()
        raise _Refused(
            f"the expected audience is not configured — set "
            f"{PROVIDERS[provider]['aud_config']} "
            f"({PROVIDERS[provider]['aud_format']}) on the Plugins page "
            "before verifying tokens")
    return aud


def _aud_matches(claims: dict, expected: str) -> bool:
    aud = claims.get("aud")
    if isinstance(aud, list):
        return expected in [str(a) for a in aud]
    return str(aud or "") == expected


# ------------------------------------------------------------ HTTP bridge
def _http_request(method: str, url: str, headers: dict | None = None,
                  params: dict | None = None, body: bytes | None = None
                  ) -> tuple[int, str]:
    """THE network door — tests monkeypatch exactly this function."""
    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client:
        response = client.request(method, url, headers=headers or {},
                                  params=params or {}, content=body)
    return int(response.status_code), response.text[:RESPONSE_TEXT_CAP]


def _fetch_jwks(provider: str) -> list[dict]:
    url = PROVIDERS[provider]["jwks"]
    status, text = _http_request("GET", url)
    if not 200 <= status < 300:
        raise _Refused(f"JWKS fetch failed — HTTP {status}")
    parsed = _parse_json(text)
    keys = (parsed or {}).get("keys")
    if not isinstance(keys, list) or not keys:
        raise _Refused("JWKS answer contains no keys")
    return [k for k in keys
            if isinstance(k, dict) and k.get("kty") == "RSA"
            and (k.get("use") in (None, "sig"))
            and isinstance(k.get("n"), str) and isinstance(k.get("e"), str)]


def _key_for(kid: str, keys: list[dict]) -> dict:
    for key in keys:
        if str(key.get("kid") or "") == kid:
            return key
    raise _Refused(f"kid {kid[:40]!r} is not among the vendor's current "
                   "signing keys (rotation? stale token?)")


def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


# ---------------------------------------------------------------- actions
def action_auth_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "jwks": spec["jwks"],
                     "issuer": spec["issuer"],
                     "aud_config": spec["aud_config"],
                     "aud_format": spec["aud_format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"auth_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{auth.providers}}")


def action_auth_jwks(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"auth_connect: unknown provider {provider[:40]!r}"
    try:
        keys = _fetch_jwks(provider)
    except _Refused as refused:
        _emit_refused()
        return False, f"auth_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"auth_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    kids = [{"kid": str(k.get("kid") or "")[:80],
             "alg": str(k.get("alg") or "RS256")[:10],
             "bits": (int.from_bytes(_b64u_decode(str(k["n"])), "big")
                      .bit_length())}
            for k in keys[:12]]
    _store(run_ctx, {"provider": provider, "keys": kids})
    names = ", ".join(f"{k['kid'][:16]}({k['bits']}b)" for k in kids[:4])
    return True, (f"auth_connect: {provider} publishes {len(kids)} RSA "
                  f"signing key(s): {names} -> {{auth.keys}}")


def action_auth_verify_id_token(params: dict,
                                run_ctx: dict) -> tuple[bool, str]:
    try:
        provider, header, claims, signing_input, signature = \
            _token_parts(params)
        expected_aud = _expected_aud(provider)
        if header.get("alg") != "RS256":
            _emit_refused()
            raise _Refused(f"alg must be RS256 (got "
                           f"{str(header.get('alg'))[:16]!r}) — downgrade "
                           "attacks are refused")
        kid = str(header.get("kid") or "")
        if not _KID_RE.match(kid):
            _emit_refused()
            raise _Refused("header.kid is missing or malformed")
        keys = _fetch_jwks(provider)
        key = _key_for(kid, keys)
        n = int.from_bytes(_b64u_decode(str(key["n"])), "big")
        e = int.from_bytes(_b64u_decode(str(key["e"])), "big")
        if not _rsa_verify_rs256(signature, signing_input, n, e):
            _emit_refused()
            raise _Refused("signature does NOT verify against the "
                           "vendor's key — token rejected")
        issuer = str(claims.get("iss") or "")
        if issuer != PROVIDERS[provider]["issuer"]:
            _emit_refused()
            raise _Refused(f"iss {issuer[:60]!r} is not the "
                           f"{provider} issuer")
        if not _aud_matches(claims, expected_aud):
            _emit_refused()
            raise _Refused("aud does not match the configured audience — "
                           "token was issued for another client")
        exp = claims.get("exp")
        try:
            exp = int(exp)
        except (TypeError, ValueError):
            exp = None
        if exp is None or exp <= 0 or exp > 10 ** 12:
            _emit_refused()
            raise _Refused("exp is missing or not a Unix timestamp")
        if time.time() - _skew() > exp:
            _emit_refused()
            raise _Refused(f"token expired at {exp} (clock skew "
                           f"{_skew()}s)")
    except _Refused as refused:
        return False, f"auth_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"auth_connect: verification failed — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    _store(run_ctx, {"provider": provider, "ok": True,
                     "sub": str(claims.get("sub") or "")[:128],
                     "email": str(claims.get("email") or "")[:128],
                     "claims": claims})
    sub = str(claims.get("sub") or "")
    if not sub or not _SUB_RE.match(sub):
        return False, "auth_connect: verified token carries no usable sub"
    email = str(claims.get("email") or "")
    who = f"sub={sub}" + (f" email={email}" if email else "")
    return True, (f"auth_connect: {provider} identity VERIFIED — {who}"
                  f" -> {{auth.claims}}"[:240])


def action_auth_decode_claims(params: dict,
                              run_ctx: dict) -> tuple[bool, str]:
    """UNSAFE decode — no signature check. For debugging only."""
    try:
        _, header, claims, _, _ = _token_parts(params)
    except _Refused as refused:
        return False, f"auth_connect: refused — {refused.reason}"
    _store(run_ctx, {"unverified": True, "header": header,
                     "claims": claims})
    sub = str(claims.get("sub") or "")
    email = str(claims.get("email") or "")
    return True, (f"auth_connect: UNVERIFIED claims (no signature check — "
                  f"never for access decisions): sub={sub[:64]} "
                  f"email={email[:64]} -> {{auth.claims}}"[:240])


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "auth-connect ready — Sign in with Google / Apple ID "
            "verification; set google_aud / apple_aud before verifying "
            "tokens")


def on_unload(ctx) -> None:
    ctx.log("info", "auth-connect unloaded")
