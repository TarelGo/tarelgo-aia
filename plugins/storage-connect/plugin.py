# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — storage-connect: Google Drive, Dropbox, OneDrive behind
one bridge for text/JSON file operations.

Providers (adapter rows):

    Google Drive   Drive API v3 — list /drive/v3/files, media upload at
                   /upload/drive/v3/files?uploadType=media, download via
                   ?alt=media (OAuth token with the drive.file scope)
    Dropbox        API v2 across two hosts — RPC calls (list_folder,
                   get_current_account) on api.dropboxapi.com, upload /
                   download on content.dropboxapi.com with the
                   Dropbox-API-Arg JSON header
    OneDrive       Microsoft Graph — /v1.0/me/drive (children list, PUT
                   content by :/{path}:/, GET content) with an access
                   token carrying Files.ReadWrite

Scope: text and JSON only (reports, snapshots, hand-off notes). The
outbound payload is capped by max_put_bytes (default 100 KB), answers by
the kernel's 20 KB contract — this is a bridge for Action-Tree-sized
data, not a sync client.

Actions (all return (ok, detail), never raise):
    store_providers    catalog + exact secret formats
    store_test         cheap authenticated ping (account/about endpoint)
    store_list         folder listing (Drive q= parent, Dropbox
                       list_folder, Graph /children)
    store_put_text     create/overwrite a text file
    store_get_text     read a text file (capped)

