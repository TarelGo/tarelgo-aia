"""TarelGo AIA — tiktok-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the
things the kernel cannot do:

  1. PROXY-AWARE API CALLS (POST /api)
     A dolphin-mode account must reach open.tiktokapis.com through the
     SAME proxy its browser profile uses (IP consistency is the whole
     point of browser isolation). The bridge resolves the profile's
     proxy from the Dolphin Anty local API at call time and performs the
     call with httpx(proxy=...). The host is FIXED — a malformed path can
     never aim the call anywhere else. Proxy passwords never leave this
     process.

  2. BINARY FILE_UPLOAD CHUNKS (POST /upload)
     The kernel transport carries text only; TikTok's FILE_UPLOAD source
     needs a raw PUT of the media bytes to the upload_url minted by the
     init call. The bridge PUTs a base64-carried chunk to
     open-upload.tiktokapis.com (host-verified) through the profile's
     proxy.

  3. CDP PAGE JOBS (POST /page)
     DevTools-protocol jobs over the account's running Dolphin profile
     (Playwright connect_over_cdp): the tiktok.com-only origin allowlist
     covers the social actions (like / follow / comment) the official API
     does not expose.

  4. TIKTOK WEBHOOK DOOR (POST /webhook/tiktok)
     TikTok's callback registration sends ONE validation POST; the door
     answers it in-place ({"challenge": ...}) and forwards every real
     delivery — raw body + TikTok-Signature header intact — to the
     kernel ingest door, where the plugin verifies the signature
     fail-closed.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/tiktok-connector?key=<key> \
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8080

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /api, /upload and /page (unset = open
                                 loopback)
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

PLUGIN = "tiktok-connector"
VERSION = "1.0.0"
API_HOST = "open.tiktokapis.com"
UPLOAD_HOST = "open-upload.tiktokapis.com"
ORIGIN_ALLOWLIST = ("tiktok.com", "www.tiktok.com", "m.tiktok.com")
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000
MAX_UPLOAD_CHUNK_BYTES = 64 * 1024 * 1024   # one chunk, documented limit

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


def origin_allowed(url: str) -> bool:
    """CDP page jobs may touch tiktok.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def api_request_shape(method: str, path: str, query: dict,
                      json_body, access_token: str) -> str:
    """Build the FINAL URL for a proxied API call. The host is FIXED here;
    the access token rides the Authorization header only — never the
    query string, never the body."""
    method = method.upper()
    path = str(path).lstrip("/")
    url = f"https://{API_HOST}/{path}"
    if query and method == "GET":
        url += "?" + urllib.parse.urlencode(query)
    return url


def upload_url_allowed(upload_url: str) -> bool:
    """FILE_UPLOAD chunks go to open-upload.tiktokapis.com ONLY."""
    try:
        parsed = urllib.parse.urlparse(str(upload_url or ""))
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and \
        (host == UPLOAD_HOST or host.endswith("." + UPLOAD_HOST))


