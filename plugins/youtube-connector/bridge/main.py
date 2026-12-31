"""TarelGo AIA — youtube-connector bridge sidecar (local agent).

The plugin itself is stdlib-only and talks ONLY to loopback. This sidecar
runs on the machine that hosts Dolphin Anty and gives the plugin the
things the kernel cannot do:

  1. PROXY-AWARE DATA API CALLS (POST /api)
     A dolphin-mode account must reach www.googleapis.com through the
     SAME proxy its browser profile uses (IP consistency). The bridge
     resolves the profile's proxy from the Dolphin Anty local API at
     call time, performs the call with httpx(proxy=...) and returns the
     answer. The host is FIXED here — a malformed path can never aim the
     call anywhere else. Proxy passwords never leave this process.

  2. BINARY UPLOADS (POST /upload, op=video | op=thumbnail)
     The kernel transport carries text only, so video and thumbnail
     bytes are fetched and streamed HERE: a resumable videos.insert
     (init -> fetch the video bytes -> PUT) and the raw thumbnails.set
     body (official 2 MB ceiling). Binary sizes are capped by
     TARELGO_BRIDGE_MAX_VIDEO_MB (videos, default 2048) and the official
     2 MB ceiling (thumbnails).

  3. PUBSUBHUBBUB WEBHOOK DOOR (GET/POST /webhook/youtube)
     Google's PubSubHubbub verifies a subscriber with a one-time GET
     hub.challenge handshake, which the kernel's POST-only ingest door
     cannot answer. The bridge echoes the challenge ONLY when
     hub.verify_token matches TARELGO_BRIDGE_VERIFY_TOKEN and remembers
     the verified hub.topic. Every forwarded POST then carries the
     x-yt-bridge header ONLY when the delivered ATOM feed matches a
     verified topic — the trust anchor the plugin's on_ingest relies on
     (PubSubHubbub deliveries are UNSIGNED; without the header they are
     refused there, fail-closed).

  4. CDP PAGE JOBS (POST /page, optional)
     Generic DevTools-protocol jobs over the account's running Dolphin
     profile (Playwright connect_over_cdp): open a youtube.com URL,
     evaluate whitelisted-origin JS, screenshot. Origin allowlist is
     youtube.com only.

Run it (same machine as Dolphin Anty, or tunnel it to the AIA host):

    pip install -r requirements-bridge.txt
    TARELGO_BRIDGE_TOKEN=<random> \
    TARELGO_BRIDGE_VERIFY_TOKEN=<random> \
    TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/youtube-connector?key=<key> \
    TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
    python main.py serve --host 127.0.0.1 --port 8082

Environment:
    TARELGO_BRIDGE_TOKEN         shared secret required in X-Bridge-Token
                                 for /api, /upload and /page (unset = open
                                 loopback)
    TARELGO_BRIDGE_VERIFY_TOKEN  the hub.verify_token to echo (PubSubHubbub)
    TARELGO_BRIDGE_INGEST_URL    full ingest-door URL with ?key=...
    TARELGO_BRIDGE_TOPICS_FILE   optional JSON file persisting verified
                                 hub.topics across bridge restarts
                                 (default: bridge_topics.json next to
                                 this file)
    TARELGO_BRIDGE_MAX_VIDEO_MB  resumable-upload byte cap (default 2048)
    TARELGO_DOLPHIN_API_BASE     default http://127.0.0.1:3001
    TARELGO_DOLPHIN_TOKEN        Dolphin Anty API token (proxy resolution)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET

PLUGIN = "youtube-connector"
VERSION = "1.0.0"
HOST_API = "www.googleapis.com"
UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
FEED_TOPIC_BASE = "https://www.youtube.com/xml/feeds/videos.xml"
ORIGIN_ALLOWLIST = ("youtube.com", "www.youtube.com", "m.youtube.com")
MAX_RESULT_CHARS = 10_000
MAX_SCREENSHOT_BYTES = 2_000_000
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024          # official ceiling
DEFAULT_VIDEO_MB = 2048
ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_ATOM_NS = "{http://www.youtube.com/xml/schemas/2015}"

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


def handshake_answer(params: dict) -> tuple[int, str, str]:
    """PubSubHubbub GET handshake: echo hub.challenge ONLY when
    hub.mode=subscribe, the verify token matches and a hub.topic rides
    along — the topic is returned for the verified-topics store.
    Anything else gets 403."""
    mode = str(params.get("hub.mode") or "")
    token = str(params.get("hub.verify_token") or "")
    challenge = str(params.get("hub.challenge") or "")
    topic = str(params.get("hub.topic") or "").strip()
    expected = (os.environ.get("TARELGO_BRIDGE_VERIFY_TOKEN")
                or "").strip()
    if mode == "subscribe" and expected and token == expected and challenge:
        return 200, challenge, topic
    return 403, "forbidden", ""


def topics_path() -> str:
    return (os.environ.get("TARELGO_BRIDGE_TOPICS_FILE")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "bridge_topics.json")).strip()


def load_verified_topics() -> set:
    try:
        with open(topics_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return set(str(t) for t in (data or {}).get("topics") or [])
    except Exception:  # noqa: BLE001 — a missing store means "none verified"
        return set()


def save_verified_topics(topics: set) -> None:
    try:
        with open(topics_path(), "w", encoding="utf-8") as fh:
            json.dump({"topics": sorted(topics)}, fh)
    except Exception:  # noqa: BLE001 — persistence is best-effort
        pass


def topic_from_atom(body: str) -> str:
    """Derive the hub.topic of a delivered ATOM feed: the rel="self" link
    first (the canonical PubSubHubbub shape), then yt:channelId rebuilt
    into the canonical topic URL. '' when the body is unparseable."""
    try:
        root = ET.fromstring(body)
        for link in root.findall(f"{ATOM_NS}link"):
            if str(link.get("rel") or "") == "self":
                return str(link.get("href") or "").strip()
        chan = (root.findtext(f"{ATOM_NS}entry/{YT_ATOM_NS}channelId")
                or root.findtext(f"{YT_ATOM_NS}channelId") or "").strip()
        if chan:
            return f"{FEED_TOPIC_BASE}?channel_id={chan}"
    except Exception:  # noqa: BLE001 — fall through to the regex
        pass
    chan = re.search(r"<(?:[\w.-]+:)?channelId\b[^>]*>\s*([^<\s]+)\s*<",
                     body or "")
    if chan:
        return f"{FEED_TOPIC_BASE}?channel_id={chan.group(1)}"
    self_link = re.search(r'<link[^>]+rel="self"[^>]+href="([^"]+)"', body or "")
    return self_link.group(1) if self_link else ""


def origin_allowed(url: str) -> bool:
    """CDP page jobs may touch youtube.com origins only."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == o or host.endswith("." + o) for o in ORIGIN_ALLOWLIST)


