# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — dolphin-connector: Dolphin Anty browser profiles
(Plugin API 1.2, v1.1.0).

Manages Dolphin{anty} browser profiles through the LOCAL API of the Anty
desktop app (default http://127.0.0.1:3001) and hands running profiles to
CDP consumers. What this plugin is, per the TarelGo spec:

  - profile lifecycle: create (fingerprint platform, proxy, timezone,
    locale), list, start WITH AUTOMATION (automation=1 -> DevTools port +
    ws endpoint), stop, delete;
  - attach_browser(profile_id) -> {port, ws_endpoint, cdp_http, cdp_ws}:
    the hand-off point for Playwright / Patchright / Selenium / Puppeteer
    — the plugin never drives pages itself, it opens the door. The port
    and the ws path ALWAYS come from the start-API response: every
    automation start mints a NEW RANDOM port, hardcoding one is a bug
    this plugin refuses to make;
  - ensure_profile_for_account(account_id, namespace): the strict 1:1
    "account -> Dolphin profile" binding, persisted in the fs jail.
    v1.1.0 adds NAMESPACES — facebook / instagram / tiktok / reels pools
    bind independently, so an Instagram account and a TikTok account
    with the same id never share a profile by accident;
  - (v1.1.0) dolphin_bindings / dolphin_unbind: read and release
    bindings without touching the profiles themselves.

Structured error codes (the whole point — callers branch on them, they
never guess from prose):

    BAD_CONFIG            missing token, malformed api base
    DOLPHIN_UNAVAILABLE   the Anty app is not reachable (with a hint)
    AUTH_FAILED           both auth styles rejected (401 after re-login)
    PROFILE_NOT_FOUND     404 from the API
    PROFILE_ALREADY_RUNNING  409 - stop first, then start with automation
    AUTOMATION_NOT_ALLOWED   403 / plan refusal - the Anty plan forbids
                             automation starts (Starter or higher needed)
    CREATE_FAILED / DELETE_FAILED / ATTACH_FAILED / API_ERROR

Security posture:

  - loopback only: the network allowlist is [127.0.0.1, localhost]; a
    config base pointing anywhere else is refused by ctx.http and turned
    into BAD_CONFIG here;
  - the Dolphin API token lives in the Fernet-encrypted secret store;
  - proxy credentials and tokens are SCRUBBED from every list, journal
    line and error message (whitelisted fields only);
  - the JWT issued by login-with-token is cached in memory and in the fs
    jail so a restart does not re-login unnecessarily;
  - every mutation lands in a rotated-ish JSONL journal and on the event
    bus (custom.dolphin.*, declared in the manifest).

Plugin-to-plugin rule of the pack: no plugin imports another plugin.
Composition happens in trees — the connectors (facebook / instagram /
tiktok / reels) in dolphin mode talk to the same Anty API (or to their
bridge sidecars), not to this module.
"""
import json
import threading
import time
import urllib.parse

CTX = None

DEFAULT_API_BASE = "http://127.0.0.1:3001"
JOURNAL = "journal.jsonl"
AUTH_CACHE = "auth.json"
JOURNAL_LINE_CAP = 2000
MAX_PAGE = 100                      # Anty page size cap used everywhere
LIST_PAGES_MAX = 5                  # up to 500 profiles per dolphin_profiles call
CALL_LOCK = threading.Lock()

# statuses of a profile Anty reports; kept as-is, only surfaced
SAFE_PROFILE_FIELDS = ("id", "name", "status", "platform", "notes", "created_at",
                       "last_start", "browser_version")


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str, default: str = "") -> str:
    try:
        val = CTX.config(key) if CTX else ""
    except Exception:  # noqa: BLE001 — undeclared key on an old kernel
        return default
    return str(val).strip() or default


def _secret() -> str:
    try:
        return (CTX.secret("dolphin_api_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _api_base() -> str:
    base = _cfg("dolphin_api_base", DEFAULT_API_BASE).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _timeout() -> float:
    try:
        return max(1.0, min(20.0, float(_cfg("request_timeout", "20"))))
    except ValueError:
        return 20.0


def _headless_default() -> bool:
    return _cfg("start_headless", "0") in ("1", "true", "yes")


def _scrub(text: str) -> str:
    """Remove the API token and any bearer-ish secret from error text."""
    out = str(text)
    tok = _secret()
    if tok:
        out = out.replace(tok, "***")
    jwt = _cached_jwt()
    if jwt:
        out = out.replace(jwt, "***")
    return out[:400]


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body,
                    timeout=_timeout())


def _parse(resp: dict) -> dict:
    """ctx.http answer -> {ok, status, data, error} with JSON decoding."""
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "error": ""}
    if resp.get("error"):
        # connection-level failure: the Anty app is not up
        out["error"] = f"DOLPHIN_UNAVAILABLE: {_scrub(resp['error'])}"
        return out
    text = resp.get("text") or ""
    if text:
        try:
            out["data"] = json.loads(text)
        except ValueError:
            out["data"] = None
    if not out["ok"]:
        out["error"] = f"API_ERROR (HTTP {out['status']}): {_scrub(text[:200])}"
    return out


def _clean_profile(raw: dict) -> dict:
    """Whitelisted fields only — proxy credentials and fingerprint blobs
    never leave the plugin."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in SAFE_PROFILE_FIELDS:
        val = raw.get(key)
        if val is not None:
            out[key] = val
    # some Anty builds nest the identity under fingerprint.* — surface the
    # platform hint only, never the raw fingerprint payload
    fp = raw.get("fingerprint")
    if isinstance(fp, dict) and fp.get("platform") and "platform" not in out:
        out["platform"] = fp.get("platform")
    return out


# ---------------------------------------------------------------- journal
def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    try:
        path = CTX.data_path(JOURNAL)
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
        line.update(fields)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")
    except Exception:  # noqa: BLE001 — the journal is best-effort
        pass


def _emit(event: str, data: dict) -> None:
    """Declared custom.dolphin.* events; silently skipped on pre-2.0
    kernels (the journal line remains)."""
    if CTX is None:
        return
    try:
        CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001 — event bus is API 2.0+
        pass
    CTX.log("info", f"{event}: {json.dumps(data, ensure_ascii=False)[:160]}")


# --------------------------------------------------------------------- auth
_jwt_lock = threading.Lock()
_jwt = {"token": "", "ts": 0.0}


def _cached_jwt() -> str:
    """The JWT from login-with-token cached in the fs jail (survives
    restarts so the plugin does not re-login every AIA boot)."""
    with _jwt_lock:
        if _jwt["token"]:
            return _jwt["token"]
    try:
        path = CTX.data_path(AUTH_CACHE)
        with open(path, "r", encoding="utf-8") as fh:
            return str(json.loads(fh.read() or "{}").get("jwt") or "")
    except Exception:  # noqa: BLE001 — no cache yet
        return ""


def _store_jwt(token: str) -> None:
    with _jwt_lock:
        _jwt.update(token=token, ts=time.time())
    try:
        path = CTX.data_path(AUTH_CACHE)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"jwt": token,
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}))
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _login_with_token() -> str:
    """Exchange the Dolphin API token for a JWT (documented endpoint
    POST /v1.0/auth/login-with-token). Returns '' on failure."""
    tok = _secret()
    if not tok:
        return ""
    url = f"{_api_base()}/v1.0/auth/login-with-token"
    resp = _http("POST", url, headers={"Content-Type": "application/json"},
                 body=json.dumps({"token": tok}))
    parsed = _parse(resp)
    data = parsed.get("data") or {}
    # every shape seen in the wild: token / jwt / data.token / data.jwt
    for key_path in (("token",), ("jwt",), ("data", "token"), ("data", "jwt")):
        node = data
        for key in key_path:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key)
        if isinstance(node, str) and node.strip():
            return node.strip()
    return ""