def validation_answer(body: bytes) -> str | None:
    """TikTok callback registration sends ONE validation POST; the door
    must answer {"challenge": <value>} within seconds. Tolerates the
    documented envelope (event=validation, value.challenge) and a bare
    {"challenge": ...} body. Returns the JSON answer or None when the
    delivery is NOT a validation request."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001 — not JSON at all
        return None
    if not isinstance(payload, dict):
        return None
    challenge = ""
    if str(payload.get("event") or "") == "validation":
        value = payload.get("value")
        if isinstance(value, dict):
            challenge = str(value.get("challenge") or "")
        elif isinstance(value, str):
            challenge = value
        else:
            challenge = str(payload.get("challenge") or "")
    elif "challenge" in payload and len(payload) <= 2:
        challenge = str(payload.get("challenge") or "")
    return json.dumps({"challenge": challenge}) if challenge else None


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
    scanning the paginated profile list. Returns {} when the profile has
    no proxy."""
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

    app = FastAPI(title="TarelGo tiktok-connector bridge",
                  version=VERSION, docs_url=None, redoc_url=None)

    async def guarded_json(request: Request):
        """Shared X-Bridge-Token guard; returns (payload, error_response)."""
        if not check_bridge_token(request.headers.get("x-bridge-token")):
            return None, JSONResponse({"ok": False, "code": "BRIDGE_AUTH"},
                                      status_code=401)
        return await request.json(), None

    @app.get("/health")
    async def health():
        return {"ok": True, "service": PLUGIN, "version": VERSION,
                "dolphin_api_base": os.environ.get("TARELGO_DOLPHIN_API_BASE")
                or "http://127.0.0.1:3001"}

    @app.post("/webhook/tiktok")
    async def webhook(request: Request):
        """Answer the one-time validation challenge in-place; forward real
        deliveries (raw body + TikTok-Signature) to the ingest door, where
        the plugin verifies the signature fail-closed."""
        body = await request.body()
        answer = validation_answer(body)
        if answer is not None:
            return JSONResponse(json.loads(answer), status_code=200)
        url = (os.environ.get("TARELGO_BRIDGE_INGEST_URL") or "").strip()
        if not url:
            return JSONResponse({"ok": False,
                                 "error": "TARELGO_BRIDGE_INGEST_URL not set"},
                                status_code=503)
        headers = {"Content-Type": "application/json"}
        sig = request.headers.get("tiktok-signature")
        if sig:
            headers["TikTok-Signature"] = sig
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, content=body, headers=headers)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.post("/api")
    async def api(request: Request):
        """Proxy-aware API call for dolphin-mode accounts."""
        payload, err = await guarded_json(request)
        if err:
            return err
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
        url = api_request_shape(method, str(payload.get("path") or ""),
                                payload.get("query") or {},
                                payload.get("json_body"),
                                str(payload.get("access_token") or ""))
        headers = {"Authorization": f"Bearer {payload.get('access_token')}"}
        try:
            with httpx.Client(timeout=30.0, proxy=proxy) as client:
                if json_payload := payload.get("json_body"):
                    headers["Content-Type"] = "application/json; charset=UTF-8"
                    resp = client.post(url, content=json.dumps(
                        json_payload, ensure_ascii=False).encode("utf-8"),
                        headers=headers)
                elif method == "GET":
                    resp = client.get(url, headers=headers)
                else:
                    headers["Content-Type"] = "application/json; charset=UTF-8"
                    resp = client.post(url, content=b"{}", headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": ""},
                            status_code=200)

    @app.post("/upload")
    async def upload(request: Request):
        """One FILE_UPLOAD chunk: PUT raw bytes to the minted upload_url
        through the profile's proxy. Base64-carried, one chunk (<= 64 MB)
        — larger media is out of scope for the loopback bridge."""
        payload, err = await guarded_json(request)
        if err:
            return err
        upload_url = str(payload.get("upload_url") or "").strip()
        if not upload_url_allowed(upload_url):
            return JSONResponse({"ok": False, "error": "upload_url host "
                                 f"not allowed: {upload_url[:80]}"},
                                status_code=403)
        profile_id = str(payload.get("profile_id") or "").strip()
        proxy = None
        if profile_id:
            try:
                proxy = dolphin_profile_proxy(profile_id)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(
                    {"ok": False, "error": f"DOLPHIN_UNAVAILABLE: "
                                            f"{scrub(exc)}"},
                    status_code=200)
        try:
            chunk = base64.b64decode(str(payload.get("content_base64") or ""))
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "content_base64 is "
                                 "not valid base64"}, status_code=400)
        if not chunk or len(chunk) > MAX_UPLOAD_CHUNK_BYTES:
            return JSONResponse({"ok": False, "error": f"chunk must be 1.."
                                 f"{MAX_UPLOAD_CHUNK_BYTES} bytes"},
                                status_code=400)
        try:
            with httpx.Client(timeout=120.0, proxy=proxy) as client:
                resp = client.put(upload_url, content=chunk)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": scrub(exc)},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:2_000], "error": ""},
                            status_code=200)

    @app.post("/page")
    async def page(request: Request):
        """CDP page job over the account's running Dolphin profile.
        playwright (connect_over_cdp) is imported lazily — no browser
        download is needed, only the package."""
        payload, err = await guarded_json(request)
        if err:
            return err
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
                                 "automation starts — upgrade the plan"},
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
        description="TarelGo tiktok-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
