# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — erp-connect: 1C and Tally behind one bridge.

The integrations wave, ERP & accounting edition:

    1C:Enterprise  OData /standard.odata v4 — HTTP basic on YOUR publish
                   URL (url, username, password); JSON payloads ($format).
                   Cyrillic entity paths are percent-encoded automatically.
    TallyPrime     the local XML gateway (host:port, default 9000) —
                   Export envelopes (REPORTNAME + SVFROMDATE/SVTODATE).
                   Tally has NO authentication and NO TLS: the plugin
                   therefore REFUSES public hosts entirely — only
                   loopback / private-range targets are allowed, plain
                   http included.

Actions (all return (ok, detail), never raise):
    erp_providers    the catalog + the exact secret format per ERP
    erp_test         cheap authenticated ping (1C $metadata head, Tally
                     tiny DayBook export)
    erp_call         generic bridge to any documented OData resource of
                     the configured 1C instance (GET/POST)
    erp_odata_query  pre-mapped 1C OData GET with $-options (filter,
                     top, select, orderby) and OData string escaping
    erp_tally_export pre-mapped Tally Export envelope build + send

Security posture:
  - 1C publish URLs must be https UNLESS the host is loopback/private
    (same policy as mcp-bridge for self-hosted servers); Tally targets
    must be private, always;
  - secrets never leave the Fernet store except into the auth header and
    never appear in details, logs or events;
  - OData paths are allowlisted ($, unicode letters, digits, dots,
    parens, slashes, dashes — no quotes/backslashes), $-option values are
    escaped (quotes doubled), Tally XML values are xml-escaped and size-
    capped, outbound bodies and inbound answers are capped;
  - every refusal (unknown ERP, missing or malformed credentials,
    non-private Tally host, bad path) is audited as custom.erp.refused.
"""
import base64
import ipaddress
import json
import re
from urllib.parse import quote, urlparse
from xml.sax.saxutils import escape as _xml_escape

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-erp-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
MAX_BODY_BYTES = 64 * 1024
DETAIL_TEXT_CAP = 160

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[\w.()/\-$]{0,300}$", re.UNICODE)
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_ODATA_QUERY_KEYS = ("$filter", "$select", "$top", "$skip", "$orderby",
                     "$search", "$count", "$expand")
_TALLY_REPORT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_ ]{0,60}$")
_DATE_RE = re.compile(r"^\d{8}$")

PROVIDERS = {
    "1c": {
        "label": "1C:Enterprise (OData)",
        "cred": "json", "secret": "onec_creds",
        "cred_keys": ("url", "username", "password"),
        "format": '{"url": "https://erp.yourco.ru/erppub", "username": "od", '
                  '"password": "..."}  (the standard.odata publish URL, '
                  'https for public hosts; plain http only on the LAN)',
        "test": ("GET", "$metadata", {}),
    },
    "tally": {
        "label": "TallyPrime (XML gateway)",
        "cred": "json", "secret": "tally_creds",
        "cred_keys": ("host",),
        "format": '{"host": "127.0.0.1", "port": 9000}  (TallyPrime XML '
                  'gateway on the LAN; Tally has no auth — private hosts '
                  'ONLY)',
        "test": ("POST", "", {}),
    },
}

JSON_SECRET_PROVIDERS = ("1c", "tally")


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
        run_ctx.setdefault("vars", {})["erp"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.erp.refused", {"plugin": "erp-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _is_private_host(host: str) -> bool:
    """Loopback, link-local or RFC1918 — the only targets Tally (and
    plain-http 1C) are allowed to use."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host_l = host.lower()
        return host_l in ("localhost",) or host_l.endswith(".local")
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _validate_service_url(url: str, what: str,
                          allow_private_http: bool) -> str:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http"):
        raise _Refused(f"{what} must start with https:// (or http:// on the "
                       f"private LAN) — got {url[:60]!r}")
    if not _HOST_RE.match(host):
        raise _Refused(f"{what} host is not a valid hostname (got {host[:60]!r})")
    if parsed.username or parsed.password:
        raise _Refused(f"{what} must not embed credentials in the URL")
    if scheme == "http":
        if not allow_private_http or not _is_private_host(host):
            raise _Refused(f"{what} plain http is allowed ONLY for "
                           "loopback/private hosts — use https")
    elif not (_is_private_host(host) or parsed.port in (None, 443)):
        pass   # https is fine anywhere
    return url.rstrip("/")


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean or "'" in clean or '"' in clean:
        raise _Refused("path contains forbidden characters (.., backslash, "
                       "percent, quotes)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: "
                       f"{clean[:80]!r}")
    return clean