def _auth_header() -> tuple[dict, str]:
    """Authorization header for an Anty call: the raw API token as Bearer
    first (documented), the cached JWT as fallback; '' error when no
    token is configured."""
    tok = _secret()
    if not tok:
        return {}, "BAD_CONFIG: no dolphin_api_token secret — paste the " \
                   "Dolphin Anty API token on the Plugins page"
    jwt = _cached_jwt()
    if jwt:
        return {"Authorization": f"Bearer {jwt}"}, ""
    return {"Authorization": f"Bearer {tok}"}, ""


def _api(method: str, path: str, *, query: dict | None = None,
         body=None, retry_auth: bool = True) -> dict:
    """One authenticated Anty API call with the 401 -> re-login -> retry
    ladder. Never raises; returns {ok, status, data, error}."""
    if CTX is None:
        return {"ok": False, "status": 0, "data": None,
                "error": "plugin context is not initialized"}
    headers, err = _auth_header()
    if err:
        return {"ok": False, "status": 0, "data": None, "error": err}
    url = f"{_api_base()}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body)
    resp = _http(method, url, headers=headers, body=payload)
    parsed = _parse(resp)
    # 401: the raw token may need the JWT exchange (or the JWT expired)
    if parsed["status"] == 401 and retry_auth:
        jwt = _login_with_token()
        if jwt:
            _store_jwt(jwt)
            return _api(method, path, query=query, body=body,
                        retry_auth=False)
        parsed["error"] = ("AUTH_FAILED: Dolphin Anty rejected the token "
                           "(401) and the login-with-token exchange did not "
                           "yield a JWT — re-issue the API token in Anty "
                           "settings")
        _journal("auth_failed", path=path[:120])
        _emit("custom.dolphin.refused", {"code": "AUTH_FAILED",
                                         "path": path[:80]})
        return parsed
    if parsed["status"] == 0 and parsed.get("error", "").startswith("DOLPHIN_UNAVAILABLE"):
        _emit("custom.dolphin.refused", {"code": "DOLPHIN_UNAVAILABLE",
                                         "path": path[:80]})
    return parsed


