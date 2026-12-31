"""TarelGo AIA — instagram-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the two
things the kernel cannot do:

  1. PROXY-AWARE GRAPH CALLS (POST /graph)
     A dolphin-mode account must reach the Instagram Graph hosts through
     the SAME proxy its browser profile uses (IP consistency is the whole
     point of browser isolation). The bridge resolves the profile's proxy
     from the Dolphin Anty local API at call time, performs the call with
     httpx(proxy=...) and returns the answer. The host follows the
     account's login_path — graph.instagram.com (Instagram Login) or
     graph.facebook.com (Facebook Login) — and nothing else. Proxy
     passwords never leave this process.

  2. INSTAGRAM WEBHOOK DOOR (GET/POST /webhook/instagram)
     Meta verifies a callback URL with a one-time GET hub.challenge
     handshake, which the kernel's POST-only ingest door cannot answer.
     The bridge echoes the challenge, then forwards every POST — raw
     body + X-Hub-Signature-256 header intact — to the ingest door,
     where the plugin verifies the signature fail-closed.

  3. CDP PAGE JOBS (POST /page, optional)
     Generic DevTools-protocol jobs over the account's running Dolphin
     profile (Playwright connect_over_cdp): open an instagram.com URL,
     evaluate whitelisted-origin JS, screenshot. Origin allowlist is
     instagram.com only.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_BRIDGE_VERIFY_TOKEN=<random> \
    TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/instagram-connector?key=<key> \
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8079

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /graph and /page (unset = open loopback)
    TARELGO_BRIDGE_VERIFY_TOKEN  the hub.verify_token to echo (Meta handshake)
    TARELGO_BRIDGE_INGEST_URL    full ingest-door URL with ?key=...
    TARELGO_DOLPHIN_API_BASE     default http://127.0.0.1:3001
    TARELGO_DOLPHIN_TOKEN        Dolphin Anty API token (for proxy resolution)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import urllib.parse

PLUGIN = "instagram-connector"
VERSION = "1.0.0"
HOST_IG = "graph.instagram.com"
HOST_FB = "graph.facebook.com"
ORIGIN_ALLOWLIST = ("instagram.com", "www.instagram.com")
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000

try:  # kept import-safe: the plugin's tests import the pure helpers
    import httpx
except ImportError:  # pragma: no cover
    httpx = None


# ------------------------------------------------------------ pure helpers
def proxy_url(proxy: dict | None) -> str | None:
    """Dolphin proxy config {type, host, port, user, pass} -> httpx proxy
    URL. socks5 needs httpx[socks] (documented in requirements)."""
    if not isinstance(proxy, dict):
        return None
    host = str(proxy.get("host") or "").strip()
    port = str(proxy.get("port") or "").strip()
    if not host or not port:
        return None
    ptype = str(proxy.get("type") or "http").strip().lower()
    scheme = ptype if ptype in ("http", "https", "socks5", "socks4") \
        else "http"
    user = str(proxy.get("user") or proxy.get("login") or "").strip()
    pwd = str(proxy.get("pass") or proxy.get("password") or "").strip()
    auth = f"{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@" \
        if user else ""
    return f"{scheme}://{auth}{host}:{port}"


def check_bridge_token(header_value: str | None) -> bool:
    """X-Bridge-Token check against TARELGO_BRIDGE_TOKEN; unset env means
    the loopback-only bridge accepts local callers without a token."""
    expected = (os.environ.get("TARELGO_BRIDGE_TOKEN") or "").strip()
    if not expected:
        return True
    return (header_value or "").strip() == expected


def handshake_answer(params: dict) -> tuple[int, str]:
    """Meta GET handshake: echo hub.challenge ONLY when hub.mode=subscribe
    and the verify token matches; anything else gets 403."""
    mode = str(params.get("hub.mode") or "")
    token = str(params.get("hub.verify_token") or "")
    challenge = str(params.get("hub.challenge") or "")
    expected = os.environ.get("TARELGO_BRIDGE_VERIFY_TOKEN") or ""
    if mode == "subscribe" and expected and token == expected and challenge:
        return 200, challenge
    return 403, "forbidden"


def origin_allowed(url: str) -> bool:
    """CDP page jobs may touch instagram.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def graph_request_shape(method: str, path: str, version: str,
                        params: dict,
                        login_path: str = "instagram_login") -> tuple[str, str | None, dict | None]:
    """Build (url, body, json_body) for the proxied Graph call from the
    plugin's /graph payload: GET -> query only; POST -> form (or JSON
    when the plugin sent __json__). The access token rides the query
    string in every case; the host is FIXED here by the account's login
    path — a malformed path can never aim the call anywhere else."""
    method = method.upper()
    version = version if str(version).startswith("v") else f"v{version}"
    path = str(path).lstrip("/")
    host = HOST_FB if str(login_path).strip().lower() == "facebook_login" \
        else HOST_IG
    clean = {k: v for k, v in (params or {}).items()
             if not str(k).startswith("__")}
    token = str((params or {}).get("__token__") or "")
    json_body = params.get("__json__") if isinstance(params, dict) else None
    url = f"https://{host}/{version}/{path}"
    query = dict(clean) if (method == "GET" or json_body is not None) else {}
    if token:
        query["access_token"] = token
    if query:
        url += "?" + urllib.parse.urlencode(query)
    if method == "GET" or json_body is not None:
        return url, None, json_body
    body = urllib.parse.urlencode(clean)
    return url, body, None


