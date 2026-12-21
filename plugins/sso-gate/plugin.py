# Copyright (c) 2026 TarelGo. License: MIT.

"""sso-gate — the instance-side receiver of the Nest single sign-on.

Flow (Nest 3.6 spec, variant A, kernel untouched):

  Nest dashboard "Open" -> JWT (HS256, 60 s, one-time jti)
        -> redirect https://<slug>.nest.domain/sso?token=...
        -> Nest landing (served through the proxy, Nest verifies its own
           signature and burns the jti in ITS ledger)
        -> auto-POST of the token to THIS plugin via the kernel's public
           door  POST /ingest/sso-gate?key=...  (the full URL with the
           key is configured once in Nest per instance)

Here the token is verified AGAIN, independently (fail-closed): signature
with NEST_SSO_KEY (read from the provisioning env), expiry, slug binding
and the one-time jti in the plugin's OWN fs-jailed ledger — so the
instance holds a verifiable SSO audit trail even when Nest is down (the
JWT is self-contained; only NEW tokens need Nest).

Stdlib only. on_ingest refusals are LOUD: raise -> kernel answers 500 and
the caller sees {ok:false}. Accepted logins emit custom.sso.login.
"""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
import urllib.parse

CTX = None
DB_PATH = None
_conn = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
  jti   TEXT PRIMARY KEY,     -- one-time, the ledger IS the replay guard
  sub   TEXT NOT NULL,
  slug  TEXT NOT NULL DEFAULT '',
  null1 TEXT NOT NULL DEFAULT '',
  exp   INTEGER NOT NULL,
  ip    TEXT NOT NULL DEFAULT '',
  ts    TEXT NOT NULL
);
"""

MAX_BODY_JSON = 16 * 1024


# --------------------------------------------------------------- helpers
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_decode(token, key):
    """HS256 verify (alg-pinned) -> payload dict | None."""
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


def _sso_key():
    """NEST_SSO_KEY from the provisioning env; secret nest_sso_key is the
    explicit fallback (admin-set on the Plugins page)."""
    env_name = "NEST_SSO_KEY"
    if CTX is not None:
        try:
            env_name = str(CTX.config("sso_key_env") or "NEST_SSO_KEY")
        except Exception:
            pass
    v = os.environ.get(env_name, "").strip()
    if v:
        return v
    if CTX is not None:
        try:
            v = str(CTX.secret("nest_sso_key") or "").strip()
        except Exception:
            v = ""
    return v


def _slug(value):
    import re
    s = str(value or "").strip().lower()
    return s if re.match(r"^[a-z0-9-]{3,32}$", s) else ""


def _token_from_event(event):
    """The door hands us JSON or a raw form body — accept both."""
    data = event.get("json")
    if isinstance(data, dict) and data.get("token"):
        return str(data.get("token"))
    raw = str(event.get("raw_text") or "")
    if raw and "=" in raw and len(raw) <= MAX_BODY_JSON:
        try:
            form = urllib.parse.parse_qs(raw, keep_blank_values=True)
            if form.get("token"):
                return str(form["token"][0])
        except Exception:
            pass
    if isinstance(data, dict):  # JWT-only body?
        for v in data.values():
            if isinstance(v, str) and v.count(".") == 2:
                return v
    return ""


# ------------------------------------------------------------------ state
def _init_db():
    global _conn
    if _conn is not None:
        return _conn
    path = CTX.data_path("sso.db") if CTX is not None else ":memory:"
    _conn = sqlite3.connect(path, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.executescript(_SCHEMA)
    _conn.commit()
    return _conn


def _prune(max_grants):
    cap = 2000
    try:
        cap = max(100, int(max_grants))
    except (TypeError, ValueError):
        pass
    _init_db().execute(
        "DELETE FROM grants WHERE jti NOT IN (SELECT jti FROM grants "
        "ORDER BY ts DESC LIMIT ?)", (cap,))
    _conn.commit()


def _verify(token, expect_slug=None, consume=True):
    """Full fail-closed verification. Returns (ok, payload|None, reason)."""
    key = _sso_key()
    if not key:
        return False, None, "no NEST_SSO_KEY — refusing (fail-closed)"
    payload = jwt_decode(token, key)
    if not payload:
        return False, None, "bad signature or shape"
    if int(payload.get("exp", 0)) < int(time.time()):
        return False, None, "token expired"
    slug = str(payload.get("slug") or "")
    if expect_slug and slug != expect_slug:
        return False, None, "slug mismatch (token for %r)" % slug
    allowed = ""
    if CTX is not None:
        try:
            allowed = _slug(CTX.config("allowed_slug"))
        except Exception:
            allowed = ""
    if allowed and slug != allowed:
        return False, None, "foreign slug (allowed %r)" % allowed
    if not _slug(slug):
        return False, None, "bad slug claim"
    if consume:
        conn = _init_db()
        try:
            conn.execute(
                "INSERT INTO grants (jti, sub, slug, null1, exp, ip, ts)"
                " VALUES (?,?,?,?,?,?,?)",
                (str(payload.get("jti") or ""), str(payload.get("sub") or ""),
                 slug, str(payload.get("null1") or ""),
                 int(payload.get("exp", 0)),
                 "", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            conn.commit()
        except sqlite3.IntegrityError:
            return False, None, "jti replay (already consumed)"
        if CTX is not None:
            try:
                _prune(CTX.config("max_grants") or "2000")
            except Exception:
                pass
    return True, payload, "valid"


# ------------------------------------------------------------------- hooks
def on_load(ctx):
    global CTX
    CTX = ctx
    _init_db()
    try:
        ctx.log("info", "[plugin:sso-gate] loaded; sso_key_env=%s slug=%s" % (
            ctx.config("sso_key_env") or "NEST_SSO_KEY",
            ctx.config("allowed_slug") or "(any)"))
    except Exception:
        pass


def on_ingest(ctx, event: dict) -> None:
    """The kernel already checked the bearer key, body cap and rate. The
    SSO verification itself is fail-closed: raise = 500 = refused."""
    global CTX
    CTX = ctx
    _init_db()
    token = _token_from_event(event)
    if not token:
        try:
            ctx.log("warn", "[plugin:sso-gate] refused: no token in delivery")
            ctx.event_emit("custom.sso.denied", {"reason": "no token"})
        except Exception:
            pass
        raise ValueError("no token")
    ok, payload, reason = _verify(token, consume=True)
    if not ok:
        try:
            ctx.log("warn", "[plugin:sso-gate] refused: %s" % reason)
            ctx.event_emit("custom.sso.denied", {"reason": reason})
        except Exception:
            pass
        raise ValueError("sso refused: %s" % reason)
    sub = str(payload.get("sub") or "")
    slug = str(payload.get("slug") or "")
    try:
        ctx.log("info", "[plugin:sso-gate] grant sub=%s slug=%s jti=%s" % (
            sub, slug, str(payload.get("jti"))[:6]))
        ctx.event_emit("custom.sso.login",
                       {"sub": sub, "slug": slug,
                        "null1": str(payload.get("null1") or ""),
                        "jti": str(payload.get("jti") or ""),
                        "exp": payload.get("exp")})
    except Exception:
        pass  # observation never gates the grant


# ----------------------------------------------------------------- actions
def action_sso_verify(params, run_ctx):
    """Verify one token WITHOUT consuming the jti (offline check tool)."""
    token = str((params or {}).get("token") or "")
    if not token:
        return False, "no token given"
    ok, payload, reason = _verify(token, consume=False)
    if not ok:
        return False, "sso_verify: %s" % reason
    return True, ("valid JWT for %s (slug %s, exp %s)" % (
        payload.get("sub"), payload.get("slug"), payload.get("exp")))


def action_sso_grants(params, run_ctx):
    """The instance-side SSO audit trail (bounded ledger tail)."""
    conn = _init_db()
    limit = 20
    try:
        limit = max(1, min(200, int((params or {}).get("limit") or 20)))
    except (TypeError, ValueError):
        pass
    rows = conn.execute("SELECT sub, slug, null1, ts, exp FROM grants "
                        "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    items = [dict(r) for r in rows]
    cap = "2000"
    if CTX is not None:
        try:
            cap = str(CTX.config("max_grants") or "2000")
        except Exception:
            cap = "2000"
    return True, ("recent SSO grants: %d (cap %s); latest: %s" % (
        len(items), cap,
        items[0]["sub"] + " @ " + items[0]["ts"] if items else "none"))