# ------------------------------------------------------------ api operations
def _op_status() -> dict:
    """Cheap liveness probe: one 1-row list call tells reachability AND
    authorization apart."""
    parsed = _api("GET", "/browser_profiles",
                  query={"page": 1, "limit": 1})
    if parsed["ok"]:
        return {"ok": True, "error": "", "base": _api_base()}
    # enrich only genuine network/auth failures; BAD_CONFIG stays as-is
    if parsed["status"] == 0 and \
            parsed["error"].startswith("DOLPHIN_UNAVAILABLE"):
        parsed["error"] = (
            "DOLPHIN_UNAVAILABLE: no answer from "
            f"{_api_base()} — start and authorize the Dolphin Anty desktop "
            "app on this machine (automation also needs the Starter plan "
            "or higher)")
    elif parsed["status"] == 401:
        parsed["error"] = ("AUTH_FAILED: the Anty app answered 401 — "
                           "check the dolphin_api_token secret")
    return parsed


def _op_list_profiles(search: str = "", limit: int = 50) -> dict:
    """Paginated profile list; response shape varies between Anty builds
    ({data: [...]} vs a bare list) — both are handled."""
    limit = max(1, min(MAX_PAGE, int(limit or 50)))
    out, page = [], 1
    while len(out) < limit and page <= LIST_PAGES_MAX:
        parsed = _api("GET", "/browser_profiles",
                      query={"page": page, "limit": MAX_PAGE,
                             **({"search": search} if search else {})})
        if not parsed["ok"]:
            return parsed
        data = parsed.get("data")
        rows = data.get("data") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = []
        for row in rows[:limit - len(out)]:
            cleaned = _clean_profile(row)
            if cleaned:
                out.append(cleaned)
        if len(rows) < MAX_PAGE:
            break
        page += 1
    return {"ok": True, "status": 200, "data": out, "error": ""}


