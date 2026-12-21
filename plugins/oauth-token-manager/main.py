# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — oauth-token-manager: the token-keeper for the pride.

Every publisher used to pull its own refresh/rotation; onboard_verify only
proved the token fresh ONCE. This plugin owns the lifecycle instead:

    oauth_register  stage a client (token/auth/revoke endpoints, grant,
                    scopes) + ONE admin approval before it becomes usable —
                    a prompt-injected tree cannot point credentials at an
                    attacker endpoint. Credentials (client_id/secret,
                    password grant) live ONLY in the admin-edited
                    `clients_json` secret, never in trees or the registry.
    oauth_refresh   exchange a code (authorization_code, PKCE S256), refresh
                    a token, or request client_credentials/password grants;
                    exponential backoff + error-code dictionary; result into
                    {oauth.<client>.fresh} etc.
    oauth_status    lifetime, 401 counters, masked hints, pending-authorization
                    URLs (PKCE verifier stored, never exposed).
    oauth_revoke    RFC 7009 revocation + local wipe.

Security spine:

- tokens live in a Fernet-encrypted store (kernel crypto, same as every
  fs-jailed secret) and NEVER leave it: journals, audit events and tree
  variables carry masked hints (`Ey12****`) and freshness flags only;
- refresh-token REUSE (a retired refresh token comes back, or the provider
  answers invalid_grant on a refresh) revokes the WHOLE TOKEN FAMILY
  (RFC 6749 BCP) and fires custom.oauth.family_revoked;
- the after_tool_call hook gives publishers transparent freshness: a 401
  on a registered publisher action triggers ONE debounced, bounded refresh;
  the hook is fail-open (an optimizer, not a gate) and never punishes a
  publisher on its own failure;
- network: stdlib urllib, https only, redirects refused, private/loopback/
  cloud-metadata targets refused unless the admin flips allow_private_addrs.

Plugin API 2.1 note: the `after_tool_call` decision point EXISTS since
2.0, so the transparent-refresh hook is implemented here; the explicit
`oauth_refresh` tree action stays available either way (the Ways/Ways Pro
path).
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import secrets as _secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
from contextlib import closing
from urllib.request import Request, build_opener

from aia import crypto as _kcrypto

PLUGIN_NAME = "oauth-token-manager"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

REGISTRY = "clients.json"           # metadata in the fs jail (NO credentials)
TOKENS = "tokens.enc"               # Fernet-encrypted token store
STATE_DB = "state.db"               # 401 counters (kernel-safe sqlite)

GRANTS = ("authorization_code", "client_credentials", "password")
CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
BACKOFF_LADDER_S = (5, 15, 45, 135, 300)
DEFAULT_DEBOUNCE_S = 60

CTX = None
_reconciler = None


# ----------------------------------------------------------------- helpers
def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        value = CTX.config(key)
    except Exception:
        value = None
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip()


def _secret_json() -> dict:
    """Admin-edited credentials: {client: {client_id, client_secret?, ...}}.
    Fernet-encrypted at rest by the kernel; read-only for this plugin."""
    if CTX is None:
        return {}
    try:
        raw = CTX.secret("clients_json") or ""
    except Exception:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _audit(event: str, data: dict) -> None:
    try:
        CTX.event_emit(event, data)
    except Exception:
        pass
    try:
        CTX.log("warn" if "refused" in event or "failed" in event or "revoked" in event
                else "info",
                f"security: {event} {json.dumps(data, ensure_ascii=False)[:200]}")
    except Exception:
        pass


def _store(run_ctx: dict, values: dict) -> None:
    try:
        run_ctx.setdefault("vars", {}).update(values)
    except Exception:
        pass


def mask(token: str) -> str:
    """Masked hint only — the audit trail and the trees never see a token."""
    token = str(token or "")
    if not token:
        return "(none)"
    return f"{token[:4]}****({len(token)})"