def scrub(text: str) -> str:
    """Best-effort credential scrub for bridge-side error strings."""
    out = str(text)
    for name in ("TARELGO_DOLPHIN_TOKEN", "TARELGO_BRIDGE_TOKEN",
                 "TARELGO_BRIDGE_VERIFY_TOKEN"):
        tok = (os.environ.get(name) or "").strip()
        if tok:
            out = out.replace(tok, "***")
    return out[:400]


def video_byte_cap() -> int:
    try:
        return max(1, int(os.environ.get("TARELGO_BRIDGE_MAX_VIDEO_MB")
                          or DEFAULT_VIDEO_MB)) * 1024 * 1024
    except (TypeError, ValueError):
        return DEFAULT_VIDEO_MB * 1024 * 1024


def image_mime(url: str, head: bytes) -> str:
    """YouTube accepts jpeg/png/gif thumbnails; guess from the URL, then
    from the magic bytes, and default to jpeg."""
    low = str(url or "").lower().split("?")[0]
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".gif"):
        return "image/gif"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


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


def fetch_bytes(client: "httpx.Client", url: str, cap: int) -> bytes:
    """Stream-fetch binary content with a hard byte cap. Raises
    ValueError on oversize, httpx errors on network trouble."""
    total = 0
    chunks = []
    with client.stream("GET", url, follow_redirects=True, timeout=120.0) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"fetch HTTP {r.status_code} for the media URL")
        for chunk in r.iter_bytes(1024 * 512):
            total += len(chunk)
            if total > cap:
                raise ValueError(f"media exceeds the {cap} byte cap")
            chunks.append(chunk)
    return b"".join(chunks)