def _op_create_profile(params: dict) -> dict:
    """Create a profile. The payload follows the official Anty API:
    platform, proxy {type, host, port, user, pass}, timezone, locale,
    useragent — unknown extra keys pass through via extra_json so any
    documented field stays reachable without a plugin release."""
    name = str(params.get("name") or "").strip()
    if not name:
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: 'name' is required to create a profile"}
    body: dict = {"name": name}
    platform = str(params.get("platform") or "").strip()
    if platform:
        body["platform"] = platform
    tz = str(params.get("timezone") or _cfg("default_timezone")).strip()
    if tz:
        body["timezone"] = {"enabled": True, "value": tz, "fill_on_start": False}
    locale = str(params.get("locale") or _cfg("default_locale")).strip()
    if locale:
        body["locale"] = {"enabled": True, "value": locale, "fill_on_start": False}
    ua = str(params.get("useragent") or "").strip()
    if ua:
        body["useragent"] = ua
    proxy = params.get("proxy")
    if isinstance(proxy, dict) and proxy:
        body["proxy"] = {k: v for k, v in proxy.items()
                         if k in ("type", "host", "port", "user", "pass",
                                  "name", "ip_change")}
    extra = params.get("extra_json")
    if isinstance(extra, str) and extra.strip():
        try:
            extra_data = json.loads(extra)
        except ValueError:
            return {"ok": False, "status": 0, "data": None,
                    "error": "BAD_CONFIG: extra_json is not valid JSON"}
        if isinstance(extra_data, dict):
            body.update(extra_data)
    parsed = _api("POST", "/browser_profiles", body=body)
    if not parsed["ok"]:
        if parsed["status"] == 0:
            parsed["error"] = parsed["error"]  # DOLPHIN_UNAVAILABLE as-is
        else:
            parsed["error"] = f"CREATE_FAILED: {_scrub(parsed['error'])}"
        return parsed
    data = parsed.get("data") or {}
    node = data.get("data") if isinstance(data, dict) else data
    if isinstance(node, dict):
        profile_id = node.get("id")
    else:
        profile_id = None
    if profile_id is None and isinstance(data, dict):
        profile_id = data.get("id")
    if profile_id is None:
        return {"ok": False, "status": parsed["status"], "data": None,
                "error": "CREATE_FAILED: Anty answered "
                         f"{parsed['status']} without a profile id"}
    _journal("profile_created", profile_id=str(profile_id), name=name[:80])
    _emit("custom.dolphin.profile_created",
          {"profile_id": str(profile_id), "name": name[:80]})
    return {"ok": True, "status": parsed["status"],
            "data": {"id": str(profile_id), "name": name}, "error": ""}


def _op_start(profile_id: str, automation: bool = True,
              headless: bool | None = None) -> dict:
    """Start a profile. With automation=1 Anty answers with
    {"automation": {"port": ..., "wsEndpoint": "/devtools/browser/..."}}.
    The wsEndpoint is a PATH — the full URL is ws://127.0.0.1:{port}{path}."""
    if not str(profile_id).strip():
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: profile_id is required"}
    headless_on = (_headless_default() if headless is None else headless)
    query = {"automation": 1 if automation else 0}
    if headless_on:
        query["headless"] = 1
    parsed = _api("POST", f"/v1.0/browser_profiles/{str(profile_id).strip()}/start",
                  query=query)
    if not parsed["ok"]:
        if parsed["status"] == 404:
            parsed["error"] = (f"PROFILE_NOT_FOUND: no Anty profile "
                               f"'{str(profile_id).strip()}' — check "
                               "dolphin_profiles for the real id")
        elif parsed["status"] == 403:
            parsed["error"] = ("AUTOMATION_NOT_ALLOWED (403): the Anty app "
                               "refused an automation start — automation "
                               "needs a paid Anty plan (Starter or higher), "
                               "check the plan and the 'allow automation' "
                               "setting in Anty")
            _journal("automation_not_allowed", profile_id=str(profile_id))
            _emit("custom.dolphin.refused",
                  {"code": "AUTOMATION_NOT_ALLOWED",
                   "profile_id": str(profile_id)})
        elif parsed["status"] == 409:
            parsed["error"] = ("PROFILE_ALREADY_RUNNING (409): the profile "
                               "is already open — stop it first "
                               "(dolphin_stop); Anty reports an automation "
                               "port only on an automation start")
        elif parsed["status"] == 0:
            pass  # DOLPHIN_UNAVAILABLE stays as-is
        else:
            parsed["error"] = f"ATTACH_FAILED: {_scrub(parsed['error'])}"
        return parsed
    data = parsed.get("data") or {}
    auto = data.get("automation") if isinstance(data, dict) else None
    if automation:
        if not isinstance(auto, dict) or not auto.get("port"):
            return {"ok": False, "status": parsed["status"], "data": None,
                    "error": "ATTACH_FAILED: Anty accepted the start but "
                             "returned no automation port (is automation "
                             "enabled for your Anty plan?)"}
        port = int(auto["port"])
        ws_path = str(auto.get("wsEndpoint") or "")
        result = {"port": port,
                  "ws_endpoint": f"ws://127.0.0.1:{port}{ws_path}",
                  "cdp_http": f"http://127.0.0.1:{port}",
                  "headless": headless_on}
        _journal("profile_started", profile_id=str(profile_id), port=port,
                 headless=headless_on)
        _emit("custom.dolphin.profile_started",
              {"profile_id": str(profile_id), "port": port,
               "headless": headless_on})
        return {"ok": True, "status": parsed["status"], "data": result,
                "error": ""}
    _journal("profile_started", profile_id=str(profile_id), headless=headless_on)
    return {"ok": True, "status": parsed["status"], "data": {"headless": headless_on},
            "error": ""}