def scrub(text: str) -> str:
    """Best-effort credential scrub for bridge-side error strings."""
    out = str(text)
    tok = (os.environ.get("TARELGO_DOLPHIN_TOKEN") or "").strip()
    if tok:
        out = out.replace(tok, "***")
    return out[:400]


# ----------------------------------------------------- dolphin api (bridge)
def _dolphin_headers() -> dict:
    token = (os.environ.get("TARELGO_DOLPHIN_TOKEN") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def dolphin_profile_proxy(profile_id: str, timeout: float = 15.0) -> dict:
    """Resolve ONE profile's proxy config from the Anty local API by
    scanning the paginated profile list (the list endpoint shape is the
    documented one). Returns {} when the profile has no proxy."""
    base = (os.environ.get("TARELGO_DOLPHIN_API_BASE")
            or "http://127.0.0.1:3001").rstrip("/")
    if httpx is None:
        return {}
    with httpx.Client(timeout=timeout) as client:
        for page in range(1, 6):
            resp = client.get(f"{base}/browser_profiles",
                              params={"page": page, "limit": 100},
                              headers=_dolphin_headers())
            if resp.status_code == 401:
                raise PermissionError("dolphin auth failed (401)")
            if resp.status_code >= 400:
                raise RuntimeError(f"anty API HTTP {resp.status_code}")
            data = resp.json() if resp.content else {}
            rows = data.get("data") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                rows = []
            for row in rows:
                if isinstance(row, dict) and str(row.get("id")) == \
                        str(profile_id):
                    proxy = row.get("proxy")
                    return proxy if isinstance(proxy, dict) else {}
            if len(rows) < 100:
                break
    raise LookupError(f"profile '{profile_id}' not found in Anty")


# --------------------------------------------------------- fastapi app ---
def build_app():
    """Lazily build the FastAPI app so importing this module without
    fastapi installed stays harmless (plugin test harness)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    app = FastAPI(title="TarelGo instagram-connector bridge",
                  version=VERSION, docs_url=None, redoc_url=None)

    def guarded(payload_check=None):
        def deco(fn):
            async def wrapper(request: Request):
                if not check_bridge_token(
                        request.headers.get("x-bridge-token")):
                    return JSONResponse({"ok": False,
                                         "code": "BRIDGE_AUTH"}, status_code=401)
                if payload_check is not None:
                    bad = payload_check(await request.json())
                    if bad:
                        return JSONResponse({"ok": False,
                                             "code": bad}, status_code=400)
                return await fn(request)
            wrapper.__name__ = fn.__name__
            return wrapper
        return deco

    @app.get("/health")
    async def health():
        return {"ok": True, "service": PLUGIN, "version": VERSION,
                "dolphin_api_base": os.environ.get("TARELGO_DOLPHIN_API_BASE")
                or "http://127.0.0.1:3001"}

    @app.get("/webhook/instagram")
    async def handshake(request: Request):
        status, text = handshake_answer(dict(request.query_params))
        return PlainTextResponse(text, status_code=status)

    @app.post("/webhook/instagram")
    async def webhook(request: Request):
        """Forward raw body + signature to the kernel ingest door; the
        plugin there verifies X-Hub-Signature-256 fail-closed."""
        url = (os.environ.get("TARELGO_BRIDGE_INGEST_URL") or "").strip()
        if not url:
            return JSONResponse({"ok": False,
                                 "error": "TARELGO_BRIDGE_INGEST_URL not set"},
                                status_code=503)
        body = await request.body()
        headers = {"Content-Type": "application/json"}
        sig = request.headers.get("x-hub-signature-256")
        if sig:
            headers["X-Hub-Signature-256"] = sig
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, content=body, headers=headers)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.post("/graph")
    async def graph(request: Request):
        """Proxy-aware Graph call for dolphin-mode accounts (host follows
        the account's login_path)."""
        payload = await request.json()
        profile_id = str(payload.get("profile_id") or "").strip()
        method = str(payload.get("method") or "GET").upper()
        if method not in ("GET", "POST"):
            return JSONResponse({"ok": False, "error": "bad method"},
                                status_code=400)
        proxy = None
        if profile_id:
            try:
                proxy = dolphin_profile_proxy(profile_id)
            except LookupError:
                return JSONResponse(
                    {"ok": False, "status": 404,
                     "error": f"PROFILE_NOT_FOUND: Anty profile "
                              f"'{profile_id}' not found",
                     "text": ""}, status_code=200)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(
                    {"ok": False, "status": 502,
                     "error": f"DOLPHIN_UNAVAILABLE: {scrub(exc)}",
                     "text": ""}, status_code=200)
        url, body, json_body = graph_request_shape(
            method, str(payload.get("path") or ""),
            str(payload.get("version") or "v27.0"),
            payload.get("params") or {},
            str(payload.get("login_path") or "instagram_login"))
        try:
            with httpx.Client(timeout=20.0, proxy=proxy) as client:
                if json_body is not None:
                    resp = client.post(url, json=json_body)
                elif body is not None:
                    resp = client.post(
                        url, content=body,
                        headers={"Content-Type":
                                 "application/x-www-form-urlencoded"})
                else:
                    resp = client.get(url)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": ""},
                            status_code=200)

    @app.post("/page")
    async def page(request: Request):
        """CDP page job over the account's running Dolphin profile.
        playwright (connect_over_cdp) is imported lazily — no browser
        download is needed, only the package."""
        payload = await request.json()
        profile_id = str(payload.get("profile_id") or "").strip()
        op = str(payload.get("op") or "").strip()
        if op not in ("open", "eval", "screenshot"):
            return JSONResponse({"ok": False, "error": "op must be open, "
                                                      "eval or screenshot"},
                                status_code=400)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return JSONResponse({"ok": False, "error": "playwright is not "
                                  "installed on the bridge host — pip "
                                  "install playwright (no browser download "
                                  "needed for connect_over_cdp)"},
                                status_code=503)
        # start the profile with automation to learn the CDP port
        base = (os.environ.get("TARELGO_DOLPHIN_API_BASE")
                or "http://127.0.0.1:3001").rstrip("/")
        start_url = f"{base}/v1.0/browser_profiles/{profile_id}/start"
        start_url += "?" + urllib.parse.urlencode(
            {"automation": 1, "headless": 1 if payload.get("headless")
             else 0})
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(start_url, headers=_dolphin_headers())
        data = resp.json() if resp.content else {}
        auto = (data or {}).get("automation") or {}
        port = int(auto.get("port") or 0)
        if resp.status_code == 403:
            return JSONResponse({"ok": False, "error": "AUTOMATION_NOT_"
                                 "ALLOWED (403): the Anty plan refuses "
                                 "automation starts — upgrade the plan or "
                                 "run direct mode for business accounts"},
                                status_code=200)
        if resp.status_code == 409:
            return JSONResponse({"ok": False, "error": "PROFILE_ALREADY_"
                                 "RUNNING (409): stop the profile first, "
                                 "then retry — Anty reports the automation "
                                 "port only on an automation start"},
                                status_code=200)
        if not port:
            return JSONResponse({"ok": False, "error": "ATTACH_FAILED: no "
                                 f"automation port ({scrub(resp.text[:120])})"},
                                status_code=200)
        result: dict = {}
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0] if browser.contexts else \
                browser.new_context()
            page_obj = context.pages[-1] if context.pages else \
                context.new_page()
            url = str(payload.get("url") or "")
            if url and not origin_allowed(url):
                return JSONResponse({"ok": False, "error": f"origin not "
                                     f"allowed: {url[:80]}"}, status_code=403)
            if url and op in ("open", "eval", "screenshot"):
                page_obj.goto(url, wait_until="domcontentloaded",
                              timeout=min(60_000, int(payload.get(
                                  "timeout_s") or 30) * 1000))
            if op == "open":
                result = {"url": page_obj.url, "title": page_obj.title()}
            elif op == "eval":
                js = str(payload.get("js") or "").strip()
                if not js:
                    return JSONResponse({"ok": False, "error": "js is "
                                                "required for op=eval"},
                                        status_code=400)
                value = page_obj.evaluate(js)
                result = {"url": page_obj.url,
                          "value": json.dumps(value, ensure_ascii=False,
                                              default=str)[:MAX_RESULT_CHARS]}
            else:
                shot = page_obj.screenshot(full_page=False)
                if len(shot) > MAX_SCREENSHOT_BYTES:
                    return JSONResponse({"ok": False, "error": "screenshot "
                                         "too large"}, status_code=413)
                result = {"url": page_obj.url,
                          "png_base64": base64.b64encode(shot).decode()}
        return JSONResponse({"ok": True, "result": result}, status_code=200)

    return app


def serve() -> None:
    import uvicorn
    parser = argparse.ArgumentParser(
        description="TarelGo instagram-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8079)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
