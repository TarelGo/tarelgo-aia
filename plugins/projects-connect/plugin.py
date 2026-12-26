# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — projects-connect: three work trackers behind one bridge.

The integrations wave, projects edition. ONE plugin owns the category:

    Jira Cloud    HTTP basic <email>:<api_token> on your Atlassian site
    Asana         Bearer personal access token on app.asana.com
    Monday.com    Bearer API token on api.monday.com (GraphQL)

Actions (all return (ok, detail), never raise):
    pr_providers   the catalog + the exact secret format per tracker
    pr_test        cheap authenticated ping (auth check only)
    pr_call        generic bridge to any documented endpoint
    pr_create_item pre-mapped create (Jira issue, Asana task, Monday item)
    pr_search      pre-mapped search (Jira JQL, Asana tasks search,
                   Monday boards/items_page)

Security posture:
  - https ONLY, including the admin-provisioned Atlassian site host
    (validated with urlparse, no userinfo, hostname regex);
  - secrets never leave the Fernet store except into the auth header and
    never appear in details, logs or events;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    GraphQL queries are built with json.dumps (no string interpolation of
    user input), outbound bodies and inbound answers are capped;
  - every refusal (unknown tracker, missing or malformed credentials,
    non-https target, bad path) is audited as custom.projects.refused.
"""
import base64
import json
import re
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-projects-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
MAX_BODY_BYTES = 64 * 1024
DETAIL_TEXT_CAP = 160

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:$-]{0,300}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_GID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_JIRA_SITE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,200}[a-z0-9]$")

PROVIDERS = {
    "jira": {
        "label": "Jira Cloud", "cred": "json", "secret": "jira_creds",
        "cred_keys": ("site", "email", "api_token"),
        "format": '{"site": "yourco.atlassian.net", "email": "you@yourco.com", '
                  '"api_token": "..."}  (HTTP basic)',
        "test": ("GET", "myself", {}),
    },
    "asana": {
        "label": "Asana", "cred": "plain", "secret": "asana_token",
        "format": "personal access token as plain text (Authorization: Bearer)",
        "base": "https://app.asana.com/api/1.1",
        "test": ("GET", "users/me", {}),
    },
    "monday": {
        "label": "Monday.com", "cred": "plain", "secret": "monday_token",
        "format": "API token v2 as plain text (Authorization: Bearer, GraphQL)",
        "base": "https://api.monday.com/v2",
        "test": ("POST", "", {}),
    },
}

JSON_SECRET_PROVIDERS = ("jira",)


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
        run_ctx.setdefault("vars", {})["projects"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.projects.refused", {"plugin": "projects-connect"})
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


def _validate_gid(value: str, what: str = "id") -> str:
    clean = str(value or "").strip()
    if not _GID_RE.match(clean):
        raise _Refused(f"{what} has characters outside the allowlist: "
                       f"{clean[:60]!r}")
    return clean


def _validate_jira_site(site: str) -> str:
    clean = str(site or "").strip().lower().rstrip("/")
    if "/" in clean or not _JIRA_SITE_RE.match(clean) or "." not in clean:
        raise _Refused("jira site must be a bare host like "
                       f"yourco.atlassian.net (got {clean[:60]!r})")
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
    if provider == "asana":
        return str(PROVIDERS["asana"]["base"])
    if provider == "monday":
        return str(PROVIDERS["monday"]["base"])
    site = _validate_jira_site(creds["site"])
    return f"https://{site}/rest/api/3"


# ------------------------------------------------------------------- auth
def _auth_headers(provider: str, creds, params: dict) -> tuple[dict, dict]:
    headers = {"Accept": "application/json"}
    if provider == "asana" or provider == "monday":
        return {**headers, "Authorization": f"Bearer {creds}"}, params
    basic = base64.b64encode(
        f"{creds['email']}:{creds['api_token']}".encode()).decode()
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
    """One HTTP exchange against the tracker. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    base = _base_url(provider, creds)
    if provider == "monday" and clean_path:
        raise _Refused("monday is GraphQL — the single /v2 endpoint only "
                       "(pass the query inside params.data)")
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


# ------------------------------------------------------------- monday glue
def _gql(query: str, variables: dict | None = None) -> dict:
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    return payload


# ----------------------------------------------------------------- output
def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _extract_item_id(parsed, _depth: int = 0) -> str:
    if _depth > 4 or not isinstance(parsed, dict):
        return ""
    for key in ("id", "key", "gid", "item_id", "issueId"):
        if parsed.get(key) is not None:
            return str(parsed[key])[:64]
    for value in parsed.values():
        found = _extract_item_id(value, _depth + 1)
        if found:
            return found
        if isinstance(value, list) and value:
            found = _extract_item_id(value[0], _depth + 1)
            if found:
                return found
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"projects_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_pr_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"projects_connect: {len(catalog)} trackers available "
                  f"({', '.join(sorted(catalog))}) -> {{projects.providers}}")


