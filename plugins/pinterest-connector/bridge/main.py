"""TarelGo AIA — pinterest-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the
things the kernel cannot do:

  1. PROXY-AWARE API CALLS (POST /api)
     A dolphin-mode account must reach api.pinterest.com through the
     SAME proxy its browser profile uses (IP consistency is the whole
     point of browser isolation). The bridge resolves the profile's
     proxy from the Dolphin Anty local API at call time and performs
     the call with httpx(proxy=...). The host is FIXED to
     api.pinterest.com — a malformed path can never aim the call (or
     the OAuth bearer token) anywhere else. Proxy passwords never leave
     this process.

  2. BINARY IMAGE POST (POST /pin_image)
     The kernel transport carries text only, but Pinterest accepts a
     pin whose media_source is image_base64 — RAW BYTES in a JSON body.
     The bridge carries the bytes: it POSTs /v5/pins with the plugin's
     body (media_source already swapped to image_base64) through the
     profile's proxy, so the binary upload rides the same IP as the
     account's browser. Size caps and JSON encoding are enforced here.

  3. CDP PAGE JOBS (POST /page, optional)
     DevTools-protocol jobs over the account's running Dolphin profile
     (Playwright connect_over_cdp): open a pinterest.com URL, evaluate
     whitelisted-origin JS, screenshot. Origin allowlist is
     pinterest.com only — for the manual flows the API lacks a right
     for (claimed-account work, rich-pin UI checks).

NO webhook door (deliberate): Pinterest has no general webhook service,
so this bridge has nothing to handshake or forward — the plugin declares
no ingest permission and nothing here pretends otherwise.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8085

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /api, /pin_image and /page (unset =
                                 open loopback)
    TARELGO_DOLPHIN_API_BASE     default http://127.0.0.1:3001
    TARELGO_DOLPHIN_TOKEN        Dolphin Anty API token (for proxy resolution)
"""
# NOTE: no `from __future__ import annotations` here on purpose — FastAPI
# resolves route annotations with get_type_hints (function globals only),
# and a module-level future import turns `request: Request` into a string
# it cannot resolve when Request is imported inside build_app (every route
# then 422s with a phantom query-parameter error). Python 3.10+ evaluates
# the `X | None` annotations below at def time, which is fine.
import argparse
import base64
import json
import os
import urllib.parse