def video_request_shape(payload: dict) -> tuple[str, dict]:
    """Resumable init: (init_url, metadata). The API part and version are
    FIXED here — the plugin only supplies metadata."""
    part = "snippet,status"
    meta = {"snippet": {"title": str(payload.get("title") or "")[:100],
                        "description": str(payload.get("description") or "")},
            "status": {"privacyStatus":
                       str(payload.get("privacy_status") or "private")}}
    tags = payload.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    if tags:
        meta["snippet"]["tags"] = [str(t)[:100] for t in tags[:30]]
    if str(payload.get("category_id") or "").strip():
        meta["snippet"]["categoryId"] = str(payload.get("category_id"))
    meta["status"]["selfDeclaredMadeForKids"] = \
        bool(payload.get("made_for_kids"))
    return (f"{UPLOAD_BASE}/videos?uploadType=resumable&part={part}", meta)


def run_upload(payload: dict, proxy: str | None) -> dict:
    """Resumable videos.insert: init -> fetch the video bytes -> PUT.
    Returns the /api response shape ({ok, status, text, error})."""
    token = str(payload.get("access_token") or "").strip()
    if not token:
        return {"ok": False, "status": 0, "text": "",
                "error": "upload refused: no access_token in the payload"}
    init_url, meta = video_request_shape(payload)
    with httpx.Client(timeout=60.0, proxy=proxy) as client:
        init = client.post(init_url, json=meta, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/*"})
        if init.status_code >= 400:
            return {"ok": False, "status": init.status_code,
                    "text": init.text[:20_000],
                    "error": f"resumable init refused (HTTP "
                             f"{init.status_code})"}
        location = init.headers.get("Location") or init.headers.get("location")
        if not location:
            return {"ok": False, "status": init.status_code,
                    "text": init.text[:20_000],
                    "error": "resumable init answered without a Location "
                             "header"}
        try:
            blob = fetch_bytes(client, str(payload.get("video_url") or ""),
                               video_byte_cap())
        except ValueError as exc:
            return {"ok": False, "status": 0, "text": "",
                    "error": f"MEDIA_TOO_LARGE: {exc}"}
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return {"ok": False, "status": 0, "text": "",
                    "error": f"video fetch failed: {scrub(exc)}"}
        if not blob:
            return {"ok": False, "status": 0, "text": "",
                    "error": "video fetch returned zero bytes"}
        put = client.put(location, content=blob, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "video/*"})
        return {"ok": 200 <= put.status_code < 300,
                "status": put.status_code, "text": put.text[:20_000],
                "error": ""}


def run_thumbnail(payload: dict, proxy: str | None) -> dict:
    """Binary thumbnails.set: fetch the image bytes (official 2 MB
    ceiling) and POST them raw. Returns the /api response shape."""
    token = str(payload.get("access_token") or "").strip()
    video_id = str(payload.get("video_id") or "").strip()
    if not token or not video_id:
        return {"ok": False, "status": 0, "text": "",
                "error": "thumbnail refused: access_token and video_id are "
                         "required"}
    url = (f"{UPLOAD_BASE}/thumbnails/set?part=uploadedBy&"
           + urllib.parse.urlencode({"videoId": video_id}))
    with httpx.Client(timeout=60.0, proxy=proxy) as client:
        try:
            blob = fetch_bytes(client, str(payload.get("image_url") or ""),
                               THUMBNAIL_MAX_BYTES)
        except ValueError as exc:
            return {"ok": False, "status": 0, "text": "",
                    "error": f"THUMBNAIL_TOO_LARGE: {exc}"}
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return {"ok": False, "status": 0, "text": "",
                    "error": f"image fetch failed: {scrub(exc)}"}
        mime = image_mime(str(payload.get("image_url") or ""), blob[:8])
        post = client.post(url, content=blob, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": mime})
        return {"ok": 200 <= post.status_code < 300,
                "status": post.status_code, "text": post.text[:20_000],
                "error": ""}


# --------------------------------------------------------- fastapi app ---
def build_app():
    """Lazily build the FastAPI app so importing this module without
    fastapi installed stays harmless (plugin test harness)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    app = FastAPI(title="TarelGo youtube-connector bridge",
                  version=VERSION, docs_url=None, redoc_url=None)

    def guarded():
        def deco(fn):
            async def wrapper(request: Request):
                if not check_bridge_token(
                        request.headers.get("x-bridge-token")):
                    return JSONResponse({"ok": False,
                                         "code": "BRIDGE_AUTH"}, status_code=401)
                return await fn(request)
            wrapper.__name__ = fn.__name__
            return wrapper
        return deco

    @app.get("/health")
    async def health():
        return {"ok": True, "service": PLUGIN, "version": VERSION,
                "api_host": HOST_API,
                "dolphin_api_base": os.environ.get("TARELGO_DOLPHIN_API_BASE")
                or "http://127.0.0.1:3001"}

    @app.get("/webhook/youtube")
    async def handshake(request: Request):
        status, text, topic = handshake_answer(dict(request.query_params))
        if status == 200 and topic:
            topics = load_verified_topics()
            topics.add(topic)
            save_verified_topics(topics)
        return PlainTextResponse(text, status_code=status)

    @app.post("/webhook/youtube")
    async def webhook(request: Request):
        """Forward the ATOM delivery to the kernel ingest door with the
        x-yt-bridge header ONLY when the feed matches a topic this bridge
        verified (PubSubHubbub is unsigned — the header IS the trust
        anchor, never set for unverified feeds)."""
        url = (os.environ.get("TARELGO_BRIDGE_INGEST_URL") or "").strip()
        if not url:
            return JSONResponse({"ok": False,
                                 "error": "TARELGO_BRIDGE_INGEST_URL not set"},
                                status_code=503)
        body = (await request.body()).decode("utf-8", "replace")
        topic = topic_from_atom(body)
        verified = topic and topic in load_verified_topics()
        headers = {"Content-Type": "application/atom+xml"}
        if verified:
            headers["x-yt-bridge"] = "1"
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, content=body, headers=headers)
        return PlainTextResponse(resp.text, status_code=resp.status_code)

    @app.post("/api")
    @guarded()
    async def api(request: Request):
        """Proxy-aware www.googleapis.com call for dolphin-mode accounts
        (the host is fixed here; the profile supplies the proxy)."""
        payload = await request.json()
        profile_id = str(payload.get("profile_id") or "").strip()
        method = str(payload.get("method") or "GET").upper()
        if method not in ("GET", "POST"):
            return JSONResponse({"ok": False, "error": "bad method"},
                                status_code=400)
        proxy = None
        if profile_id:
            try:
                proxy = proxy_url(dolphin_profile_proxy(profile_id))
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
        path = str(payload.get("path") or "").lstrip("/")
        if not path:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "no api path", "text": ""},
                                status_code=200)
        url = f"https://{HOST_API}/{path}"
        query = payload.get("query") or {}
        if isinstance(query, dict) and query:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in query.items() if not str(k).startswith("__")})
        headers = {"Authorization": f"Bearer "
                   f"{str(payload.get('access_token') or '').strip()}"}
        json_body = payload.get("json_body")
        try:
            with httpx.Client(timeout=30.0, proxy=proxy) as client:
                if method == "POST" and json_body is not None:
                    headers["Content-Type"] = "application/json; charset=UTF-8"
                    resp = client.post(url, json=json_body, headers=headers)
                elif method == "POST":
                    headers["Content-Length"] = "0"
                    resp = client.post(url, headers=headers)
                else:
                    resp = client.get(url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — network errors are answers
            return JSONResponse({"ok": False, "status": 0,
                                 "error": scrub(exc), "text": ""},
                                status_code=200)
        return JSONResponse({"ok": 200 <= resp.status_code < 300,
                             "status": resp.status_code,
                             "text": resp.text[:20_000], "error": ""},
                            status_code=200)

    @app.post("/upload")
    @guarded()
    async def upload(request: Request):
        """Binary uploads the kernel cannot carry: op=video (resumable
        videos.insert) and op=thumbnail (raw thumbnails.set bytes)."""
        payload = await request.json()
        profile_id = str(payload.get("profile_id") or "").strip()
        op = str(payload.get("op") or "").strip()
        if op not in ("video", "thumbnail"):
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "op must be video or thumbnail",
                                 "text": ""}, status_code=200)
        proxy = None
        if profile_id:
            try:
                proxy = proxy_url(dolphin_profile_proxy(profile_id))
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
        if httpx is None:
            return JSONResponse({"ok": False, "status": 0,
                                 "error": "httpx is not installed on the "
                                          "bridge host", "text": ""},
                                status_code=200)
        result = run_upload(payload, proxy) if op == "video" \
            else run_thumbnail(payload, proxy)
        return JSONResponse(result, status_code=200)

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
                                 "run direct mode for the channel"},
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
        description="TarelGo youtube-connector bridge sidecar")
    sub = parser.add_subparsers(dest="cmd")
    srv = sub.add_parser("serve", help="run the bridge")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8082)
    args = parser.parse_args()
    if args.cmd != "serve":
        parser.print_help()
        return
    uvicorn.run(build_app(), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    serve()
