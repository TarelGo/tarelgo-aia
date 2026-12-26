# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — servicedesk-connect: three service desks behind one bridge.

The integrations wave, support-desk edition. ONE plugin owns the category:

    Zendesk    HTTP basic "<email>/token:<api_token>" on your subdomain
    Freshdesk  HTTP basic "<api_key>:X" on your subdomain
    Intercom   Bearer access token on api.intercom.io

Actions (all return (ok, detail), never raise):
    sd_providers      the catalog + the exact secret format per desk
    sd_test           cheap authenticated ping (auth check only)
    sd_call           generic bridge to any documented endpoint
    sd_create_ticket  pre-mapped ticket create per desk
    sd_search         pre-mapped search per desk

Security posture:
  - https ONLY, including the admin-provisioned subdomain hosts
    (validated with urlparse, no userinfo, hostname regex);
  - secrets never leave the Fernet store except into the auth header and
    never appear in details, logs or events;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    outbound bodies and inbound answers are capped;
  - every refusal (unknown desk, missing or malformed credentials,
    non-https target, bad path) is audited as custom.servicedesk.refused.
"""
import base64
import json
import re
from urllib.parse import quote, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-servicedesk-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
MAX_BODY_BYTES = 64 * 1024
DETAIL_TEXT_CAP = 160

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:$-]{0,300}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_SUB_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}$")
_TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")

PROVIDERS = {
    "zendesk": {
        "label": "Zendesk", "cred": "json", "secret": "zendesk_creds",
        "cred_keys": ("subdomain", "email", "api_token"),
        "format": '{"subdomain": "yourco", "email": "agent@yourco.com", '
                  '"api_token": "..."}  (HTTP basic <email>/token:<api_token>)',
        "test": ("GET", "tickets.json", {"per_page": "1"}),
    },
    "freshdesk": {
        "label": "Freshdesk", "cred": "json", "secret": "freshdesk_creds",
        "cred_keys": ("subdomain", "api_key"),
        "format": '{"subdomain": "yourco", "api_key": "..."}  '
                  '(HTTP basic <api_key>:X)',
        "test": ("GET", "tickets", {"per_page": "1"}),
    },
    "intercom": {
        "label": "Intercom", "cred": "plain", "secret": "intercom_token",
        "format": "access token as plain text (Authorization: Bearer)",
        "base": "https://api.intercom.io",
        "test": ("GET", "admins", {}),
    },
}

JSON_SECRET_PROVIDERS = ("zendesk", "freshdesk")


class _Refused(Exception):
    """A loud, auditable refusal — caught by the action wrapper."""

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


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["servicedesk"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.servicedesk.refused",
                       {"plugin": "servicedesk-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _valid_https_url(url: str, what: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise _Refused(f"{what} must start with https:// (got {url[:60]!r})")
    host = (parsed.hostname or "").lower()
    if not _HOST_RE.match(host):
        raise _Refused(f"{what} host is not a valid hostname (got {host[:60]!r})")
    if parsed.username or parsed.password:
        raise _Refused(f"{what} must not embed credentials in the URL")
    return url.rstrip("/")


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: {clean[:80]!r}")
    return clean


def _validate_subdomain(value: str, what: str) -> str:
    clean = str(value or "").strip().lower()
    if not _SUB_RE.match(clean):
        raise _Refused(f"{what} subdomain must be letters/digits/dashes, no "
                       f"paths or symbols (got {clean[:60]!r})")
    return clean


def _validate_ticket_id(value: str) -> str:
    clean = str(value or "").strip()
    if not _TICKET_RE.match(clean):
        raise _Refused(f"ticket id has characters outside the allowlist: "
                       f"{clean[:60]!r}")
    return clean


# ------------------------------------------------------------- credentials
def _secret_raw(secret_name: str) -> str:
    try:
        raw = CTX.secret(secret_name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    return raw.strip()


def _creds(provider: str):
    """-> plain token (str) or JSON creds (dict); raises _Refused."""
    spec = PROVIDERS[provider]
    raw = _secret_raw(spec["secret"])
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the Plugins page")
    if spec["cred"] == "plain":
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Refused(f"secret '{spec['secret']}' must be JSON: {spec['format']}") from None
    if not isinstance(data, dict):
        raise _Refused(f"secret '{spec['secret']}' must be a JSON object: {spec['format']}")
    missing = [k for k in spec["cred_keys"] if not str(data.get(k) or "").strip()]
    if missing:
        raise _Refused(f"secret '{spec['secret']}' misses {missing} — format: {spec['format']}")
    return data


# ------------------------------------------------------------------- URLs
def _base_url(provider: str, creds) -> str:
    if provider == "intercom":
        return str(PROVIDERS["intercom"]["base"])
    if provider == "zendesk":
        sub = _validate_subdomain(creds["subdomain"], "zendesk")
        return f"https://{sub}.zendesk.com/api/v2"
    return f"https://{_validate_subdomain(creds['subdomain'], 'freshdesk')}" \
           f".freshdesk.com/api/v2"


# ------------------------------------------------------------------- auth
def _auth_headers(provider: str, creds, params: dict) -> tuple[dict, dict]:
    headers = {"Accept": "application/json"}
    if provider == "intercom":
        return {**headers, "Authorization": f"Bearer {creds}"}, params
    if provider == "zendesk":
        basic = base64.b64encode(
            f"{creds['email']}/token:{creds['api_token']}".encode()).decode()
        return {**headers, "Authorization": f"Basic {basic}"}, params
    basic = base64.b64encode(f"{creds['api_key']}:X".encode()).decode()
    return {**headers, "Authorization": f"Basic {basic}"}, params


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


def _api_call(provider: str, method: str, path: str, params: dict | None = None,
              data=None, creds=None) -> tuple[bool, int, str]:
    """One HTTP exchange against the desk. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    base = _base_url(provider, creds)
    url = f"{base}/{clean_path}" if clean_path else base
    call_params = {str(k): str(v) for k, v in (params or {}).items()}
    headers, call_params = _auth_headers(provider, creds, call_params)
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("data must be a JSON object (dict)")
        body = json.dumps(data).encode()
        if len(body) > MAX_BODY_BYTES:
            raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body)
    return 200 <= status < 300, status, text