Security posture mirrors the other *-connect plugins: https only, fixed
vendor hosts, secrets only into the Authorization / Dropbox-API-Arg
headers, path shapes allowlist-validated per provider (no traversal, no
percent-escapes, no CR/LF), every refusal audited as
custom.storage.refused. The network door is ONE function (_http_request)
so tests run offline against canned answers.
"""
import json
import re
from urllib.parse import quote, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-storage-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 30.0
RESPONSE_TEXT_CAP = 20480          # same cap the kernel uses for ctx.http()
DETAIL_TEXT_CAP = 160
DEFAULT_PUT_CAP = 100_000
DEFAULT_LIST_LIMIT = 25
DROPBOX_API_ARG_CAP = 4_000        # the arg header stays far below 8 KB

_GDRIVE_NAME_RE = re.compile(r"^[^/\r\n\\%]{1,200}$")      # leaf name only
_GDRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
_DROPBOX_PATH_RE = re.compile(r"^[A-Za-z0-9 ._~:/\-]{1,300}$")  # no % or CR/LF
_GRAPH_PATH_RE = re.compile(r"^[A-Za-z0-9 ._()'!&:=,/\\-]{1,300}$")
_GRAPH_ID_RE = re.compile(r"^[A-Za-z0-9!._-]{10,80}$")

PROVIDERS = {
    "gdrive": {
        "label": "Google Drive", "secret": "google_token_drive",
        "format": "OAuth access token with the drive.file scope (plain text)",
        "base": "https://www.googleapis.com",
        "test": ("GET", "drive/v3/about", {"fields": "user"}),
    },
    "dropbox": {
        "label": "Dropbox", "secret": "dropbox_token",
        "format": "OAuth access token with files.content.read/write (plain text)",
        "base": "https://api.dropboxapi.com",
        "test": ("POST", "2/users/get_current_account", None),
    },
    "onedrive": {
        "label": "OneDrive (Graph)", "secret": "microsoft_token_drive",
        "format": "Graph access token with Files.ReadWrite (plain text)",
        "base": "https://graph.microsoft.com",
        "test": ("GET", "v1.0/me/drive", None),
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
        run_ctx.setdefault("vars", {})["storage"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.storage.refused", {"plugin": "storage-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _token(provider: str) -> str:
    spec = PROVIDERS[provider]
    try:
        raw = CTX.secret(spec["secret"]) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    raw = raw.strip()
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the "
                       "Plugins page")
    return raw


def _put_cap() -> int:
    cap = max(10_000, min(_int_or(_cfg("max_put_bytes", str(DEFAULT_PUT_CAP)),
                                  DEFAULT_PUT_CAP), 1_000_000))
    return cap


def _list_limit(params: dict) -> int:
    return max(1, min(_int_or(params.get("limit"),
                              _int_or(_cfg("default_list_limit",
                                          str(DEFAULT_LIST_LIMIT)),
                                      DEFAULT_LIST_LIMIT)), 200))


def _gdrive_leaf(path: str) -> str:
    """Drive upload is name-only for the media form: take the leaf name."""
    name = str(path or "").strip().rsplit("/", 1)[-1].strip()
    if not name or not _GDRIVE_NAME_RE.match(name):
        raise _Refused(f"gdrive file name is malformed: {name[:60]!r}")
    return name


def _gdrive_id(value: str, what: str) -> str:
    ident = str(value or "").strip()
    if not _GDRIVE_ID_RE.match(ident):
        raise _Refused(f"gdrive {what} is malformed: {ident[:60]!r}")
    return ident


def _dropbox_path(params: dict, what: str) -> str:
    path = str(params.get("path") or "").strip()
    if path == "/":
        if what == "upload":
            raise _Refused("dropbox upload needs a file path, not '/'")
        return ""
    if path.startswith("/") and ".." not in path \
            and _DROPBOX_PATH_RE.match(path):
        return path
    raise _Refused(f"dropbox {what} path must look like /folder/file.name "
                   f"(got {path[:60]!r})")


def _graph_path(params: dict, what: str) -> str:
    path = str(params.get("path") or "").strip().lstrip("/")
    if not path or ".." in path or "%" in path \
            or not _GRAPH_PATH_RE.match(path):
        raise _Refused(f"onedrive {what} path is malformed: {path[:60]!r}")
    return path


def _graph_id(value: str, what: str) -> str:
    ident = str(value or "").strip()
    if not _GRAPH_ID_RE.match(ident):
        raise _Refused(f"onedrive {what} is malformed: {ident[:60]!r}")
    return ident


def _dropbox_arg(payload: dict) -> str:
    arg = json.dumps(payload, separators=(",", ":"))
    if len(arg) > DROPBOX_API_ARG_CAP:
        raise _Refused("dropbox arg header exceeds the safety cap")
    return arg


def _is_https(host_url: str) -> bool:
    parsed = urlparse(host_url)
    return parsed.scheme.lower() == "https" and bool(parsed.hostname)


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


def _call(provider: str, method: str, url: str, headers: dict,
          params: dict | None = None, body: bytes | None = None
          ) -> tuple[bool, int, str]:
    if not _is_https(url):
        raise _Refused("every storage call must be https")
    status, text = _http_request(method, url, headers=headers,
                                 params={str(k): str(v)
                                         for k, v in (params or {}).items()},
                                 body=body)
    return 200 <= status < 300, status, text


def _auth(provider: str) -> dict:
    return {"Authorization": f"Bearer {_token(provider)}",
            "Accept": "application/json"}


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
    return ok, f"storage_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_store_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"storage_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{storage.providers}}")


def action_store_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"storage_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        spec = PROVIDERS[provider]
        method, path, extra = spec["test"]
        url = f"{spec['base']}/{path}"
        if provider == "dropbox":
            body = b"null"
            headers = {**_auth(provider), "Content-Type": "application/json"}
        else:
            body = None
            headers = _auth(provider)
        ok, status, text = _call(provider, method, url, headers,
                                 params=extra, body=body)
    except _Refused as refused:
        _emit_refused()
        return False, f"storage_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"storage_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def action_store_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"storage_connect: unknown provider {provider[:40]!r}"
    limit = _list_limit(params)
    try:
        if provider == "gdrive":
            folder = params.get("folder_id")
            query = ""
            if folder:
                query = f"'{_gdrive_id(str(folder), 'folder_id')}' in parents"
            call_params = {"pageSize": str(limit), "fields": "files(id,name,mimeType,size)"}
            if query:
                call_params["q"] = query
            ok, status, text = _call(
                provider, "GET", "https://www.googleapis.com/drive/v3/files",
                _auth(provider), params=call_params)
        elif provider == "dropbox":
            path = _dropbox_path(params, "list")
            ok, status, text = _call(
                provider, "POST",
                "https://api.dropboxapi.com/2/files/list_folder",
                {**_auth(provider), "Content-Type": "application/json"},
                body=json.dumps({"path": path or "", "limit": limit}).encode())
        else:   # onedrive
            item = params.get("item_id")
            if item:
                ident = _graph_id(str(item), "item_id")
                url = f"https://graph.microsoft.com/v1.0/me/drive/items/{ident}/children"
            else:
                url = "https://graph.microsoft.com/v1.0/me/drive/root/children"
            ok, status, text = _call(
                provider, "GET", url, _auth(provider),
                params={"$top": str(limit)})
    except _Refused as refused:
        _emit_refused()
        return False, f"storage_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"storage_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "list")
    parsed = _parse_json(text) if ok_detail else None
    count = 0
    if isinstance(parsed, dict):
        for key in ("files", "entries", "value"):
            if isinstance(parsed.get(key), list):
                count = len(parsed[key])
                break
    if ok_detail:
        return True, f"storage_connect: {provider} list — {count} entry(ies) " \
                      f"-> {{storage.json}}"
    return ok_detail, detail


def _payload(params: dict) -> bytes:
    text = params.get("text")
    if text is None or not isinstance(text, str) or not text:
        raise _Refused("'text' (non-empty string) is required")
    data = text.encode("utf-8")
    cap = _put_cap()
    if len(data) > cap:
        raise _Refused(f"payload is {len(data)} bytes — cap is {cap} "
                       "(max_put_bytes)")
    return data


def action_store_put_text(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"storage_connect: unknown provider {provider[:40]!r}"
    try:
        data = _payload(params)
        if provider == "gdrive":
            name = _gdrive_leaf(params.get("path") or params.get("name"))
            call_params = {"uploadType": "media", "name": name}
            if params.get("folder_id"):
                call_params["parents"] = _gdrive_id(
                    str(params["folder_id"]), "folder_id")
            ok, status, text = _call(
                provider, "POST",
                "https://www.googleapis.com/upload/drive/v3/files",
                {**_auth(provider),
                 "Content-Type": str(params.get("content_type")
                                     or "text/plain; charset=utf-8")},
                params=call_params, body=data)
        elif provider == "dropbox":
            path = _dropbox_path(params, "upload")
            arg = _dropbox_arg({"path": path, "mode": "overwrite"})
            ok, status, text = _call(
                provider, "POST",
                "https://content.dropboxapi.com/2/files/upload",
                {**_auth(provider), "Content-Type": "application/octet-stream",
                 "Dropbox-API-Arg": arg}, body=data)
        else:   # onedrive
            item = params.get("item_id")
            if item:
                ident = _graph_id(str(item), "item_id")
                url = f"https://graph.microsoft.com/v1.0/me/drive/items/{ident}/content"
            else:
                path = _graph_path(params, "upload")
                url = ("https://graph.microsoft.com/v1.0/me/drive/root:/"
                       + quote(path) + ":/content")
            ok, status, text = _call(
                provider, "PUT", url,
                {**_auth(provider), "Content-Type": str(
                    params.get("content_type") or "text/plain")},
                body=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"storage_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"storage_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"put {len(data)} bytes")
    parsed = _parse_json(text) if ok_detail else None
    ref = ""
    if isinstance(parsed, dict):
        ref = str(parsed.get("id") or parsed.get("file_id") or "")[:80]
    if ref:
        try:
            run_ctx.setdefault("vars", {}).setdefault("storage", {})["file_id"] = ref
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — file id {ref}"
    return ok_detail, detail


def action_store_get_text(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"storage_connect: unknown provider {provider[:40]!r}"
    try:
        if provider == "gdrive":
            ident = params.get("file_id")
            if not ident:
                raise _Refused("gdrive store_get_text needs params.file_id")
            url = ("https://www.googleapis.com/drive/v3/files/"
                   + _gdrive_id(str(ident), "file_id"))
            ok, status, text = _call(provider, "GET", url, _auth(provider),
                                     params={"alt": "media"})
        elif provider == "dropbox":
            path = _dropbox_path(params, "download")
            arg = _dropbox_arg({"path": path or "/"})
            ok, status, text = _call(
                provider, "POST",
                "https://content.dropboxapi.com/2/files/download",
                {**_auth(provider), "Dropbox-API-Arg": arg})
        else:   # onedrive
            item = params.get("item_id")
            if item:
                ident = _graph_id(str(item), "item_id")
                url = f"https://graph.microsoft.com/v1.0/me/drive/items/{ident}/content"
            else:
                path = _graph_path(params, "download")
                url = ("https://graph.microsoft.com/v1.0/me/drive/root:/"
                       + quote(path) + ":/content")
            ok, status, text = _call(provider, "GET", url, _auth(provider))
    except _Refused as refused:
        _emit_refused()
        return False, f"storage_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"storage_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"get {len(text)} bytes (capped)")
    if ok_detail:
        return True, f"storage_connect: {provider} content ready -> " \
                      f"{{storage.text}} ({len(text)} bytes capped)"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "storage-connect ready — Google Drive, Dropbox, "
            "OneDrive; text/JSON bridge with a "
            f"{_put_cap()}-byte outbound cap")


def on_unload(ctx) -> None:
    ctx.log("info", "storage-connect unloaded")