# ------------------------------------------------------------- credentials
def _secret_raw(secret_name: str) -> str:
    try:
        raw = CTX.secret(secret_name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    return raw.strip()


def _creds(provider: str):
    """-> JSON creds (dict); raises _Refused."""
    spec = PROVIDERS[provider]
    raw = _secret_raw(spec["secret"])
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the Plugins page")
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
def _onec_base(creds: dict) -> str:
    url = _validate_service_url(str(creds["url"]).strip(), "1c url",
                                allow_private_http=True)
    return f"{url}/odata/standard.odata"


def _tally_base(creds: dict) -> str:
    host = str(creds["host"]).strip().lower()
    if not _HOST_RE.match(host) and not _is_private_host(host):
        raise _Refused(f"tally host is not a valid hostname (got {host[:40]!r})")
    if not _is_private_host(host):
        raise _Refused("tally has no authentication — the gateway host must be "
                       f"loopback or a private-range address (got {host[:40]!r})")
    port = _int_or(creds.get("port"), 9000)
    if port < 1 or port > 65535:
        raise _Refused(f"tally port is out of range (got {port})")
    return f"http://{host}:{port}"


# ------------------------------------------------------------------- auth
def _onec_headers(creds: dict, params: dict) -> tuple[dict, dict]:
    basic = base64.b64encode(
        f"{creds['username']}:{creds['password']}".encode()).decode()
    return {"Accept": "application/json",
            "Authorization": f"Basic {basic}"}, params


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
    """One HTTP exchange against the ERP. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    call_params = {str(k): str(v) for k, v in (params or {}).items()}
    body = None
    if provider == "1c":
        base = _onec_base(creds)
        url = f"{base}/{quote(clean_path, safe='/$()')}" if clean_path else base
        headers, call_params = _onec_headers(creds, call_params)
        call_params.setdefault("$format", "json")
        if data is not None:
            if not isinstance(data, dict):
                raise _Refused("data must be a JSON object (dict)")
            body = json.dumps(data).encode()
            if len(body) > MAX_BODY_BYTES:
                raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
            headers = {**headers, "Content-Type": "application/json"}
        if method == "POST" and not clean_path:
            raise _Refused("1c POST needs a resource path (an entity set)")
    else:   # tally
        if method != "POST":
            raise _Refused("tally is XML-over-POST only")
        if clean_path:
            raise _Refused("tally posts to the gateway root — put the report "
                           "into params (see erp_tally_export)")
        base = _tally_base(creds)
        url = base
        headers = {"Content-Type": "text/xml; charset=utf-8",
                   "Accept-Charset": "utf-8"}
        request_xml = str((data or {}).get("xml") or "") \
            if isinstance(data, dict) else ""
        if not request_xml:
            raise _Refused("tally needs params.data.xml — a TallyRequest "
                           "envelope (build one with erp_tally_export)")
        body = request_xml.encode("utf-8")
        if len(body) > MAX_BODY_BYTES:
            raise _Refused(f"XML body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body)
    return 200 <= status < 300, status, text


def _run(provider: str, method: str, path: str, params=None, data=None
         ) -> tuple[bool, int, str]:
    return _api_call(provider, method, path, params=params, data=data)


# ------------------------------------------------------------- tally glue
def _tally_export_envelope(report: str, from_date: str, to_date: str,
                           company: str = "") -> str:
    variables = "<SVFROMDATE>{}</SVFROMDATE><SVTODATE>{}</SVTODATE>".format(
        _xml_escape(from_date), _xml_escape(to_date))
    if company:
        variables += f"<SVCURRENTCOMPANY>{_xml_escape(company)}</SVCURRENTCOMPANY>"
    return (
        "<ENVELOPE>"
        "<HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER>"
        "<BODY><EXPORTDATA><REQUESTDESC>"
        f"<REPORTNAME>{_xml_escape(report)}</REPORTNAME>"
        f"<STATICVARIABLES>{variables}</STATICVARIABLES>"
        "</REQUESTDESC></EXPORTDATA></BODY>"
        "</ENVELOPE>"
    )


# ----------------------------------------------------------------- output
def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"erp_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


def _escape_odata(value: str) -> str:
    """Escape a raw value that will land inside an OData $filter string."""
    return value.replace("'", "''")[:300]


# ---------------------------------------------------------------- actions
def action_erp_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"erp_connect: {len(catalog)} ERPs available "
                  f"({', '.join(sorted(catalog))}) -> {{erp.providers}}")


def action_erp_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"erp_connect: unknown ERP {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        if provider == "1c":
            ok, status, text = _run(provider, "GET", "$metadata")
        else:
            ok, status, text = _run(provider, "POST", "", data={"xml":
                _tally_export_envelope("DayBook", "20260401", "20260402")})
    except _Refused as refused:
        _emit_refused()
        return False, f"erp_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"erp_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_erp_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"erp_connect: unknown ERP {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"erp_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"erp_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}" if path else "call")
    return ok_detail, detail


def action_erp_odata_query(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"erp_connect: unknown ERP {provider[:40]!r}"
    if provider != "1c":
        _emit_refused()
        return False, "erp_connect: erp_odata_query is the 1C OData mapping — " \
                      "use erp_tally_export for Tally"
    resource = str(params.get("resource") or "").strip()
    if not resource:
        return False, "erp_connect: 'resource' is required (e.g. " \
                      "Catalog_Контрагенты)"
    query = params.get("query") if isinstance(params.get("query"), dict) else {}
    call_params: dict = {}
    for key in _ODATA_QUERY_KEYS:
        if key in query and str(query[key]).strip():
            call_params[key] = _escape_odata(str(query[key])) \
                if key in ("$filter", "$search", "$orderby", "$expand") \
                else str(query[key])[:200]
    top = _int_or(query.get("$top"), 0)
    if top:
        call_params["$top"] = str(max(1, min(top, 100)))
    try:
        ok, status, text = _run(provider, "GET", resource, params=call_params)
    except _Refused as refused:
        _emit_refused()
        return False, f"erp_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"erp_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"odata {resource[:60]}")
    if ok_detail:
        parsed = _parse_json(text)
        count = 0
        if isinstance(parsed, dict):
            value = parsed.get("value")
            if isinstance(value, list):
                count = len(value)
        return True, f"erp_connect: 1C odata {resource[:60]} — HTTP {status}, " \
                      f"~{count} row(s) -> {{erp.result}}"
    return ok_detail, detail


def action_erp_tally_export(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"erp_connect: unknown ERP {provider[:40]!r}"
    if provider != "tally":
        _emit_refused()
        return False, "erp_connect: erp_tally_export is the Tally mapping — " \
                      "use erp_odata_query for 1C"
    report = str(params.get("report") or "DayBook").strip()
    if not _TALLY_REPORT_RE.match(report):
        _emit_refused()
        return False, "erp_connect: report must be a plain Tally report name " \
                      f"(letters/digits/space, got {report[:40]!r})"
    from_date = str(params.get("from") or "").strip()
    to_date = str(params.get("to") or "").strip()
    if not _DATE_RE.match(from_date) or not _DATE_RE.match(to_date):
        _emit_refused()
        return False, "erp_connect: 'from'/'to' must be Tally dates in " \
                      "YYYYMMDD form (e.g. 20260401)"
    company = str(params.get("company") or "").strip()[:120]
    try:
        ok, status, text = _run(provider, "POST", "", data={"xml":
            _tally_export_envelope(report, from_date, to_date, company)})
    except _Refused as refused:
        _emit_refused()
        return False, f"erp_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"erp_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"export {report}")
    if ok_detail and (text or "").strip():
        return True, (f"erp_connect: tally export {report} — HTTP {status}, "
                      f"{len(text)} chars of XML -> {{erp.result}}")
    if ok_detail:
        return True, (f"erp_connect: tally export {report} — HTTP {status} "
                      f"(empty body — check the company name / dates)")
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "erp-connect ready — 1C OData + TallyPrime XML behind "
            "one bridge; set per-ERP secrets on the Plugins page "
            "(see erp_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "erp-connect unloaded")