def _run(provider: str, method: str, path: str, params=None, data=None
         ) -> tuple[bool, int, str]:
    return _api_call(provider, method, path, params=params, data=data)


# ----------------------------------------------------------------- output
def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _extract_ticket(parsed) -> str:
    if isinstance(parsed, dict):
        for key in ("id", "ticket_id"):
            if parsed.get(key) is not None:
                return str(parsed[key])[:64]
        for key in ("ticket", "data", "result", "contact"):
            value = parsed.get(key)
            if isinstance(value, dict) and value.get("id") is not None:
                return str(value["id"])[:64]
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"servicedesk_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_sd_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"servicedesk_connect: {len(catalog)} service desks available "
                  f"({', '.join(sorted(catalog))}) -> {{servicedesk.providers}}")


def action_sd_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"servicedesk_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _run(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"servicedesk_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"servicedesk_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_sd_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"servicedesk_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"servicedesk_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"servicedesk_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}")
    return ok_detail, detail


def action_sd_create_ticket(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"servicedesk_connect: unknown provider {provider[:40]!r}"
    subject = str(params.get("subject") or "").strip()
    body_text = str(params.get("body") or "").strip()
    data = params.get("data") if isinstance(params.get("data"), dict) else {}
    if not subject and not data:
        return False, "servicedesk_connect: 'subject' (+ optional 'body') or " \
                      "'data' is required"
    try:
        if provider == "zendesk":
            payload = data or {"ticket": {
                "subject": subject[:300],
                "comment": {"body": body_text[:8000] or subject[:300]},
            }}
            ok, status, text = _run(provider, "POST", "tickets.json",
                                    data=payload)
        elif provider == "freshdesk":
            payload = data or {
                "subject": subject[:300],
                "description": body_text[:8000] or subject[:300],
                "status": _int_or(params.get("status"), 2),
                "priority": max(1, min(_int_or(params.get("priority"), 2), 4)),
            }
            ok, status, text = _run(provider, "POST", "tickets", data=payload)
        else:   # intercom
            if data:
                payload = dict(data)
                payload.setdefault("role", "user")
                ok, status, text = _run(provider, "POST", "contacts",
                                        data=payload)
            else:
                ok, status, text = _run(provider, "POST", "tickets", data={
                    "ticket_attributes": {
                        "_default_title_": subject[:300],
                        "_default_description_": body_text[:8000],
                    },
                    "conversation_parts": [],
                })
    except _Refused as refused:
        _emit_refused()
        return False, f"servicedesk_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"servicedesk_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                "create ticket")
    parsed = _parse_json(text)
    new_id = _extract_ticket(parsed) if ok_detail else ""
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("servicedesk", {})["ticket_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — new ticket id {new_id}"
    return ok_detail, detail


def action_sd_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"servicedesk_connect: unknown provider {provider[:40]!r}"
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "servicedesk_connect: 'query' is required"
    limit = max(1, min(_int_or(params.get("limit"), 10), 50))
    try:
        if provider == "zendesk":
            ok, status, text = _run(provider, "GET", "search.json",
                                    params={"query": query[:200],
                                            "per_page": str(limit)})
        elif provider == "freshdesk":
            escaped = query.replace("\\", "\\\\").replace("'", "\\'")[:180]
            ok, status, text = _run(provider, "GET", "search/tickets",
                                    params={"query": f'"subject:\'{escaped}\'"'})
        else:   # intercom
            ok, status, text = _run(provider, "POST", "contacts/search", data={
                "query": {"field": "email", "operator": "=",
                          "value": query[:200]},
                "pagination": {"per_page": limit},
            })
    except _Refused as refused:
        _emit_refused()
        return False, f"servicedesk_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"servicedesk_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"search '{query[:60]}'")
    if ok_detail:
        parsed = _parse_json(text)
        count = 0
        if isinstance(parsed, dict):
            for key in ("results", "tickets", "data", "contacts"):
                if isinstance(parsed.get(key), list):
                    count = len(parsed[key])
                    break
        return True, f"servicedesk_connect: {provider} search '{query[:60]}' — " \
                      f"HTTP {status}, ~{count} hit(s) -> {{servicedesk.result}}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "servicedesk-connect ready — Zendesk / Freshdesk / "
            "Intercom behind one bridge; set per-desk secrets on the "
            "Plugins page (see sd_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "servicedesk-connect unloaded")
