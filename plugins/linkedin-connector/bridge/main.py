"""TarelGo AIA — linkedin-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the
things the kernel cannot do:

  1. PROXY-AWARE API CALLS (POST /api)
     A dolphin-mode account must reach api.linkedin.com through the
     SAME proxy its browser profile uses (IP consistency is the whole
     point of browser isolation). The bridge resolves the profile's
     proxy from the Dolphin Anty local API at call time and performs
     the call with httpx(proxy=...), carrying the pinned
     LinkedIn-Version header, the X-Restli-Protocol-Version header and
     the OAuth bearer. The host is FIXED to api.linkedin.com — a
     malformed path can never aim the call (or the token) anywhere else.
     Proxy passwords never leave this process.

  2. IMAGE SEAM — registerUpload + BINARY PUT (POST /image_upload)
     The kernel transport carries text only, but an image post needs
     POST /rest/images?action=initializeUpload and then a PUT of the
     RAW BYTES to the uploadUrl LinkedIn returns. The bridge does
     both: it takes the bytes from content_base64 (or fetches an
     https image_url), registers the upload, PUTs the bytes through
     the profile's proxy (the upload host must be an https
     *.linkedin.com host — anything else is refused) and answers with
     the image URN.

  3. LINKEDIN WEBHOOK DOOR (POST /webhook/linkedin)
     LinkedIn does NOT use a one-time GET handshake (unlike Meta or
     X CRC) — trust is established by the X-LinkedIn-Signature HMAC on
     every delivery. The bridge forwards each POST — raw body +
     signature header intact — to the kernel ingest door, where the
     plugin verifies the signature fail-closed. There is deliberately
     no GET route here to fake.

  4. CDP PAGE JOBS (POST /page, optional)
     DevTools-protocol jobs over the account's running Dolphin profile
     (Playwright connect_over_cdp): open a linkedin.com URL, evaluate
     whitelisted-origin JS, screenshot. Origin allowlist is
     linkedin.com / www.linkedin.com only.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_BRIDGE_TOKEN=<random shared secret> \
    TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/linkedin-connector?key=<key> \
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8086

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /api, /image_upload, /page (unset =
                                 open loopback)
    TARELGO_BRIDGE_INGEST_URL    full ingest-door URL with ?key=...
    TARELGO_DOLPHIN_API_BASE     default http://127.0.0.1:3001
    TARELGO_DOLPHIN_TOKEN        Dolphin Anty API token (for proxy resolution)
"""
import argparse
import base64
import json
import os
import urllib.parse

PLUGIN = "linkedin-connector"
VERSION = "1.0.0"
API_HOST = "api.linkedin.com"
ORIGIN_ALLOWLIST = ("linkedin.com", "www.linkedin.com")
UPLOAD_HOST_SUFFIXES = ("linkedin.com",)
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000
MAX_IMAGE_BYTES = 10 * 1024 * 1024          # binary image seam cap (10 MB)
MAX_RESPONSE_CHARS = 20_000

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
    auth = f"{urllib.parse.quote(user, safe='')}:" \
           f"{urllib.parse.quote(pwd, safe='')}@" if user else ""
    return f"{scheme}://{auth}{host}:{port}"


def check_bridge_token(header_value: str | None) -> bool:
    """X-Bridge-Token check against TARELGO_BRIDGE_TOKEN; unset env means
    the loopback-only bridge accepts local callers without a token."""
    expected = (os.environ.get("TARELGO_BRIDGE_TOKEN") or "").strip()
    if not expected:
        return True
    return (header_value or "").strip() == expected


def origin_allowed(url: str) -> bool:
    """CDP page jobs may touch linkedin.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def upload_url_allowed(url: str) -> bool:
    """The uploadUrl LinkedIn returned must be https on a *.linkedin.com
    host — the bridge does not ship bytes to strangers."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme != "https" or not host:
        return False
    return any(host == s or host.endswith("." + s)
               for s in UPLOAD_HOST_SUFFIXES)


def api_request_shape(method: str, path: str, query: dict) -> str:
    """Build the FINAL URL for a proxied API call. The host is FIXED to
    api.linkedin.com; the access token rides the Authorization header
    only — never the query string, never the body."""
    path = str(path).lstrip("/")
    url = f"https://{API_HOST}/{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return url


def decode_image_base64(content_base64: str) -> bytes:
    """content_base64 -> bytes; raises ValueError when not valid base64."""
    raw = base64.b64decode(str(content_base64 or ""), validate=False)
    if not raw:
        raise ValueError("content_base64 decoded to zero bytes")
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