def action_pr_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"projects_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        if provider == "monday":
            ok, status, text = _run(provider, "POST", "", data=_gql(
                "query { me { name } }"))
        else:
            method, path, extra = PROVIDERS[provider]["test"]
            ok, status, text = _run(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"projects_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"projects_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_pr_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"projects_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"projects_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"projects_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}" if path else "call")
    return ok_detail, detail


def action_pr_create_item(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"projects_connect: unknown provider {provider[:40]!r}"
    title = str(params.get("title") or "").strip()
    data = params.get("data") if isinstance(params.get("data"), dict) else {}
    if not title and not data:
        return False, "projects_connect: 'title' or 'data' is required"
    try:
        if provider == "jira":
            payload = data or {
                "fields": {
                    "project": {"key": _validate_gid(
                        params.get("project"), "project key")},
                    "summary": title[:300],
                    "issuetype": {"name": str(params.get("issue_type")
                                              or "Task")[:60]},
                },
            }
            ok, status, text = _run(provider, "POST", "issue", data=payload)
        elif provider == "asana":
            if data:
                payload = {"data": dict(data)}
            else:
                projects = params.get("projects")
                if isinstance(projects, str):
                    projects = [projects]
                if not isinstance(projects, list) or not projects:
                    raise _Refused("asana create needs params.projects "
                                   "(the project gid the task lands in)")
                payload = {"data": {"name": title[:300],
                                    "projects": [_validate_gid(p, "project gid")
                                                 for p in projects[:5]]}}
            ok, status, text = _run(provider, "POST", "tasks", data=payload)
        else:   # monday
            board_id = _validate_gid(params.get("board_id"), "board id")
            if not board_id:
                raise _Refused("monday create needs params.board_id")
            group = str(params.get("group_id") or "").strip()
            column_values = data.get("column_values") if isinstance(data, dict) \
                else None
            args = json.dumps({
                "board_id": board_id,
                "item_name": (title or "Untitled")[:300],
                **({"group_id": group} if group else {}),
                **({"column_values": json.dumps(column_values)}
                   if isinstance(column_values, dict) else {}),
            })
            ok, status, text = _run(provider, "POST", "", data=_gql(
                "mutation ($board_id: ID!, $item_name: String!, "
                "$group_id: String, $column_values: String) "
                "{ create_item(board_id: $board_id, item_name: $item_name, "
                "group_id: $group_id, column_values: $column_values) { id } }",
                {"board_id": board_id, "item_name": title or "Untitled",
                 **({"group_id": group} if group else {}),
                 **({"column_values": json.dumps(column_values)}
                    if isinstance(column_values, dict) else {})}))
            # args payload kept in data.variables via _gql variables above
    except _Refused as refused:
        _emit_refused()
        return False, f"projects_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"projects_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                "create item")
    parsed = _parse_json(text)
    new_id = _extract_item_id(parsed) if ok_detail else ""
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("projects", {})["item_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — new item id {new_id}"
    return ok_detail, detail


def action_pr_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"projects_connect: unknown provider {provider[:40]!r}"
    query = str(params.get("query") or "").strip()
    limit = max(1, min(_int_or(params.get("limit"), 10), 50))
    try:
        if provider == "jira":
            if not query:
                return False, "projects_connect: 'query' (JQL) is required"
            ok, status, text = _run(provider, "POST", "search/jql", data={
                "jql": query[:400], "maxResults": limit,
                "fields": ["key", "summary", "status"]})
        elif provider == "asana":
            workspace = _validate_gid(params.get("workspace"), "workspace gid")
            if not workspace:
                return False, "projects_connect: asana search needs params.workspace"
            call_params = {"text": query[:200], "opt_fields": "name,permalink_url"}
            ok, status, text = _run(
                provider, "GET", f"workspaces/{workspace}/tasks/search",
                params=call_params)
        else:   # monday
            board_id = _validate_gid(params.get("board_id"), "board id")
            if not board_id:
                return False, "projects_connect: monday search needs params.board_id"
            ok, status, text = _run(provider, "POST", "", data=_gql(
                "query ($board_id: ID!, $limit: Int!) "
                "{ boards(ids: [$board_id]) { items_page(limit: $limit) "
                "{ items { id name } } } }",
                {"board_id": board_id, "limit": limit}))
    except _Refused as refused:
        _emit_refused()
        return False, f"projects_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"projects_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"search '{query[:60]}'")
    if ok_detail:
        parsed = _parse_json(text)
        count = 0
        if isinstance(parsed, dict):
            for key in ("issues", "data", "results", "tasks"):
                value = parsed.get(key)
                if isinstance(value, list):
                    count = len(value)
                    break
                if isinstance(value, dict):
                    for inner in value.values():
                        if isinstance(inner, list):
                            count = len(inner)
                            break
                    if count:
                        break
        return True, f"projects_connect: {provider} search — HTTP {status}, " \
                      f"~{count} hit(s) -> {{projects.result}}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "projects-connect ready — Jira / Asana / Monday behind "
            "one bridge; set per-tracker secrets on the Plugins page "
            "(see pr_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "projects-connect unloaded")
