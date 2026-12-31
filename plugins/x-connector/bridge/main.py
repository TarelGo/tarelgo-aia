"""TarelGo AIA — x-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the
things the kernel cannot do:

  1. PROXY-AWARE API CALLS (POST /api)
     A dolphin-mode account must reach api.x.com / api.twitter.com /
     upload.twitter.com through the SAME proxy its browser profile uses
     (IP consistency is the whole point of browser isolation). The
     bridge resolves the profile's proxy from the Dolphin Anty local API
     at call time and performs the call with httpx(proxy=...). The host
     is FIXED to the X allowlist — a malformed path can never aim the
     call anywhere else. Proxy passwords never leave this process. The
     x-rate-limit-* response headers are passed back so the plugin can
     surface them structured.

  2. BINARY MEDIA CHUNKS (POST /upload)
     The kernel transport carries text only; X's chunked media upload
     APPENDs RAW BYTES to upload.twitter.com. The bridge carries the
     bytes: op=probe sizes a media_url, op=append_b64 APPENDs one
     base64-carried chunk (<= 5 MB, documented chunk cap), op=append_url
     fetches a public media URL and APPENDs it in 4 MB chunks — always
     to the FIXED upload.twitter.com host, through the profile's proxy.
     A media_url fetch refuses private/loopback/reserved targets (SSRF
     guard).

  3. X WEBHOOK DOOR (GET/POST /webhook/x)
     X verifies a callback URL with a one-time GET CRC challenge
     (?crc_token=...); the door answers it in-place with
     {"response_token": "sha256=..."} HMAC'd with the app secret, then
     forwards every real delivery — raw body + X-Twitter-Webhooks-
     Signature header intact — to the kernel ingest door, where the
     plugin verifies the signature fail-closed.

  4. CDP PAGE JOBS (POST /page)
     DevTools-protocol jobs over the account's running Dolphin profile
     (Playwright connect_over_cdp): the x.com/twitter.com-only origin
     allowlist covers the social actions the plugin can perform in the
     web UI from the profile's own IP/fingerprint.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/x-connector?key=<key> \
    TARELGO_X_WEBHOOK_SECRET=<account app_secret> \
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8084

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /api, /upload and /page (unset = open
                                 loopback)
    TARELGO_BRIDGE_INGEST_URL    full ingest-door URL with ?key=...
    TARELGO_X_WEBHOOK_SECRET     the app_secret used to answer the CRC
                                 challenge (same value as the account's
                                 app_secret in x_accounts_json)
    TARELGO_DOLPHIN_API_BASE     default http://127.0.0.1:3001
    TARELGO_DOLPHIN_TOKEN        Dolphin Anty API token (for proxy resolution)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import urllib.parse

PLUGIN = "x-connector"
VERSION = "1.0.0"
API_HOSTS = ("api.x.com", "api.twitter.com", "upload.twitter.com")
UPLOAD_HOST = "upload.twitter.com"
UPLOAD_PATH = "/1.1/media/upload.json"
ORIGIN_ALLOWLIST = ("x.com", "www.x.com", "twitter.com", "www.twitter.com",
                    "mobile.twitter.com")
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000
MAX_UPLOAD_CHUNK_BYTES = 5 * 1024 * 1024    # one APPEND chunk, documented cap
FETCH_CHUNK_BYTES = 4 * 1024 * 1024         # bridge-side APPEND chunking
MAX_FETCH_BYTES = 512 * 1024 * 1024         # INIT total_bytes ceiling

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
    """CDP page jobs may touch x.com/twitter.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def host_allowed(host: str) -> bool:
    """Proxied API calls ride the X host allowlist only."""
    host = str(host or "").strip().lower()
    return host in API_HOSTS or any(host.endswith("." + h)
                                    for h in API_HOSTS)


def api_request_shape(method: str, host: str, path: str, query: dict) -> str:
    """Build the FINAL URL for a proxied API call. The host is FIXED to
    the X allowlist; the access token rides the Authorization header
    only — never the query string, never the body."""
    method = method.upper()
    path = str(path).lstrip("/")
    url = f"https://{host}/{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return url


def crc_response_token(crc_token: str, secret: str) -> str:
    """X CRC handshake: base64(HMAC-SHA256(secret, crc_token)) under the
    sha256= prefix. Pure helper — safe to test without httpx."""
    digest = hmac.new(secret.encode("utf-8"),
                      str(crc_token).encode("utf-8"),
                      hashlib.sha256).digest()
    return "sha256=" + base64.b64encode(digest).decode()