PLUGIN = "pinterest-connector"
VERSION = "1.0.0"
API_HOST = "api.pinterest.com"
ORIGIN_ALLOWLIST = ("pinterest.com", "www.pinterest.com")
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000
MAX_IMAGE_BYTES = 10 * 1024 * 1024          # binary image body cap (10 MB)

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
    """CDP page jobs may touch pinterest.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def api_request_shape(method: str, path: str, query: dict) -> str:
    """Build the FINAL URL for a proxied API call. The host is FIXED to
    api.pinterest.com; the access token rides the Authorization header
    only — never the query string, never the body."""
    path = str(path).lstrip("/")
    url = f"https://{API_HOST}/{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return url


def decode_image_base64(content_base64: str) -> bytes:
    """image_base64 -> bytes; raises ValueError when not valid base64."""
    raw = base64.b64decode(str(content_base64 or ""), validate=False)
    if not raw:
        raise ValueError("image_base64 decoded to zero bytes")
    return raw


def scrub(text: str) -> str:
    """Best-effort credential scrub for bridge-side error strings."""
    out = str(text)
    for env in ("TARELGO_DOLPHIN_TOKEN", "TARELGO_BRIDGE_TOKEN"):
        tok = (os.environ.get(env) or "").strip()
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
    from fastapi.responses import JSONResponse

    app = FastAPI(title="TarelGo pinterest-connector bridge",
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

    @app.post("/api")
    async def api(request: Request):
        """Proxy-aware api.pinterest.com call for dolphin-mode accounts.
        GET/POST/DELETE/PATCH; the host is locked to api.pinterest.com
        and the bearer token rides the Authorization header only."""
        payload, err = await guarded_json(request)
        if err:
            return err
        profile_id = str(payload.get("profile_id") or "").strip()
        method = str(payload.get("method") or "GET").upper()
        if method not in ("GET", "POST", "DELETE", "PATCH", "PUT"):
            return JSONResponse({"ok": False, "error": "method must be GET,"
                                 " POST, DELETE, PATCH or PUT"},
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
        bearer = str(payload.get("access_token") or "").strip()
        if not bearer:
            return JSONResponse({"ok": False, "error": "access_token is "
                                 "required"}, status_code=400)
        url = api_request_shape(method, str(payload.get("path") or ""),
                                payload.get("query") or {})
        headers = {"Authorization": f"Bearer {bearer}"}
        if httpx is None:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "httpx is not installed",
                                 "text": ""}, status_code=503)
        try:
            with httpx.Client(timeout=30.0, proxy=proxy) as client:
                if payload.get("json_body") is not None:
                    headers["Content-Type"] = "application/json"
                    resp = client.request(method, url, content=json.dumps(
                        payload["json_body"],
                        ensure_ascii=False).encode("utf-8"), headers=headers)
                else:
                    resp = client.request(method, url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": ""},
                            status_code=200)

    @app.post("/pin_image")
    async def pin_image(request: Request):
        """The binary image seam: POST /v5/pins with media_source
        image_base64 — RAW BYTES inside the JSON body, through the
        profile's proxy. The plugin has already resolved the image to
        base64 and swapped the media_source; the host is FIXED to
        api.pinterest.com."""
        payload, err = await guarded_json(request)
        if err:
            return err
        profile_id = str(payload.get("profile_id") or "").strip()
        body = payload.get("body")
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "body (the /v5/pins "
                                 "JSON) is required"}, status_code=400)
        media_source = body.get("media_source")
        if not isinstance(media_source, dict):
            return JSONResponse({"ok": False, "error": "body.media_source "
                                 "is required"}, status_code=400)
        # the raw bytes must already ride the media_source (data= base64)
        try:
            size = len(decode_image_base64(media_source.get("data") or ""))
        except Exception as exc:  # noqa: BLE001 — binascii errors included
            return JSONResponse({"ok": False,
                                 "error": f"image_base64 is not valid: "
                                          f"{scrub(exc)}"}, status_code=400)
        if size > MAX_IMAGE_BYTES:
            return JSONResponse({"ok": False, "error": f"image is {size} "
                                 f"bytes — the binary route caps at "
                                 f"{MAX_IMAGE_BYTES}"}, status_code=413)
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
        bearer = str(payload.get("access_token") or "").strip()
        if not bearer:
            return JSONResponse({"ok": False, "error": "access_token is "
                                 "required"}, status_code=400)
        url = api_request_shape("POST", "v5/pins", {})
        headers = {"Authorization": f"Bearer {bearer}",
                   "Content-Type": "application/json"}
        if httpx is None:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "httpx is not installed",
                                 "text": ""}, status_code=503)
        try:
            with httpx.Client(timeout=60.0, proxy=proxy) as client:
                resp = client.post(url, content=json.dumps(
                    body, ensure_ascii=False).encode("utf-8"),
                    headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": "",
                             "bytes": size},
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
                                 "eval or screenshot"}, status_code=400)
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
        if httpx is None:
            return JSONResponse({"ok": False,
                                 "error": "httpx is not installed"},
                                status_code=503)
        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(start_url, headers=_dolphin_headers())
        except Exception as exc:  # noqa: BLE001 — Anty down is an answer
            return JSONResponse({"ok": False, "error": f"ATTACH_FAILED: "
                                 f"Dolphin Anty is not reachable on this "
                                 f"host: {scrub(exc)}"}, status_code=200)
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
        description="TarelGo pinterest-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8085)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