def _op_stop(profile_id: str) -> dict:
    """Stop a profile. Documented as GET /v1.0/browser_profiles/{id}/stop;
    a defensive POST retry covers Anty builds that moved it to POST."""
    pid = str(profile_id).strip()
    if not pid:
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: profile_id is required"}
    parsed = _api("GET", f"/v1.0/browser_profiles/{pid}/stop")
    if parsed["status"] == 405:
        parsed = _api("POST", f"/v1.0/browser_profiles/{pid}/stop")
    if not parsed["ok"]:
        if parsed["status"] == 404:
            parsed["error"] = f"PROFILE_NOT_FOUND: no Anty profile '{pid}'"
        elif parsed["status"] != 0:
            parsed["error"] = f"API_ERROR: {_scrub(parsed['error'])}"
        return parsed
    _journal("profile_stopped", profile_id=pid)
    _emit("custom.dolphin.profile_stopped", {"profile_id": pid})
    return parsed


def _op_delete(profile_id: str) -> dict:
    """Irreversible delete of one profile (archive lives in the Anty UI —
    the local API exposes no archive route, and none is invented here)."""
    pid = str(profile_id).strip()
    if not pid:
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: profile_id is required"}
    parsed = _api("DELETE", f"/browser_profiles/{pid}")
    if not parsed["ok"]:
        if parsed["status"] == 404:
            parsed["error"] = f"PROFILE_NOT_FOUND: no Anty profile '{pid}'"
        elif parsed["status"] != 0:
            parsed["error"] = f"DELETE_FAILED: {_scrub(parsed['error'])}"
        return parsed
    _unbind_profile(pid)
    _journal("profile_deleted", profile_id=pid)
    return parsed


# ---------------------------------------------------------------- bindings
BINDINGS = "bindings.json"


def _bindings() -> dict:
    """{account_id: {profile_id, profile_name, ts}} — the 1:1 map."""
    try:
        path = CTX.data_path(BINDINGS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — no bindings yet
        return {}


def _write_bindings(data: dict) -> None:
    path = CTX.data_path(BINDINGS)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=1))


def _unbind_profile(profile_id: str) -> None:
    data = _bindings()
    hit = next((acc for acc, b in data.items()
                if str((b or {}).get("profile_id")) == profile_id), None)
    if hit:
        data.pop(hit, None)
        _write_bindings(data)


def _binding_key(account_id: str, namespace: str) -> str:
    """v1.1.0: bindings live in NAMESPACES (facebook / instagram / tiktok /
    reels / ...). Empty namespace keeps the pre-1.1 flat keys, so existing
    facebook bindings survive the upgrade untouched."""
    ns = str(namespace or "").strip().lower()[:24]
    acc = str(account_id or "").strip()[:80]
    return f"{ns}:{acc}" if ns else acc


