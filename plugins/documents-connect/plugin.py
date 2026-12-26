# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — documents-connect: two e-signature platforms, one bridge.

The integrations wave, documents & signatures edition:

    DocuSign   OAuth access token + account id on your eSignature host
               (JSON secret; demo.na.docusign.net for the demo env)
    PandaDoc   Bearer API token on api.pandadoc.com

Actions (all return (ok, detail), never raise):
    dcm_providers        the catalog + the exact secret format per platform
    dcm_test             cheap authenticated ping (auth check only)
    dcm_call             generic bridge to any documented endpoint
    dcm_create_document  pre-mapped create (DocuSign envelope, PandaDoc
                         document) — the document/envelope id lands in
                         vars["documents"]["document_id"]
    dcm_document_status  pre-mapped status fetch per platform

Security posture:
  - https ONLY, including the admin-provisioned DocuSign API host
    (validated with urlparse, no userinfo, hostname regex) — that host is
    additionally pinned to *.docusign.net;
  - secrets never leave the Fernet store except into the auth header and
    never appear in details, logs or events;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    outbound bodies and inbound answers are capped, envelope ids are
    validated against a strict charset;
  - every refusal (unknown platform, missing or malformed credentials,
    non-https or off-pinned target, bad id) is audited as
    custom.documents.refused.
"""
import base64
import json
import re
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-documents-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
MAX_BODY_BYTES = 64 * 1024
DETAIL_TEXT_CAP = 160

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:${}-]{0,300}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_ENVELOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{6,63}$")
_DOC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{4,79}$")

PROVIDERS = {
    "docusign": {
        "label": "DocuSign eSignature", "cred": "json",
        "cred_keys": ("access_token", "account_id", "api_host"),
        "format": '{"access_token": "...", "account_id": "xxxx-...-...", '
                  '"api_host": "https://demo.docusign.net" | '
                  '"https://na2.docusign.net" | ...}  (Bearer)',
        "secret": "docusign_creds",
        "test": ("GET", "accounts/{account_id}", {}),
    },
    "pandadoc": {
        "label": "PandaDoc", "cred": "plain", "secret": "pandadoc_token",
        "format": "API token as plain text (Authorization: Bearer)",
        "base": "https://api.pandadoc.com",
        "test": ("GET", "public/v1/documents", {"count": "1"}),
    },
}

JSON_SECRET_PROVIDERS = ("docusign",)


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


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["documents"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.documents.refused", {"plugin": "documents-connect"})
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


def _docusign_host(creds: dict) -> str:
    url = _valid_https_url(str(creds.get("api_host") or "").strip(),
                           "docusign api_host")
    host = (urlparse(url).hostname or "").lower()
    if host != "docusign.net" and not host.endswith(".docusign.net"):
        raise _Refused("docusign api_host must be a host under docusign.net "
                       f"(got {host[:60]!r})")
    return url


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: {clean[:80]!r}")
    return clean


def _validate_envelope(value: str, what: str = "envelope id") -> str:
    clean = str(value or "").strip()
    if not _ENVELOPE_RE.match(clean):
        raise _Refused(f"{what} has characters outside the allowlist: "
                       f"{clean[:60]!r}")
    return clean


def _validate_doc_id(value: str) -> str:
    clean = str(value or "").strip()
    if not _DOC_RE.match(clean):
        raise _Refused(f"document id has characters outside the allowlist: "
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
    if provider == "pandadoc":
        return str(PROVIDERS["pandadoc"]["base"])
    return f"{_docusign_host(creds)}/restapi/v2.1"


def _docusign_account(creds: dict) -> str:
    return _validate_envelope(str(creds.get("account_id") or ""), "account id")


# ------------------------------------------------------------------- auth
def _auth_headers(provider: str, creds, params: dict) -> tuple[dict, dict]:
    headers = {"Accept": "application/json"}
    if provider == "docusign":
        token = str(creds["access_token"])
        return {**headers, "Authorization": f"Bearer {token}"}, params
    return {**headers, "Authorization": f"Bearer {creds}"}, params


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
    """One HTTP exchange against the platform. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    base = _base_url(provider, creds)
    if provider == "docusign":
        clean_path = clean_path.replace("{account_id}", _docusign_account(creds))
        if "{account_id}" in clean_path:
            raise _Refused("docusign paths still carry an {{account_id}} "
                           "placeholder after substitution")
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


def _extract_doc_id(parsed) -> str:
    if isinstance(parsed, dict):
        for key in ("envelopeId", "id", "uuid", "document_id"):
            if parsed.get(key) is not None:
                return str(parsed[key])[:64]
        for key in ("data", "result"):
            value = parsed.get(key)
            if isinstance(value, dict) and value.get("id") is not None:
                return str(value["id"])[:64]
    return ""


def _extract_status(parsed) -> str:
    if isinstance(parsed, dict):
        for key in ("status", "status2", "envelope_status"):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                return value[:40]
        data = parsed.get("data")
        if isinstance(data, dict) and isinstance(data.get("status"), str):
            return data["status"][:40]
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"documents_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_dcm_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"documents_connect: {len(catalog)} e-signature platforms "
                  f"available ({', '.join(sorted(catalog))}) -> "
                  f"{{documents.providers}}")


def action_dcm_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"documents_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _run(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"documents_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"documents_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_dcm_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"documents_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"documents_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"documents_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}")
    return ok_detail, detail


def action_dcm_create_document(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"documents_connect: unknown provider {provider[:40]!r}"
    data = params.get("data")
    if not isinstance(data, dict) or not data:
        return False, "documents_connect: 'data' must be a non-empty JSON object"
    try:
        if provider == "docusign":
            payload = dict(data)
            payload.setdefault("status", "sent")
            ok, status, text = _run(provider, "POST",
                                    "accounts/{account_id}/envelopes",
                                    data=payload)
        else:   # pandadoc
            payload = dict(data)
            ok, status, text = _run(provider, "POST", "public/v1/documents",
                                    data=payload)
    except _Refused as refused:
        _emit_refused()
        return False, f"documents_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"documents_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                "create document")
    parsed = _parse_json(text)
    new_id = _extract_doc_id(parsed) if ok_detail else ""
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("documents", {})["document_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — new document id {new_id}"
    return ok_detail, detail


def action_dcm_document_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"documents_connect: unknown provider {provider[:40]!r}"
    doc_id = str(params.get("document_id") or "").strip()
    if not doc_id:
        return False, "documents_connect: 'document_id' is required"
    try:
        if provider == "docusign":
            clean = _validate_envelope(doc_id, "envelope id")
            ok, status, text = _run(
                provider, "GET",
                f"accounts/{{account_id}}/envelopes/{clean}")
        else:
            clean = _validate_doc_id(doc_id)
            ok, status, text = _run(provider, "GET",
                                    f"public/v1/documents/{clean}/details")
    except _Refused as refused:
        _emit_refused()
        return False, f"documents_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"documents_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"status {doc_id[:40]}")
    state = _extract_status(_parse_json(text)) if ok_detail else ""
    if state:
        try:
            run_ctx.setdefault("vars", {}).setdefault("documents", {})["status"] = state
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — status: {state}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "documents-connect ready — DocuSign / PandaDoc behind "
            "one bridge; set per-platform secrets on the Plugins page "
            "(see dcm_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "documents-connect unloaded")
