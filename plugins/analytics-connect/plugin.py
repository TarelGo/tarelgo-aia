# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — analytics-connect: analytics & reporting behind one bridge.

Providers (adapter rows, same shape as the other *-connect plugins):

    Google Analytics 4   Data API v1beta (analyticsdata.googleapis.com),
                         OAuth access token with analytics.readonly
    Microsoft Power BI   REST API v1.0 (api.powerbi.com), Bearer token with
                         Dataset.Read.All
    Tableau              REST API v3.x on YOUR server (PAT sign-in), the
                         server URL comes from an admin-set secret and is
                         https-validated like the CRM instance URLs

Actions (all return (ok, detail), never raise):
    an_providers    catalog + exact secret formats
    an_test         cheap authenticated ping (metadata endpoints only)
    an_report       one pre-mapped report call:
                      ga4      properties/{id}:runReport (date range,
                               dimensions, metrics, limit)
                      powerbi  datasets/{id}/executeQueries (a DAX query)
                      tableau  site workbooks inventory
    an_call         generic bridge to any documented endpoint

Security posture mirrors calendar-connect: https only, fixed vendor hosts
(Tableau server is admin-provisioned and validated), secrets only into
auth headers, answers capped at 20 KB, every refusal (unknown provider,
missing credentials, malformed date range, bad guid) audited as
custom.analytics.refused. The network door is ONE function
(_http_request) so tests run offline against canned answers.
"""
import json
import re
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-analytics-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_LIMIT = 100
MAX_RANGE_DAYS = 730
_MAX_DAX = 8000

_PROP_ID_RE = re.compile(r"^\d{4,12}$")
_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,63}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9/._:$-]{1,200}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")


PROVIDERS = {
    "ga4": {
        "label": "Google Analytics 4 (Data API)",
        "secret": "ga4_token",
        "format": "OAuth access token with the "
                  "https://www.googleapis.com/auth/analytics.readonly "
                  "scope (plain text)",
        "base": "https://analyticsdata.googleapis.com",
        "test": ("GET", "v1beta/properties/{property_id}/metadata", {}),
    },
    "powerbi": {
        "label": "Microsoft Power BI (REST v1.0)",
        "secret": "powerbi_token",
        "format": "Microsoft Entra access token with "
                  "Dataset.Read.All (plain text)",
        "base": "https://api.powerbi.com",
        "test": ("GET", "v1.0/myorg/datasets", {"$top": "1"}),
    },
    "tableau": {
        "label": "Tableau (REST API, PAT sign-in)",
        "secret": "tableau_server",
        "format": '{"server": "https://tableau.example.com", '
                  '"pat_name": "...", "pat_secret": "..."} (JSON in one '
                  'secret, server must be https)',
        "base": "",   # admin-provisioned, validated per call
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


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["analytics"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.analytics.refused",
                       {"plugin": "analytics-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _secret_text(name: str) -> str:
    try:
        raw = CTX.secret(name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    raw = raw.strip()
    if not raw:
        raise _Refused(f"secret '{name}' is empty — set it on the Plugins page")
    return raw


def _ga4_property(params: dict) -> str:
    pid = str(params.get("property_id") or "").strip() \
        or _cfg("default_ga4_property", "").strip()
    if not _PROP_ID_RE.match(pid):
        raise _Refused("ga4 property_id must be the numeric property id "
                       f"(got {pid[:40]!r})")
    return pid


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


def _tableau_creds() -> dict:
    raw = _secret_text("tableau_server")
    try:
        creds = json.loads(raw)
    except ValueError:
        raise _Refused("secret 'tableau_server' must be JSON: "
                       '{"server", "pat_name", "pat_secret"}')
    if not isinstance(creds, dict):
        raise _Refused("secret 'tableau_server' must be a JSON object")
    server = str(creds.get("server") or "").strip()
    if not server:
        raise _Refused("tableau_server.server is empty")
    creds["server"] = _valid_https_url(server, "tableau_server.server")
    for key in ("pat_name", "pat_secret"):
        value = str(creds.get(key) or "").strip()
        if not value:
            raise _Refused(f"tableau_server.{key} is empty")
        if len(value) > 200 or "\n" in value:
            raise _Refused(f"tableau_server.{key} is malformed")
        creds[key] = value
    return creds


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: "
                       f"{clean[:80]!r}")
    return clean


def _names_param(raw, what: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    if not isinstance(raw, list):
        raise _Refused(f"{what} must be a list or a comma-separated string")
    names = []
    for item in raw[:12]:
        name = str(item or "").strip()
        if name and not _NAME_RE.match(name):
            raise _Refused(f"{what} entry is not an API field name: "
                           f"{name[:60]!r}")
        if name:
            names.append(name)
    return names


def _iso_date(value: str, what: str, default: str) -> str:
    clean = str(value or "").strip() or default
    if not _DATE_RE.match(clean):
        raise _Refused(f"{what} must be YYYY-MM-DD — got {clean[:40]!r}")
    try:
        import datetime as _dt
        _dt.date.fromisoformat(clean)
    except ValueError:
        raise _Refused(f"{what} is not a real calendar date: {clean[:40]!r}")
    return clean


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


def _call_raw(method: str, url: str, headers: dict, params: dict | None,
              data=None) -> tuple[bool, int, str]:
    method = str(method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise _Refused(f"method {method!r} is not allowed")
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("body must be a JSON object (dict)")
        body = json.dumps(data).encode()
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers,
                                 params={str(k): str(v)
                                         for k, v in (params or {}).items()},
                                 body=body)
    return 200 <= status < 300, status, text


def _base_url(provider: str) -> str:
    parsed = urlparse(PROVIDERS[provider]["base"])
    if parsed.scheme.lower() != "https":
        raise _Refused("provider base must be https")   # defense in depth
    return PROVIDERS[provider]["base"]


def _call(provider: str, method: str, path: str, params: dict | None = None,
          data=None) -> tuple[bool, int, str]:
    clean_path = _validate_path(path)
    token = _secret_text(PROVIDERS[provider]["secret"])
    headers = {"Accept": "application/json",
               "Authorization": f"Bearer {token}"}
    url = f"{_base_url(provider)}/{clean_path}"
    return _call_raw(method, url, headers, params, data)


def _tableau_session(creds: dict) -> dict:
    """PAT sign-in -> {token, site_id, version, server}."""
    version = _cfg("tableau_api_version", "3.19").strip()
    if not re.match(r"^\d{1,2}\.\d{1,2}$", version):
        version = "3.19"
    site = _cfg("tableau_site", "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{0,80}$", site):
        raise _Refused("tableau_site (contentUrl) has forbidden characters")
    body = {"credentials": {
        "personalAccessTokenName": creds["pat_name"],
        "personalAccessTokenSecret": creds["pat_secret"],
        "site": {"contentUrl": site}}}
    ok, status, text = _call_raw(
        "POST", f"{creds['server']}/api/{version}/auth/signin",
        {"Accept": "application/json"}, None, body)
    if not ok:
        raise _Refused(f"tableau sign-in failed (HTTP {status}) — check the "
                       "PAT name/secret and the site contentUrl")
    parsed = _parse_json(text)
    credentials = (parsed or {}).get("credentials") or {}
    token = str(credentials.get("token") or "")
    site_id = str((credentials.get("site") or {}).get("id") or "")
    if not token or not site_id:
        raise _Refused("tableau sign-in answer lacks credentials.token / "
                       "site.id")
    return {"token": token, "site_id": site_id, "version": version,
            "server": creds["server"]}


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
    return ok, f"analytics_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_an_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"analytics_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{analytics.providers}}")


def action_an_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"analytics_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        if provider == "tableau":
            creds = _tableau_creds()
            session = _tableau_session(creds)
            _store(run_ctx, {"provider": provider, "what": "test", "ok": True,
                             "status": 200, "site_id": session["site_id"]})
            return True, (f"analytics_connect: tableau signed in — site "
                          f"{session['site_id'][:20]} "
                          f"(API {session['version']})")
        if provider == "ga4":
            _secret_text("ga4_token")   # secrets first, params second
            pid = _ga4_property(params)
            method, path, extra = PROVIDERS[provider]["test"]
            ok, status, text = _call(provider, method,
                                     path.replace("{property_id}", pid),
                                     params=extra)
        else:
            method, path, extra = PROVIDERS[provider]["test"]
            ok, status, text = _call(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"analytics_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"analytics_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def _ga4_report_body(params: dict) -> dict:
    import datetime as _dt
    today = _dt.date.today()
    start = _iso_date(params.get("start_date"), "start_date",
                      (today - _dt.timedelta(days=7)).isoformat())
    end = _iso_date(params.get("end_date"), "end_date", today.isoformat())
    if start > end:
        raise _Refused("start_date is after end_date")
    delta = (_dt.date.fromisoformat(end)
             - _dt.date.fromisoformat(start)).days
    if delta > MAX_RANGE_DAYS:
        raise _Refused(f"date range exceeds {MAX_RANGE_DAYS} days")
    dimensions = _names_param(params.get("dimensions"), "dimensions")
    metrics = _names_param(params.get("metrics"), "metrics") or ["activeUsers"]
    limit = max(1, min(_int_or(params.get("limit"), 10), MAX_LIMIT))
    body: dict = {
        "dateRanges": [{"startDate": start, "endDate": end}],
        "metrics": [{"name": m} for m in metrics],
        "limit": limit,
    }
    if dimensions:
        body["dimensions"] = [{"name": d} for d in dimensions]
    return body


def _first_row_line(parsed: dict) -> str:
    try:
        first = (parsed.get("rows") or [{}])[0]
        cells = [str(d.get("value") if isinstance(d, dict) else d)
                 for d in (first.get("dimensionValues") or [])]
        cells += [str(m.get("value") if isinstance(m, dict) else m)
                  for m in (first.get("metricValues") or [])]
        return ", ".join(cells)[:120]
    except Exception:  # noqa: BLE001 — shaping is best-effort
        return ""


def action_an_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"analytics_connect: unknown provider {provider[:40]!r}"
    try:
        if provider != "tableau":
            # credentials first — a missing secret beats a malformed param
            _secret_text(PROVIDERS[provider]["secret"])
        if provider == "ga4":
            pid = _ga4_property(params)
            body = _ga4_report_body(params)
            ok, status, text = _call(
                provider, "POST", f"v1beta/properties/{pid}:runReport",
                data=body)
            what = f"runReport {body['dateRanges'][0]['startDate']}.." \
                   f"{body['dateRanges'][0]['endDate']}"
        elif provider == "powerbi":
            dataset = str(params.get("dataset_id") or "").strip()
            if not _GUID_RE.match(dataset):
                raise _Refused("powerbi dataset_id must be a GUID")
            dax = str(params.get("dax") or "").strip()
            if not dax:
                raise _Refused("'dax' is required for powerbi an_report "
                               "(e.g. EVALUATE ROW(\"r\", 1))")
            body = {"queries": [{"query": dax[:_MAX_DAX]}],
                    "serializerSettings": {"includeNulls": True}}
            ok, status, text = _call(
                provider, "POST",
                f"v1.0/myorg/datasets/{dataset}/executeQueries", data=body)
            what = "executeQueries"
        else:   # tableau — workbooks inventory
            creds = _tableau_creds()
            session = _tableau_session(creds)
            ok, status, text = _call_raw(
                "GET",
                f"{session['server']}/api/{session['version']}/sites/"
                f"{session['site_id']}/workbooks",
                {"Accept": "application/json",
                 "X-Tableau-Auth": session["token"]}, {"pageSize": "20"})
            what = "workbooks"
    except _Refused as refused:
        _emit_refused()
        return False, f"analytics_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"analytics_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, what)
    parsed = _parse_json(text) if ok_detail else None
    if not isinstance(parsed, dict):
        return ok_detail, detail
    try:
        if provider == "ga4":
            rows = parsed.get("rows")
            rows = rows if isinstance(rows, list) else []
            if rows:
                line = _first_row_line(parsed)
                return True, (f"analytics_connect: ga4 — {len(rows)} row(s): "
                              f"{line} -> {{analytics.json}}")
            return ok_detail, detail
        if provider == "powerbi":
            results = parsed.get("results")
            rows = []
            if isinstance(results, list) and results:
                tables = (results[0] or {}).get("tables")
                if isinstance(tables, list) and tables:
                    rows = (tables[0] or {}).get("rows") or []
                    if not isinstance(rows, list):
                        rows = []
            if rows:
                return True, (f"analytics_connect: powerbi — "
                              f"{len(rows)} row(s) -> {{analytics.json}}")
            return ok_detail, detail
        if provider == "tableau":
            books = parsed.get("workbooks")
            if isinstance(books, dict):
                books = books.get("workbook") or books
            if isinstance(books, dict):
                books = [books]
            if not isinstance(books, list):
                books = []
            if books:
                names = [str((w or {}).get("name") or "(no name)")
                         for w in books[:5] if isinstance(w, dict)]
                return True, (f"analytics_connect: tableau — "
                              f"{len(books)} workbook(s): "
                              f"{', '.join(names)[:120]}"
                              f" -> {{analytics.json}}")
            return ok_detail, detail
    except Exception:  # noqa: BLE001 — shaping is best-effort
        return ok_detail, detail
    return ok_detail, detail


def action_an_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in ("ga4", "powerbi", "tableau"):
        _emit_refused()
        return False, f"analytics_connect: unknown provider {provider[:40]!r}"
    path = str(params.get("path") or "").strip()
    if not path:
        return False, "analytics_connect: 'path' is required for an_call"
    try:
        if provider == "tableau":
            creds = _tableau_creds()
            session = _tableau_session(creds)
            clean_path = _validate_path(path)
            ok, status, text = _call_raw(
                str(params.get("method") or "GET").upper(),
                f"{session['server']}/api/{session['version']}/sites/"
                f"{session['site_id']}/{clean_path}",
                {"Accept": "application/json",
                 "X-Tableau-Auth": session["token"]},
                params or {}, params.get("data"))
        else:
            ok, status, text = _call(provider,
                                     str(params.get("method") or "GET"),
                                     path, params=params.get("params"),
                                     data=params.get("data"))
    except _Refused as refused:
        _emit_refused()
        return False, f"analytics_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"analytics_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, f"call {path[:60]}")


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "analytics-connect ready — Google Analytics 4, "
            "Power BI, Tableau; set ga4_token / powerbi_token / "
            "tableau_server (JSON: server, pat_name, pat_secret)")


def on_unload(ctx) -> None:
    ctx.log("info", "analytics-connect unloaded")