def fetch_url_allowed(url: str) -> bool:
    """A media_url the bridge fetches must be https AND resolve only to
    public IPs (SSRF guard: private, loopback, link-local and reserved
    ranges are refused)."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme != "https" or not host:
        return False
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def scrub(text: str) -> str:
    """Best-effort credential scrub for bridge-side error strings."""
    out = str(text)
    for env in ("TARELGO_DOLPHIN_TOKEN", "TARELGO_BRIDGE_TOKEN",
                "TARELGO_X_WEBHOOK_SECRET"):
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


def rate_limit_headers(headers) -> dict:
    """Pick the x-rate-limit-* headers out of an httpx response so the
    plugin can surface them structured."""
    if headers is None:
        return {}
    return {k: headers[k] for k in
            ("x-rate-limit-limit", "x-rate-limit-remaining",
             "x-rate-limit-reset") if headers.get(k)}


# --------------------------------------------------------- fastapi app ---
def build_app():
    """Lazily build the FastAPI app so importing this module without
    fastapi installed stays harmless (plugin test harness)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    app = FastAPI(title="TarelGo x-connector bridge",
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

    @app.get("/webhook/x")
    async def crc_challenge(request: Request):
        """X's one-time CRC GET handshake: answer with response_token =
        sha256=<base64 HMAC-SHA256(app_secret, crc_token)>. No secret
        configured -> 503 (the challenge is NOT guessed)."""
        crc_token = request.query_params.get("crc_token") or ""
        secret = (os.environ.get("TARELGO_X_WEBHOOK_SECRET") or "").strip()
        if not secret:
            return JSONResponse({"ok": False, "error": "TARELGO_X_WEBHOOK_"
                                 "SECRET not set — the CRC challenge cannot "
                                 "be answered"}, status_code=503)
        if not crc_token:
            return JSONResponse({"ok": False,
                                 "error": "crc_token query param missing"},
                                status_code=400)
        return JSONResponse({"response_token":
                             crc_response_token(crc_token, secret)},
                            status_code=200)

    @app.post("/webhook/x")
    async def webhook(request: Request):
        """Forward real deliveries (raw body + X-Twitter-Webhooks-
        Signature) to the ingest door, where the plugin verifies the
        signature fail-closed."""
        url = (os.environ.get("TARELGO_BRIDGE_INGEST_URL") or "").strip()
        if not url:
            return JSONResponse({"ok": False,
                                 "error": "TARELGO_BRIDGE_INGEST_URL not set"},
                                status_code=503)
        body = await request.body()
        headers = {"Content-Type": "application/json"}
        sig = request.headers.get("x-twitter-webhooks-signature")
        if sig:
            headers["X-Twitter-Webhooks-Signature"] = sig
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, content=body, headers=headers)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.post("/api")
    async def api(request: Request):
        """Proxy-aware API call for dolphin-mode accounts. GET/POST/
        DELETE; the host is locked to the X allowlist; the answer carries
        the x-rate-limit-* headers back to the plugin."""
        payload, err = await guarded_json(request)
        if err:
            return err
        profile_id = str(payload.get("profile_id") or "").strip()
        method = str(payload.get("method") or "GET").upper()
        host = str(payload.get("host") or "api.x.com").strip().lower()
        if method not in ("GET", "POST", "DELETE"):
            return JSONResponse({"ok": False,
                                 "error": "method must be GET, POST or DELETE"},
                                status_code=400)
        if not host_allowed(host):
            return JSONResponse({"ok": False,
                                 "error": f"host not allowed: {host[:80]}"},
                                status_code=403)
        proxy = None
        if profile_id:
            try:
                proxy = dolphin_profile_proxy(profile_id)
            except LookupError:
                return JSONResponse(
                    {"ok": False, "status": 404,
                     "error": f"PROFILE_NOT_FOUND: Anty profile "
                              f"'{profile_id}' not found",
                     "text": "", "rate_limit": {}}, status_code=200)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(
                    {"ok": False, "status": 502,
                     "error": f"DOLPHIN_UNAVAILABLE: {scrub(exc)}",
                     "text": "", "rate_limit": {}}, status_code=200)
        url = api_request_shape(method, host, str(payload.get("path") or ""),
                                payload.get("query") or {})
        headers = {"Authorization": f"Bearer {payload.get('access_token')}"}
        try:
            with httpx.Client(timeout=30.0, proxy=proxy) as client:
                if payload.get("json_body") is not None:
                    headers["Content-Type"] = \
                        "application/json; charset=UTF-8"
                    resp = client.request(method, url, content=json.dumps(
                        payload["json_body"],
                        ensure_ascii=False).encode("utf-8"),
                        headers=headers)
                else:
                    resp = client.request(method, url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": "",
                                 "rate_limit": {}}, status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": "",
                             "rate_limit": rate_limit_headers(resp.headers)},
                            status_code=200)

    @app.post("/upload")
    async def upload(request: Request):
        """The binary seam for X's chunked media upload.
        op=probe      -> size a public media_url (HEAD/GET, SSRF-guarded)
        op=append_b64 -> APPEND one base64-carried chunk (<= 5 MB)
        op=append_url -> fetch a public media_url and APPEND it in 4 MB
                         chunks, segment_index starting at 0
        The APPEND target is FIXED to upload.twitter.com; the media_url
        fetch refuses private/loopback/reserved targets."""
        payload, err = await guarded_json(request)
        if err:
            return err
        op = str(payload.get("op") or "").strip()
        if op not in ("probe", "append_b64", "append_url"):
            return JSONResponse({"ok": False, "error": "op must be probe, "
                                 "append_b64 or append_url"}, status_code=400)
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
        media_url = str(payload.get("media_url") or "").strip()
        if op in ("probe", "append_url") and not fetch_url_allowed(media_url):
            return JSONResponse({"ok": False, "error": "media_url is not a "
                                 "fetchable public https URL: "
                                 f"{media_url[:80]}"}, status_code=403)
        upload_url = f"https://{UPLOAD_HOST}{UPLOAD_PATH}"
        if op == "probe":
            if httpx is None:
                return JSONResponse({"ok": False,
                                     "error": "httpx is not installed"},
                                    status_code=503)
            try:
                with httpx.Client(timeout=30.0) as client:
                    resp = client.head(media_url, follow_redirects=True)
                    size = int(resp.headers.get("content-length") or 0)
                    if size <= 0:
                        # some CDNs answer HEAD without content-length
                        with client.stream("GET", media_url,
                                           follow_redirects=True) as stream:
                            size = 0
                            async_len = stream.headers.get("content-length")
                            if async_len:
                                size = int(async_len)
                            else:
                                for chunk in stream.iter_bytes():
                                    size += len(chunk)
                                    if size > MAX_FETCH_BYTES:
                                        break
            except ValueError:
                return JSONResponse({"ok": False, "error": "content-length "
                                     "is not an integer"}, status_code=200)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse({"ok": False, "error": scrub(exc)},
                                    status_code=200)
            ctype = str(resp.headers.get("content-type") or "")
            return JSONResponse({"ok": size > 0, "size": size,
                                 "content_type": ctype[:80], "error": ""},
                                status_code=200)
        media_id = str(payload.get("media_id") or "").strip()
        if not media_id:
            return JSONResponse({"ok": False, "error": "media_id is "
                                 "required for APPEND ops"}, status_code=400)
        headers = {"Authorization":
                   f"Bearer {payload.get('access_token')}"}

        def append_chunk(client, index: int, chunk: bytes) -> dict:
            resp = client.post(
                upload_url,
                params={"command": "APPEND", "media_id": media_id,
                        "segment_index": index},
                files={"media": ("chunk", chunk,
                                 "application/octet-stream")},
                headers=headers)
            return {"segment": index,
                    "ok": 200 <= resp.status_code < 300,
                    "status": resp.status_code,
                    "text": resp.text[:500]}

        if op == "append_b64":
            try:
                chunk = base64.b64decode(str(payload.get("content_base64")
                                             or ""))
            except Exception:  # noqa: BLE001
                return JSONResponse({"ok": False, "error": "content_base64 "
                                     "is not valid base64"}, status_code=400)
            if not chunk or len(chunk) > MAX_UPLOAD_CHUNK_BYTES:
                return JSONResponse({"ok": False, "error": f"chunk must be "
                                     f"1..{MAX_UPLOAD_CHUNK_BYTES} bytes"},
                                    status_code=400)
            if httpx is None:
                return JSONResponse({"ok": False,
                                     "error": "httpx is not installed"},
                                    status_code=503)
            try:
                with httpx.Client(timeout=120.0, proxy=proxy) as client:
                    result = append_chunk(client, 0, chunk)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse({"ok": False, "error": scrub(exc)},
                                    status_code=200)
            return JSONResponse({"ok": result["ok"], "chunks": [result],
                                 "bytes": len(chunk),
                                 "error": "" if result["ok"] else
                                 f"APPEND segment 0 refused (HTTP "
                                 f"{result['status']})"}, status_code=200)
        # op == "append_url": fetch + chunked APPEND
        if httpx is None:
            return JSONResponse({"ok": False, "error": "httpx is not "
                                 "installed"}, status_code=503)
        chunks, total, seg = [], 0, 0
        try:
            with httpx.Client(timeout=30.0) as fetcher:
                with fetcher.stream("GET", media_url,
                                    follow_redirects=True) as stream:
                    buf = bytearray()
                    for piece in stream.iter_bytes():
                        buf.extend(piece)
                        total += len(piece)
                        if total > MAX_FETCH_BYTES:
                            return JSONResponse({"ok": False, "error":
                                                 f"media exceeds "
                                                 f"{MAX_FETCH_BYTES} bytes"},
                                                status_code=200)
                        while len(buf) >= FETCH_CHUNK_BYTES:
                            chunks.append(bytes(buf[:FETCH_CHUNK_BYTES]))
                            del buf[:FETCH_CHUNK_BYTES]
                    if buf:
                        chunks.append(bytes(buf))
            with httpx.Client(timeout=120.0, proxy=proxy) as client:
                for seg, chunk in enumerate(chunks):
                    result = append_chunk(client, seg, chunk)
                    chunks[seg] = result
                    if not result["ok"]:
                        return JSONResponse({"ok": False, "chunks": chunks,
                                             "bytes": total,
                                             "error": f"APPEND segment {seg} "
                                             f"refused (HTTP "
                                             f"{result['status']})"},
                                            status_code=200)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": scrub(exc),
                                 "bytes": total}, status_code=200)
        return JSONResponse({"ok": bool(chunks), "chunks": chunks,
                             "bytes": total, "error": ""}, status_code=200)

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
        description="TarelGo x-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8084)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