def _op_ensure_account_profile(account_id: str, name: str = "",
                               create_missing: bool = True,
                               create_params: dict | None = None,
                               namespace: str = "") -> dict:
    """ensure_profile_for_account(account_id, namespace): idempotent 1:1
    binding. Existing binding wins; a missing binding creates a dedicated
    profile named <namespace->aia-><account_id> so two accounts NEVER
    share a browser context."""
    acc = str(account_id or "").strip()[:80]
    if not acc:
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: account_id is required"}
    ns = str(namespace or "").strip().lower()[:24]
    key = _binding_key(acc, ns)
    data = _bindings()
    bound = data.get(key)
    if isinstance(bound, dict) and bound.get("profile_id"):
        return {"ok": True, "status": 200,
                "data": dict(bound, account_id=acc, namespace=ns),
                "error": ""}
    if not create_missing:
        return {"ok": False, "status": 404, "data": None,
                "error": (f"PROFILE_NOT_FOUND: account '{acc}' has no "
                          "Dolphin profile binding yet — call with "
                          "create_missing=true or bind one manually")}
    params = dict(create_params or {})
    params.setdefault("name", name or (f"aia-{ns}-{acc}" if ns
                                       else f"aia-{acc}"))
    created = _op_create_profile(params)
    if not created["ok"]:
        return created
    binding = {"profile_id": str(created["data"]["id"]),
               "profile_name": str(created["data"]["name"]),
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    data[key] = binding
    _write_bindings(data)
    _journal("binding_created", account_id=acc, namespace=ns,
             profile_id=binding["profile_id"])
    return {"ok": True, "status": 200,
            "data": dict(binding, account_id=acc, namespace=ns),
            "error": ""}


def _op_list_bindings(namespace: str = "") -> list[dict]:
    """All bindings (optionally one namespace) — profile fields only,
    never proxy data."""
    ns = str(namespace or "").strip().lower()[:24]
    out = []
    for key, val in (_bindings() or {}).items():
        if not isinstance(val, dict) or not val.get("profile_id"):
            continue
        if ns and not key.startswith(f"{ns}:"):
            continue
        account_id = key.split(":", 1)[1] if ":" in key else key
        out.append(dict(val, account_id=account_id,
                        namespace=key.split(":", 1)[0] if ":" in key else ""))
    out.sort(key=lambda r: str(r.get("account_id") or ""))
    return out


def _op_unbind(account_id: str, namespace: str = "") -> dict:
    """Release one 1:1 binding — the profile itself stays untouched."""
    acc = str(account_id or "").strip()[:80]
    if not acc:
        return {"ok": False, "status": 0, "data": None,
                "error": "BAD_CONFIG: account_id is required"}
    ns = str(namespace or "").strip().lower()[:24]
    key = _binding_key(acc, ns)
    data = _bindings()
    bound = data.pop(key, None)
    if not isinstance(bound, dict):
        return {"ok": False, "status": 404, "data": None,
                "error": (f"PROFILE_NOT_FOUND: no binding for account "
                          f"'{acc}'"
                          + (f" in namespace '{ns}'" if ns else "")
                          + " — dolphin_bindings lists what exists")}
    _write_bindings(data)
    _journal("binding_removed", account_id=acc, namespace=ns,
             profile_id=str(bound.get("profile_id")))
    _emit("custom.dolphin.binding_removed",
          {"account_id": acc, "namespace": ns,
           "profile_id": str(bound.get("profile_id"))})
    return {"ok": True, "status": 200,
            "data": dict(bound, account_id=acc, namespace=ns), "error": ""}


# --------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ready = bool(_secret())
    note = "token set" if ready else \
        "NOT configured: paste the dolphin_api_token secret"
    ctx.log("info", "dolphin-connector loaded — Dolphin Anty local API at "
                    f"{_api_base()} ({note})")


def on_unload(ctx) -> None:
    ctx.log("info", "dolphin-connector unloaded — Anty sessions left as they are")


# ------------------------------------------------------------------- actions
def action_dolphin_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_status`: reachability + auth probe."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_status()
    if parsed["ok"]:
        return True, f"dolphin anty API is up at {_api_base()}"
    return False, _scrub(parsed["error"] or "unknown error")


def action_dolphin_profiles(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_profiles`: {search?, limit?} -> {dolphin.profiles}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    limit = max(1, min(MAX_PAGE, int(params.get("limit") or 50)))
    parsed = _op_list_profiles(search=str(params.get("search") or "").strip(),
                               limit=limit)
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    rows = parsed["data"] or []
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"profiles": rows}
    except Exception:  # noqa: BLE001 — vars are a convenience
        pass
    names = ", ".join(f"#{r.get('id')} {r.get('name', '')[:24]}"
                      for r in rows[:8])
    more = " …" if len(rows) > 8 else ""
    return True, f"{len(rows)} profile(s): {names}{more}"