def _registry() -> dict:
    try:
        with open(CTX.data_path(REGISTRY), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_registry(reg: dict) -> None:
    with open(CTX.data_path(REGISTRY), "w", encoding="utf-8") as fh:
        json.dump(reg, fh, ensure_ascii=False, indent=1)


def _tokens() -> dict:
    """Decrypt the token store (kernel Fernet). One JSON blob per line."""
    try:
        with open(CTX.data_path(TOKENS), "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        if not lines:
            return {}
        data = json.loads(_kcrypto.decrypt(lines[-1]))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_tokens(tokens: dict) -> None:
    try:
        with open(CTX.data_path(TOKENS), "a", encoding="utf-8") as fh:
            fh.write(_kcrypto.encrypt(json.dumps(tokens, ensure_ascii=False)) + "\n")
    except Exception:
        pass


def _counter(client: str, key: str, delta: int = 1) -> int:
    try:
        with closing(sqlite3.connect(CTX.data_path(STATE_DB), timeout=15)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS counters("
                        " client TEXT, key TEXT, value INTEGER DEFAULT 0,"
                        " PRIMARY KEY(client, key))")
            con.execute("INSERT INTO counters(client, key, value) VALUES(?,?,?) "
                        "ON CONFLICT(client, key) DO UPDATE SET value=value+?",
                        [client, key, delta, delta])
            row = con.execute("SELECT value FROM counters WHERE client=? AND key=?",
                              [client, key]).fetchone()
            return int(row[0]) if row else 0
    except Exception:
        return 0


# ------------------------------------------------------------- network seam
def _no_redirect_opener():
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return build_opener(_NoRedirect)


def _url_allowed(url: str) -> tuple[bool, str]:
    """https-only, no userinfo, private/loopback/metadata refused by default."""
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme != "https" or not parts.netloc:
        return False, "token endpoints must be full https URLs"
    if parts.username or parts.password:
        return False, "userinfo in the endpoint URL is not allowed"
    host = parts.hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as exc:
        return False, f"cannot resolve endpoint host: {type(exc).__name__}"
    addrs = {i[4][0] for i in infos if i[0] in (socket.AF_INET, socket.AF_INET6)}
    if not addrs:
        return False, "endpoint host resolved to nothing"
    if (_cfg("allow_private_addrs", "0") or "0").lower() not in ("1", "true", "yes"):
        for addr in addrs:
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_unspecified):
                return False, (f"endpoint resolves to a private/loopback "
                               f"address ({ip}) — refused")
    return True, ""


def _post_form(url: str, fields: dict, basic_auth: str = "",
               timeout: float = 8.0) -> dict:
    """One token-endpoint call (form-encoded, RFC 6749). The RESPONSE BODY
    carries tokens and is NEVER returned raw or logged — only parsed fields
    survive, errors are statuses/reasons."""
    ok, reason = _url_allowed(url)
    if not ok:
        return {"ok": False, "status": 0, "json": None, "error": reason}
    headers = {"Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json",
               "User-Agent": "TarelGo-AIA-oauth-token-manager"}
    if basic_auth:
        headers["Authorization"] = "Basic " + base64.urlsafe_b64encode(
            basic_auth.encode()).decode().rstrip("=")
    data = urllib.parse.urlencode(fields).encode()
    req = Request(url, data=data, headers=headers, method="POST")
    try:
        with _no_redirect_opener().open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            try:
                return {"ok": True, "status": resp.status,
                        "json": json.loads(body or "{}"), "error": ""}
            except ValueError:
                return {"ok": False, "status": resp.status, "json": None,
                        "error": "non-JSON token response (body not logged)"}
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError):
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
                # RFC 6749 error codes: invalid_grant, invalid_client, ...
                return {"ok": False, "status": exc.code, "json": payload,
                        "error": str(payload.get("error") or f"HTTP {exc.code}")}
            except Exception:
                return {"ok": False, "status": exc.code, "json": None,
                        "error": f"HTTP {exc.code}"}
        return {"ok": False, "status": 0, "json": None,
                "error": f"{type(exc).__name__}: {exc}"}


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(_secrets.token_bytes(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


# ------------------------------------------------------------ registration
def _credentials_entry(client: str) -> dict | None:
    entry = _secret_json().get(client)
    return entry if isinstance(entry, dict) else None


def _reconcile_staged() -> None:
    """One reconciler cycle: the admin verdict turns staged registrations
    active (or refused). Runs every 10 s in a daemon thread."""
    reg = _registry()
    changed = False
    for client, entry in list(reg.items()):
        if entry.get("status") != "staged":
            continue
        approval_id = entry.get("approval_id")
        if not approval_id:
            continue
        try:
            verdict = CTX.approval_result(int(approval_id))
        except Exception:
            continue
        if verdict == "approved":
            entry["status"] = "active"
            entry["approved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            changed = True
            _audit("custom.oauth.registered", {"client": client,
                    "status": "activated", "approval_id": approval_id,
                    "grant": entry.get("grant")})
            CTX.log("info", f"oauth client '{client}' ACTIVATED "
                            f"(approval #{approval_id})")
        elif verdict == "rejected":
            entry["status"] = "refused"
            changed = True
            _audit("custom.oauth.refused", {"client": client,
                    "reason": "registration_rejected", "approval_id": approval_id})
            CTX.log("warn", f"oauth client '{client}' registration REJECTED "
                            f"(approval #{approval_id})")
    if changed:
        try:
            _save_registry(reg)
        except Exception:
            pass


def _reconciler_loop() -> None:
    while CTX is not None:
        try:
            _reconcile_staged()
        except Exception:
            pass
        time.sleep(10)


# --------------------------------------------------------------- the flows
def _client_for_action(action: str) -> str | None:
    for client, entry in _registry().items():
        if entry.get("status") == "active" and entry.get("publisher_action") == action:
            return client
    return None


def _token_request(client: str, entry: dict, fields: dict,
                   use_basic: bool = False) -> dict:
    creds = _credentials_entry(client) or {}
    basic = ""
    if use_basic and creds.get("client_id"):
        basic = f"{creds['client_id']}:{creds.get('client_secret') or ''}"
    else:
        if creds.get("client_id"):
            fields = {**fields, "client_id": creds["client_id"]}
        if creds.get("client_secret"):
            fields = {**fields, "client_secret": creds["client_secret"]}
    timeout = max(3, min(float(_cfg("refresh_timeout_s", "8") or 8), 15))
    return _post_form(entry["token_url"], fields, basic_auth=basic,
                      timeout=timeout)


def _hash_token(token: str) -> str:
    """Retired refresh tokens are stored HASHED ONLY — the registry file is
    plaintext metadata and must never carry replayable token material."""
    return hashlib.sha256(str(token).encode()).hexdigest()[:32]


def _apply_tokens(client: str, entry: dict, data: dict,
                  retired: list) -> tuple[bool, str]:
    """Merge one token response into the encrypted store. The provider may
    omit refresh_token on a refresh — keep the previous one then."""
    access = str(data.get("access_token") or "")
    if not access:
        return False, "no access_token in the response"
    tokens = _tokens()
    old = tokens.get(client) or {}
    retired.append(old.get("refresh_token") or "")
    tokens[client] = {
        "access_token": access,
        "refresh_token": str(data.get("refresh_token") or old.get("refresh_token") or ""),
        "token_type": data.get("token_type") or "Bearer",
        "scope": data.get("scope") or entry.get("scope") or "",
        "expires_at": time.time() + int(data.get("expires_in") or 3600),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _save_tokens(tokens)
    reg = _registry()
    centry = reg.get(client) or {}
    centry["expires_at"] = tokens[client]["expires_at"]
    centry["token_hint"] = mask(access)
    centry["updated_at"] = tokens[client]["updated_at"]
    centry["backoff_until"] = 0
    centry["backoff_step"] = 0
    centry["last_refresh"] = "ok"
    centry["last_refresh_at"] = tokens[client]["updated_at"]
    centry["retired_refresh"] = [h for h in
                                 (centry.get("retired_refresh") or [])[-9:]
                                 + [_hash_token(r) for r in retired] if h]
    _save_registry(reg)
    return True, f"token stored ({mask(access)}), expires in " \
                 f"{int(data.get('expires_in') or 3600)}s"


def _family_revoked(client: str, reason: str) -> None:
    """RFC 6749 BCP 2.4.1.1: a reused refresh token burns the whole family."""
    _save_tokens({k: v for k, v in _tokens().items() if k != client})
    reg = _registry()
    entry = reg.get(client) or {}
    entry["status"] = "revoked"
    entry["revoked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry["revoked_reason"] = reason[:200]
    _save_registry(reg)
    _audit("custom.oauth.family_revoked", {"client": client,
            "reason": reason[:150],
            "note": "refresh-token reuse detected — every token of this "
                    "family was wiped locally; re-register the client"})
    CTX.log("error", f"oauth family revoked for '{client}': {reason}")


def refresh_client(client: str, code: str = "", source: str = "action") \
        -> tuple[bool, str]:
    """The single refresh path (action + hook share it). Backoff-aware,
    error-code dictionary, reuse detection."""
    reg = _registry()
    entry = reg.get(client)
    if not entry:
        return False, f"client '{client}' is not registered"
    if entry.get("status") == "revoked":
        return False, f"client '{client}' token family is REVOKED — re-register"
    if entry.get("status") != "active":
        return False, f"client '{client}' is not active (register it first)"
    until = float(entry.get("backoff_until") or 0)
    if until > time.time():
        return False, (f"client '{client}' is backing off for "
                       f"{int(until - time.time())}s after the last failure")

    grant = entry.get("grant")
    creds = _credentials_entry(client)
    retired: list[str] = []
    if grant == "authorization_code" and code:
        fields = {"grant_type": "authorization_code", "code": code,
                  "redirect_uri": entry.get("redirect_uri") or ""}
        if entry.get("pkce"):
            verifier = entry.get("pending_verifier") or ""
            if not verifier:
                return False, "no pending PKCE verifier — call oauth_status first"
            fields["code_verifier"] = verifier
        fields = {k: v for k, v in fields.items() if v}
        res = _token_request(client, entry, fields,
                             use_basic=bool(entry.get("basic_auth")))
        if res["ok"]:
            ok, detail = _apply_tokens(client, entry, res["json"] or {}, retired)
            reg2 = _registry()
            reg2.get(client, {})["pending_verifier"] = ""
            _save_registry(reg2)
            return ok, detail
        _register_failure(client, res)
        return False, f"code exchange failed: {res['error']}"

    if grant == "client_credentials":
        fields = {"grant_type": "client_credentials"}
        if entry.get("scope"):
            fields["scope"] = entry["scope"]
        res = _token_request(client, entry, fields,
                             use_basic=bool(entry.get("basic_auth", True)))
        if res["ok"]:
            return _apply_tokens(client, entry, res["json"] or {}, retired)
        _register_failure(client, res)
        return False, f"client_credentials grant failed: {res['error']}"

    if grant == "password":
        if not (creds or {}).get("username") or not (creds or {}).get("password"):
            return False, ("password grant needs username/password in the "
                           "clients_json secret entry")
        fields = {"grant_type": "password",
                  "username": creds["username"], "password": creds["password"]}
        if entry.get("scope"):
            fields["scope"] = entry["scope"]
        res = _token_request(client, entry, fields,
                             use_basic=bool(entry.get("basic_auth")))
        if res["ok"]:
            return _apply_tokens(client, entry, res["json"] or {}, retired)
        _register_failure(client, res)
        return False, f"password grant failed: {res['error']}"

    # refresh grant (authorization_code without a fresh code)
    tokens = _tokens()
    refresh_token = (tokens.get(client) or {}).get("refresh_token") or ""
    if not refresh_token:
        return False, ("no refresh token stored — authorize first "
                       "(oauth_status shows the pending authorization URL)")
    if refresh_token and _hash_token(refresh_token) in \
            (entry.get("retired_refresh") or []):
        _family_revoked(client, "retired refresh token was reused")
        return False, "family revoked: a retired refresh token was reused"
    res = _token_request(client, entry,
                         {"grant_type": "refresh_token",
                          "refresh_token": refresh_token})
    if res["ok"]:
        return _apply_tokens(client, entry, res["json"] or {}, retired)
    error = str(res.get("error") or "")
    if res.get("status") == 400 and error == "invalid_grant":
        _family_revoked(client, "provider answered invalid_grant on refresh")
        return False, "family revoked: provider refused the refresh token"
    _register_failure(client, res)
    return False, f"refresh failed: {error or res.get('status')}"


def _register_failure(client: str, res: dict) -> None:
    """Error-code dictionary + exponential backoff; never stores token data."""
    error = str(res.get("error") or "")
    status = int(res.get("status") or 0)
    reg = _registry()
    entry = reg.get(client) or {}
    step = min(int(entry.get("backoff_step") or 0), len(BACKOFF_LADDER_S) - 1)
    note = ""
    if status == 400 and error == "invalid_client":
        note = "client credentials refused — check clients_json"
    elif status == 400 and error == "invalid_grant":
        note = "grant refused (code expired/used, or reuse detected)"
    elif status == 401:
        entry["auth401_count"] = int(entry.get("auth401_count") or 0) + 1
        _counter(client, "auth401")
        note = "endpoint answered 401"
    elif status == 429 or status >= 500:
        note = f"endpoint answered {status} — backoff"
    else:
        note = f"endpoint answered {status or '?'} ({error or 'network'})"
    entry["backoff_step"] = step + (1 if status in (429, 0) or status >= 500 else 0)
    entry["backoff_until"] = time.time() + BACKOFF_LADDER_S[step]
    entry["last_refresh"] = f"error: {note}"
    entry["last_refresh_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_registry(reg)
    _audit("custom.oauth.refresh_failed", {"client": client,
            "status": status, "error": error[:100], "note": note,
            "hint": "no token material is ever included in this event"})


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _reconciler
    CTX = ctx
    _reconciler = threading.Thread(target=_reconciler_loop,
                                   name="tarelgo-oauth-reconcile", daemon=True)
    _reconciler.start()
    reg = _registry()
    staged = sum(1 for e in reg.values() if e.get("status") == "staged")
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] v{PLUGIN_VERSION} loaded — "
                    f"{len(reg)} client(s) ({staged} staged), tokens Fernet-"
                    "encrypted, 401 auto-refresh "
                    f"{'ON' if (_cfg('auto_refresh', '1') or '1').lower() in ('1', 'true', 'yes') else 'OFF'}")


def on_unload(ctx) -> None:
    global CTX
    CTX = None  # stops the reconciler thread
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] unloaded — token store kept "
                    "encrypted in the fs jail")


def after_tool_call(payload: dict) -> dict:
    """Decision point (API 2.0): a publisher came back 401 -> one debounced,
    bounded refresh; the action detail invites the retry. FAIL-OPEN on
    purpose: an optimizer must never punish a publisher for its own crash."""
    try:
        if not isinstance(payload, dict) or payload.get("ok"):
            return {"verdict": "allow"}
        if (_cfg("auto_refresh", "1") or "1").lower() not in ("1", "true", "yes"):
            return {"verdict": "allow"}
        detail = str(payload.get("detail") or "")
        if "401" not in detail[:300]:
            return {"verdict": "allow"}
        client = _client_for_action(str(payload.get("action") or ""))
        if not client:
            return {"verdict": "allow"}
        reg = _registry()
        entry = reg.get(client) or {}
        debounce = max(10, int(_cfg("refresh_debounce_s", "60") or 60))
        last = float(entry.get("last_auto_refresh") or 0)
        if time.time() - last < debounce:
            return {"verdict": "allow"}   # somebody just refreshed — retry first
        entry["last_auto_refresh"] = time.time()
        _save_registry({**reg, client: entry})
        ok, note = refresh_client(client, source="hook")
        if ok:
            new_detail = detail[:300] + (f" | oauth-token-manager: client "
                                         f"'{client}' token refreshed "
                                         f"transparently — retry this node")
            return {"verdict": "modify", "payload": {**payload,
                                                     "detail": new_detail}}
        return {"verdict": "allow"}
    except Exception:
        return {"verdict": "allow"}


# ------------------------------------------------------------------ actions
def action_oauth_register(params, run_ctx) -> tuple[bool, str]:
    """Action node: oauth_register — STAGED registration + ONE approval."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        client = str(p.get("client") or "").strip().lower()
        if not CLIENT_RE.match(client):
            return False, "param 'client' must match " + CLIENT_RE.pattern
        grant = str(p.get("grant") or "").strip()
        if grant not in GRANTS:
            return False, f"grant must be one of: {', '.join(GRANTS)}"
        token_url = str(p.get("token_url") or "").strip()
        ok, reason = _url_allowed(token_url)
        if not ok:
            return False, f"token_url refused: {reason}"
        if not _credentials_entry(client):
            return False, (f"no credentials entry '{client}' in the "
                           "clients_json secret — add client_id (and "
                           "client_secret) there first; credentials never "
                           "travel through trees")
        reg = _registry()
        entry = {
            "status": "staged",
            "grant": grant,
            "token_url": token_url,
            "auth_url": str(p.get("auth_url") or "").strip(),
            "revoke_url": str(p.get("revoke_url") or "").strip(),
            "redirect_uri": str(p.get("redirect_uri") or "").strip(),
            "scope": str(p.get("scope") or "").strip(),
            "pkce": bool(p.get("pkce", grant == "authorization_code")),
            "basic_auth": bool(p.get("basic_auth", False)),
            "publisher_action": str(p.get("publisher_action") or "").strip(),
            "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        prompt = (f"[oauth-token-manager] activate client '{client}'?\n"
                  f"grant: {grant} | pkce: {entry['pkce']}\n"
                  f"token_url: {token_url}\n"
                  f"scope: {entry['scope'] or '(default)'}\n"
                  f"publisher_action: {entry['publisher_action'] or '(none)'}\n"
                  "Credentials live in the clients_json secret; approving "
                  "makes the client usable for refresh/revoke.")
        try:
            approval_id = CTX.approval_request(prompt, p.get("ttl_hours", 48))
        except Exception as exc:
            return False, f"kernel refused the registration approval: " \
                          f"{type(exc).__name__}: {exc}"
        entry["approval_id"] = int(approval_id)
        reg[client] = entry
        _save_registry(reg)
        _audit("custom.oauth.registered", {"client": client, "status": "staged",
                "approval_id": int(approval_id), "grant": grant})
        _store(run_ctx, {f"oauth.{client}.approval_id": int(approval_id),
                         f"oauth.{client}.status": "staged"})
        CTX.log("info", f"oauth client '{client}' staged — approval #{approval_id} "
                        "created (fail-closed until the Chief approves)")
        return True, f"client '{client}' staged — approval #{approval_id} pending"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_oauth_refresh(params, run_ctx) -> tuple[bool, str]:
    """Action node: oauth_refresh — code exchange / refresh / grant."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        reg = _registry()
        client = str(p.get("client") or "").strip().lower()
        if not client:
            active = [c for c, e in reg.items() if e.get("status") == "active"]
            if len(active) == 1:
                client = active[0]
            else:
                return False, ("param 'client' is required "
                               f"(active clients: {', '.join(active) or 'none'})")
        code = str(p.get("code") or "").strip()
        ok, detail = refresh_client(client, code=code, source="action")
        fresh = "fresh" if ok else "stale"
        _store(run_ctx, {f"oauth.{client}.fresh": fresh if ok else False,
                         f"oauth.{client}.last_refresh": detail})
        return (True, detail) if ok else (False, detail)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_oauth_status(params, run_ctx) -> tuple[bool, str]:
    """Action node: oauth_status — lifetime, counters, masked hints only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        reg = _registry()
        tokens = _tokens()
        asked = str((params or {}).get("client") or "").strip().lower()
        lines = ["oauth clients:"]
        for client, entry in sorted(reg.items()):
            if asked and client != asked:
                continue
            status = entry.get("status")
            lines.append(f"- {client}: {status} | grant {entry.get('grant')}"
                         f"{' + PKCE' if entry.get('pkce') else ''}"
                         f" | publisher {entry.get('publisher_action') or '-'}")
            if entry.get("approval_id") and status == "staged":
                lines.append(f"    approval #{entry['approval_id']} — waiting for the Chief")
            if status == "refused":
                lines.append("    registration was rejected — re-register if needed")
            if status == "revoked":
                lines.append(f"    family revoked ({entry.get('revoked_reason') or '?'}) "
                             "— re-register")
            if status == "active":
                tok = tokens.get(client) or {}
                left = int(float(tok.get("expires_at") or 0) - time.time())
                if tok:
                    lines.append(f"    token {mask(tok.get('access_token'))} "
                                 f"| {'FRESH' if left > 120 else f'expires in {max(left, 0)}s'}"
                                 f" | updated {tok.get('updated_at')}")
                else:
                    lines.append("    no token yet — authorize/refresh first")
                    if entry.get("grant") == "authorization_code":
                        lines.append(_auth_url_line(client, entry))
                lines.append(f"    401 count: {entry.get('auth401_count') or 0}"
                             f" | last refresh: {entry.get('last_refresh') or '-'}"
                             f" | backoff: {max(0, int(float(entry.get('backoff_until') or 0) - time.time()))}s")
        text = "\n".join(lines)
        _store(run_ctx, {"oauth.status_text": text})
        for client, entry in reg.items():
            _store(run_ctx, {f"oauth.{client}.status": entry.get("status")})
        return True, text
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _auth_url_line(client: str, entry: dict) -> str:
    creds = _credentials_entry(client) or {}
    params = {"response_type": "code", "client_id": creds.get("client_id") or ""}
    if entry.get("scope"):
        params["scope"] = entry["scope"]
    if entry.get("redirect_uri"):
        params["redirect_uri"] = entry["redirect_uri"]
    verifier, challenge = _pkce_pair()
    reg = _registry()
    entry["pending_verifier"] = verifier
    _save_registry({**reg, client: entry})
    if entry.get("pkce"):
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    query = urllib.parse.urlencode(params)
    return (f"    authorize: {entry.get('auth_url') or '(set auth_url)'}?{query}"
            " -> then oauth_refresh {client: '%s', code: '<code>'}" % client)


def action_oauth_revoke(params, run_ctx) -> tuple[bool, str]:
    """Action node: oauth_revoke — RFC 7009 + local wipe."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        client = str((params or {}).get("client") or "").strip().lower()
        entry = _registry().get(client)
        if not entry:
            return False, f"client '{client}' is not registered"
        tokens = _tokens()
        tok = tokens.get(client) or {}
        token_hint = mask(tok.get("access_token"))
        url = entry.get("revoke_url") or entry.get("token_url")
        note = ""
        if tok and url:
            creds = _credentials_entry(client) or {}
            fields = {"token": tok.get("refresh_token") or tok.get("access_token"),
                      "client_id": creds.get("client_id") or ""}
            if creds.get("client_secret") and not entry.get("basic_auth"):
                fields["client_secret"] = creds["client_secret"]
            res = _post_form(url, fields,
                             basic_auth=(f"{creds.get('client_id')}:"
                                         f"{creds.get('client_secret') or ''}"
                                         if entry.get("basic_auth") else ""),
                             timeout=max(3, min(float(_cfg("refresh_timeout_s", "8") or 8), 15)))
            note = "provider accepted" if res["ok"] else \
                f"provider answered {res.get('status') or '?'} ({res.get('error')})"
        _save_tokens({k: v for k, v in _tokens().items() if k != client})
        reg = _registry()
        centry = reg.get(client) or {}
        centry["status"] = "revoked"
        centry["revoked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        centry["revoked_reason"] = "oauth_revoke action"
        centry["pending_verifier"] = ""
        _save_registry(reg)
        _audit("custom.oauth.revoked", {"client": client, "token_hint": token_hint,
                "provider": note or "no token stored"})
        return True, f"client '{client}': local tokens wiped ({note or 'nothing to revoke at the provider'})"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
