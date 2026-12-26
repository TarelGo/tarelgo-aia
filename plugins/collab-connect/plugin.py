# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — collab-connect: Trello, Notion, Miro behind one bridge.

Providers (adapter rows):

    Trello   REST v1 — the DOCUMENTED auth is the key+token pair in the
             query string (OAuth1 exists but the token pair is what Trello
             itself recommends for server scripts); JSON secret
             {"key", "token"}
    Notion   API v1 — Bearer token + the Notion-Version header
             (2022-06-11 default, config overridable)
    Miro     REST v1 — Bearer token

Actions (all return (ok, detail), never raise):
    collab_providers    catalog + exact secret formats
    collab_test         cheap authenticated ping
    collab_call         generic bridge to any documented endpoint
    collab_create_item  a Trello card / a Notion page / a Miro sticky
    collab_search       Trello global search / Notion workspace search /
                        Miro board items

Security posture mirrors the other *-connect plugins: https only, fixed
vendor hosts, ids allowlist-validated (no traversal, no percent-escapes,
no CR/LF — the Trello token pair travels in the query string by the
vendor's own design, so the request URL is NEVER echoed into details,
logs or events), refusals audited as custom.collab.refused. The network
door is ONE function (_http_request) so tests run offline against
canned answers.
"""
import json
import re
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-collab-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480          # same cap the kernel uses for ctx.http()
DETAIL_TEXT_CAP = 160
MAX_TEXT = 20000

_ID_RE = re.compile(r"^[A-Za-z0-9]{8,64}$")            # trello lists/cards
_NOTION_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")    # notion uuids
_MIRO_BOARD_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_NOTION_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{0,300}$")

PROVIDERS = {
    "trello": {
        "label": "Trello", "cred": "json",
        "cred_keys": ("key", "token"),
        "format": '{"key": "...", "token": "..."}  (the REST v1 server-script auth)',
        "secret": "trello_creds",
        "base": "https://api.trello.com",
        "test": ("GET", "1/members/me", None),
    },
    "notion": {
        "label": "Notion", "cred": "plain", "secret": "notion_token",
        "format": "integration token (ntn_... / secret_...) as plain text",
        "base": "https://api.notion.com",
        "test": ("POST", "v1/search", {"page_size": 1}),
    },
    "miro": {
        "label": "Miro", "cred": "plain", "secret": "miro_token",
        "format": "OAuth access token (plain text)",
        "base": "https://api.miro.com",
        "test": ("GET", "v1/boards", None),
    },
}


class _Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------ helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 — unset config falls back
        return default


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["collab"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.collab.refused", {"plugin": "collab-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _creds(provider: str):
    spec = PROVIDERS[provider]
    try:
        raw = CTX.secret(spec["secret"]) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    raw = raw.strip()
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the "
                       "Plugins page")
    if spec["cred"] == "plain":
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Refused(f"secret '{spec['secret']}' must be JSON: "
                       f"{spec['format']}") from None
    if not isinstance(data, dict):
        raise _Refused(f"secret '{spec['secret']}' must be a JSON object: "
                       f"{spec['format']}")
    missing = [k for k in spec["cred_keys"] if not str(data.get(k) or "").strip()]
    if missing:
        raise _Refused(f"secret '{spec['secret']}' misses {missing} — format: "
                       f"{spec['format']}")
    return {k: str(data[k]).strip() for k in spec["cred_keys"]}


def _trello_id(value: str, what: str) -> str:
    ident = str(value or "").strip()
    if not _ID_RE.match(ident):
        raise _Refused(f"trello {what} is malformed: {ident[:60]!r}")
    return ident


def _notion_id(value: str, what: str) -> str:
    ident = str(value or "").strip()
    if not _NOTION_ID_RE.match(ident):
        raise _Refused(f"notion {what} is malformed: {ident[:60]!r}")
    return ident


def _miro_board(value: str) -> str:
    ident = str(value or "").strip()
    if not _MIRO_BOARD_RE.match(ident):
        raise _Refused(f"miro board_id is malformed: {ident[:60]!r}")
    return ident


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: "
                       f"{clean[:80]!r}")
    return clean


def _text(params: dict) -> str:
    text = str(params.get("text") or "").strip()
    if not text:
        raise _Refused("'text' is required")
    if len(text) > MAX_TEXT:
        raise _Refused(f"text is {len(text)} chars — cap is {MAX_TEXT}")
    return text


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


def _call(provider: str, method: str, path: str, params: dict | None = None,
          data=None) -> tuple[bool, int, str]:
    """One exchange. -> (ok, status, text). The Trello query string (key
    + token) is never echoed: callers only pass status/text around."""
    method = str(method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    parsed = urlparse(PROVIDERS[provider]["base"])
    if parsed.scheme.lower() != "https":
        raise _Refused("provider base must be https")   # defense in depth
    creds = _creds(provider)
    headers = {"Accept": "application/json"}
    call_params = {str(k): str(v) for k, v in (params or {}).items()}
    if provider == "trello":
        call_params["key"] = creds["key"]
        call_params["token"] = creds["token"]
    elif provider == "notion":
        headers["Authorization"] = f"Bearer {creds}"
        headers["Notion-Version"] = _notion_version()
    else:   # miro
        headers["Authorization"] = f"Bearer {creds}"
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("body must be a JSON object (dict)")
        body = json.dumps(data).encode()
        headers = {**headers, "Content-Type": "application/json"}
    url = f"{PROVIDERS[provider]['base']}/{clean_path}"
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body)
    return 200 <= status < 300, status, text


def _notion_version() -> str:
    version = _cfg("notion_version", "2022-06-11").strip()
    if not _NOTION_VERSION_RE.match(version):
        raise _Refused(f"notion_version must be YYYY-MM-DD (got "
                       f"{version[:20]!r})")
    return version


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
    return ok, f"collab_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_collab_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"collab_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{collab.providers}}")


def action_collab_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"collab_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _call(provider, method, path,
                                 params={"limit": "1"} if provider == "miro"
                                 else None,
                                 data=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"collab_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"collab_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def action_collab_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"collab_connect: unknown provider {provider[:40]!r}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"),
                                                     dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _call(provider, method, path, params=call_params,
                                 data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"collab_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"collab_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text,
                   f"{method} {path[:60]}")


def action_collab_create_item(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"collab_connect: unknown provider {provider[:40]!r}"
    try:
        text = _text(params)
        if provider == "trello":
            id_list = _trello_id(params.get("id_list"), "id_list")
            ok, status, resp = _call(
                provider, "POST", "1/cards",
                params={"idList": id_list, "name": text[:200]},
                data=None if "desc" not in params
                else {"desc": str(params["desc"])[:2000]})
        elif provider == "notion":
            parent_id = _notion_id(params.get("parent_id"), "parent_id")
            properties = params.get("properties") \
                if isinstance(params.get("properties"), dict) else {}
            ok, status, resp = _call(
                provider, "POST", "v1/pages",
                data={"parent": {"page_id": parent_id},
                      "properties": properties,
                      **({"children": [{"object": "block", "type":
                                        "paragraph", "paragraph": {
                                            "rich_text": [{"type": "text",
                                                           "text": {"content":
                                                                    text[:2000]}}]}}]}
                         if params.get("as_page_content") else {})})
        else:   # miro
            board_id = _miro_board(params.get("board_id"))
            position = params.get("position") \
                if isinstance(params.get("position"), dict) else {"x": 0, "y": 0}
            ok, status, resp = _call(
                provider, "POST", f"v1/boards/{board_id}/sticky_notes",
                data={"data": {"content": text[:600]},
                      "position": {"x": _safe_coord(position.get("x")),
                                   "y": _safe_coord(position.get("y"))}})
    except _Refused as refused:
        _emit_refused()
        return False, f"collab_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"collab_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, resp,
                                f"create item")
    parsed = _parse_json(resp)
    new_id = ""
    if isinstance(parsed, dict):
        new_id = str(parsed.get("id") or "")[:64]
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("collab", {})["item_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — item id {new_id}"
    return ok_detail, detail


def _safe_coord(value) -> int:
    coord = int(value) if isinstance(value, (int, float)) and \
        abs(value) <= 100_000 else 0
    return int(coord)


def action_collab_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"collab_connect: unknown provider {provider[:40]!r}"
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "collab_connect: 'query' is required"
    try:
        if provider == "trello":
            ok, status, resp = _call(
                provider, "GET", "1/search",
                params={"query": query[:200], "modelTypes": "cards",
                        "card_limit": "10"})
        elif provider == "notion":
            ok, status, resp = _call(
                provider, "POST", "v1/search",
                data={"query": query[:200], "page_size": 10})
        else:   # miro
            board_id = _miro_board(params.get("board_id"))
            ok, status, resp = _call(
                provider, "GET", f"v1/boards/{board_id}/items",
                params={"query": query[:200], "limit": "10"})
    except _Refused as refused:
        _emit_refused()
        return False, f"collab_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"collab_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, resp,
                                f"search {query[:60]}")
    if ok_detail:
        parsed = _parse_json(resp)
        count = 0
        if isinstance(parsed, dict):
            for key in ("cards", "results", "data", "items"):
                if isinstance(parsed.get(key), list):
                    count = len(parsed[key])
                    break
        elif isinstance(parsed, list):
            count = len(parsed)
        return True, f"collab_connect: {provider} search '{query[:60]}' — " \
                      f"~{count} hit(s) -> {{collab.result}}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "collab-connect ready — Trello, Notion, Miro; set "
            "trello_creds / notion_token / miro_token")


def on_unload(ctx) -> None:
    ctx.log("info", "collab-connect unloaded")