def action_dolphin_profile_create(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_profile_create`: {name, platform?, proxy?,
    timezone?, locale?, useragent?, extra_json?} -> profile id."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_create_profile(params)
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    pid = parsed["data"]["id"]
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"profile_id": pid,
                                                     "profile_name":
                                                         parsed["data"]["name"]}
    except Exception:  # noqa: BLE001
        pass
    return True, f"profile created: #{pid} '{parsed['data']['name']}'"


def action_dolphin_start(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_start`: {profile_id, headless?} -> automation
    port + ws endpoint into {dolphin.start}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    headless = params.get("headless")
    headless_on = None if headless in (None, "") else \
        str(headless) in ("1", "true", "yes")
    parsed = _op_start(str(params.get("profile_id") or ""), automation=True,
                       headless=headless_on)
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    d = parsed["data"]
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"start": d}
    except Exception:  # noqa: BLE001
        pass
    mode = "headless" if d.get("headless") else "windowed"
    return True, (f"profile #{params.get('profile_id')} started "
                  f"({mode}) on CDP port {d['port']} — {d['cdp_http']}")


def action_dolphin_stop(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_stop`: {profile_id}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_stop(str(params.get("profile_id") or ""))
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    return True, f"profile #{params.get('profile_id')} stopped"


def action_dolphin_attach(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_attach` (attach_browser): {profile_id} ->
    {dolphin.attach}: port, cdp_http, cdp_ws — the hand-off for
    Playwright/Patchright (cdp_http) and Selenium/Puppeteer (cdp_ws)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_start(str(params.get("profile_id") or ""), automation=True)
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    d = parsed["data"]
    attach = {"profile_id": str(params.get("profile_id")),
              "port": d["port"], "ws_endpoint": d["ws_endpoint"],
              "cdp_http": d["cdp_http"], "cdp_ws": d["ws_endpoint"]}
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"attach": attach}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"attached to profile #{attach['profile_id']}: "
                  f"{attach['cdp_http']} (ws {attach['cdp_ws'][:40]}...)")


def action_dolphin_ensure_account_profile(params: dict,
                                          run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_ensure_account_profile`
    (ensure_profile_for_account): {account_id, namespace?, name?,
    create_missing?, create_params?} -> {dolphin.binding}. v1.1.0: the
    namespace keeps facebook/instagram/tiktok/reels pools separate."""
    if CTX is None:
        return False, "plugin context is not initialized"
    create = params.get("create_missing")
    create_missing = True if create in (None, "") else \
        str(create) in ("1", "true", "yes")
    parsed = _op_ensure_account_profile(
        str(params.get("account_id") or ""),
        name=str(params.get("name") or ""),
        create_missing=create_missing,
        create_params=params.get("create_params")
        if isinstance(params.get("create_params"), dict) else None,
        namespace=str(params.get("namespace") or ""))
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    b = parsed["data"]
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"binding": b}
    except Exception:  # noqa: BLE001
        pass
    ns = f" [{b['namespace']}]" if b.get("namespace") else ""
    return True, (f"account '{b['account_id']}'{ns} is bound 1:1 to profile "
                  f"#{b['profile_id']}")


def action_dolphin_bindings(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_bindings`: {namespace?} -> {dolphin.bindings}
    — every 1:1 account-to-profile map, optionally one namespace."""
    if CTX is None:
        return False, "plugin context is not initialized"
    rows = _op_list_bindings(str(params.get("namespace") or ""))
    try:
        run_ctx.setdefault("vars", {})["dolphin"] = {"bindings": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"- {r.get('account_id')} [{r.get('namespace') or '-'}] -> "
             f"#{r.get('profile_id')} {r.get('profile_name', '')[:24]}"
             for r in rows[:20]]
    more = " …" if len(rows) > 20 else ""
    return True, (f"{len(rows)} binding(s)"
                  + (":\n" + "\n".join(lines) + more if lines else ""))


def action_dolphin_unbind(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_unbind`: {account_id, namespace?} — release
    the 1:1 binding, the profile stays untouched."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_unbind(str(params.get("account_id") or ""),
                        namespace=str(params.get("namespace") or ""))
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    b = parsed["data"]
    ns = f" [{b['namespace']}]" if b.get("namespace") else ""
    return True, (f"binding released: account '{b['account_id']}'{ns} no "
                  f"longer bound to profile #{b['profile_id']} "
                  "(profile untouched)")


def action_dolphin_delete(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `dolphin_delete`: {profile_id} — irreversible."""
    if CTX is None:
        return False, "plugin context is not initialized"
    parsed = _op_delete(str(params.get("profile_id") or ""))
    if not parsed["ok"]:
        return False, _scrub(parsed["error"])
    return True, f"profile #{params.get('profile_id')} deleted"


CTX = None