def _resolve_proxy_or_error(profile_id: str) -> tuple:
    """(proxy, error_json_or_None) — the shared profile-proxy resolution
    for /api and /image_upload."""
    if not profile_id:
        return None, None
    try:
        return dolphin_profile_proxy(profile_id), None
    except LookupError:
        return None, {"ok": False, "status": 404,
                      "error": f"PROFILE_NOT_FOUND: Anty profile "
                               f"'{profile_id}' not found", "text": ""}
    except Exception as exc:  # noqa: BLE001 — network errors are answers
        return None, {"ok": False, "status": 502,
                      "error": f"DOLPHIN_UNAVAILABLE: {scrub(exc)}",
                      "text": ""}


def _load_image_blob(payload: dict, proxy) -> tuple:
    """(blob, error_string) — bytes from content_base64 or a fetched
    https image_url (PULL), capped at MAX_IMAGE_BYTES."""
    b64 = str(payload.get("content_base64") or "").strip()
    image_url = str(payload.get("image_url") or "").strip()
    if b64 and image_url:
        return b"", "give exactly ONE image source — content_base64 or " \
                    "image_url"
    try:
        if b64:
            return decode_image_base64(b64), ""
        if not image_url.lower().startswith("https://"):
            return b"", "image_url must be an https URL"
        with httpx.Client(timeout=60.0, proxy=proxy, follow_redirects=True) \
                as client:
            resp = client.get(image_url)
            resp.raise_for_status()
            blob = resp.content
        if not blob:
            return b"", "image_url fetched zero bytes"
        if len(blob) > MAX_IMAGE_BYTES:
            return b"", (f"image is {len(blob)} bytes — the binary seam "
                         f"caps at {MAX_IMAGE_BYTES}")
        return blob, ""
    except ValueError as exc:
        return b"", scrub(exc)
    except Exception as exc:  # noqa: BLE001 — network errors are answers
        return b"", f"image fetch failed: {scrub(exc)}"


# --------------------------------------------------------- fastapi app ---
def build_app():
    """Lazily build the FastAPI app so importing this module without
    fastapi installed stays harmless (plugin test harness)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    app = FastAPI(title="TarelGo linkedin-connector bridge",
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
        """Proxy-aware api.linkedin.com call for dolphin-mode accounts.
        GET/POST/PUT/DELETE; the host is locked to api.linkedin.com; the
        bearer rides the Authorization header, the pinned LinkedIn-Version
        and X-Restli-Protocol-Version headers go on every /rest/ call and
        the x-linkedin-id response header (new-post URN) is passed back."""
        payload, err = await guarded_json(request)
        if err:
            return err
        profile_id = str(payload.get("profile_id") or "").strip()
        method = str(payload.get("method") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "DELETE"):
            return JSONResponse({"ok": False, "error": "method must be GET,"
                                 " POST, PUT or DELETE"}, status_code=400)
        proxy, err_json = _resolve_proxy_or_error(profile_id)
        if err_json is not None:
            return JSONResponse(err_json, status_code=200)
        if httpx is None:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "httpx is not installed",
                                 "text": ""}, status_code=503)
        url = api_request_shape(method, str(payload.get("path") or ""),
                                payload.get("query") or {})
        headers = {"Authorization": f"Bearer {payload.get('access_token')}",
                   "LinkedIn-Version": str(payload.get("version")
                                           or "202406")}
        if url.startswith(f"https://{API_HOST}/rest/"):
            headers["X-Restli-Protocol-Version"] = \
                str(payload.get("restli") or "2.0.0")
        try:
            with httpx.Client(timeout=30.0, proxy=proxy) as client:
                if payload.get("json_body") is not None:
                    headers["Content-Type"] = "application/json"
                    resp = client.request(method, url, content=json.dumps(
                        payload["json_body"],
                        ensure_ascii=False).encode("utf-8"), headers=headers)
                elif payload.get("form") is not None:
                    headers["Content-Type"] = \
                        "application/x-www-form-urlencoded"
                    resp = client.request(method, url, content=urllib.parse
                                          .urlencode(payload["form"]),
                                          headers=headers)
                else:
                    resp = client.request(method, url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "linkedin_id": resp.headers.get(
                                 "x-linkedin-id", ""),
                             "text": resp.text[:MAX_RESPONSE_CHARS],
                             "error": ""}, status_code=200)

    @app.post("/image_upload")
    async def image_upload(request: Request):
        """The image seam: POST /rest/images?action=initializeUpload to
        register the upload, then a binary PUT of the raw bytes to the
        uploadUrl LinkedIn returned — through the profile's proxy.
        The upload host must be https *.linkedin.com or the PUT is
        refused (the bridge does not ship bytes to strangers)."""
        payload, err = await guarded_json(request)
        if err:
            return err
        profile_id = str(payload.get("profile_id") or "").strip()
        owner_urn = str(payload.get("owner_urn") or "").strip()
        if not owner_urn:
            return JSONResponse({"ok": False, "error": "owner_urn (the "
                                 "author URN) is required"},
                                status_code=400)
        if httpx is None:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "httpx is not installed",
                                 "text": ""}, status_code=503)
        proxy, err_json = _resolve_proxy_or_error(profile_id)
        if err_json is not None:
            return JSONResponse(err_json, status_code=200)
        blob, img_err = _load_image_blob(payload, proxy)
        if img_err:
            return JSONResponse({"ok": False,
                                 "error": f"image source refused: "
                                          f"{img_err}"}, status_code=400)
        headers = {"Authorization": f"Bearer {payload.get('access_token')}",
                   "LinkedIn-Version": str(payload.get("version")
                                           or "202406"),
                   "X-Restli-Protocol-Version":
                       str(payload.get("restli") or "2.0.0"),
                   "Content-Type": "application/json"}
        register_url = api_request_shape(
            "POST", "rest/images", {"action": "initializeUpload"})
        try:
            with httpx.Client(timeout=60.0, proxy=proxy) as client:
                resp = client.post(register_url, content=json.dumps(
                    {"initializeUploadRequest": {
                        "fileSizeBytes": len(blob),
                        "owner": owner_urn}}).encode("utf-8"),
                    headers=headers)
                if not 200 <= resp.status_code < 300:
                    return JSONResponse(
                        {"ok": False, "status": resp.status_code,
                         "error": f"initializeUpload refused (HTTP "
                                  f"{resp.status_code}): "
                                  f"{scrub(resp.text[:200])}",
                         "text": resp.text[:MAX_RESPONSE_CHARS]},
                        status_code=200)
                data = resp.json() if resp.content else {}
                value = (data or {}).get("value") or {}
                upload_url = str(value.get("uploadUrl") or "").strip()
                image_urn = str(value.get("image") or "").strip()
                if not upload_url or not image_urn:
                    return JSONResponse(
                        {"ok": False, "status": resp.status_code,
                         "error": "initializeUpload answered without "
                                  f"uploadUrl/image: "
                                  f"{scrub(str(data)[:200])}",
                         "text": resp.text[:MAX_RESPONSE_CHARS]},
                        status_code=200)
                if not upload_url_allowed(upload_url):
                    return JSONResponse(
                        {"ok": False, "status": 403,
                         "error": f"upload host refused: the uploadUrl "
                                  f"must be an https *.linkedin.com host "
                                  f"({scrub(upload_url[:80])})",
                         "text": ""}, status_code=200)
                put = client.put(upload_url, content=blob,
                                 headers={"Content-Type":
                                          str(payload.get("mime")
                                              or "application/"
                                                 "octet-stream")})
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= put.status_code < 300,
                             "status": put.status_code,
                             "image_urn": image_urn,
                             "bytes": len(blob),
                             "text": put.text[:2000], "error": ""},
                            status_code=200)

    @app.post("/webhook/linkedin")
    async def webhook(request: Request):
        """Forward real deliveries (raw body + X-LinkedIn-Signature) to
        the ingest door, where the plugin verifies the signature
        fail-closed. No GET handshake exists for LinkedIn — POST only."""
        url = (os.environ.get("TARELGO_BRIDGE_INGEST_URL") or "").strip()
        if not url:
            return JSONResponse({"ok": False,
                                 "error": "TARELGO_BRIDGE_INGEST_URL not set"},
                                status_code=503)
        if httpx is None:
            return JSONResponse({"ok": False,
                                 "error": "httpx is not installed"},
                                status_code=503)
        body = await request.body()
        headers = {"Content-Type": "application/json"}
        sig = request.headers.get("x-linkedin-signature")
        if sig:
            headers["X-LinkedIn-Signature"] = sig
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, content=body, headers=headers)
        except Exception as exc:  # noqa: BLE001 — ingest door unreachable
            return JSONResponse({"ok": False,
                                 "error": f"ingest door unreachable: "
                                          f"{scrub(exc)}"},
                                status_code=502)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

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
        url = str(payload.get("url") or "")
        if url and not origin_allowed(url):
            return JSONResponse({"ok": False, "error": f"origin not "
                                 f"allowed: {url[:80]}"}, status_code=403)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return JSONResponse({"ok": False, "error": "playwright is not "
                                 "installed on the bridge host — pip "
                                 "install playwright (no browser download "
                                 "needed for connect_over_cdp)"},
                                status_code=503)
        try:
            timeout_s = min(60, int(payload.get("timeout_s") or 30))
        except (TypeError, ValueError):
            timeout_s = 30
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
            if url:
                page_obj.goto(url, wait_until="domcontentloaded",
                              timeout=timeout_s * 1000)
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
        description="TarelGo linkedin-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8086)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
