# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — channel-relay: the cargo deck of the pride.

The reposter that turns channels into pipelines: it watches Telegram or MAX
channels, collects every new post (text, videos, photos), and relays them
into YOUR channel on the other network with captions — template captions
for the fully automatic background loop, or LLM-written captions when a
tree calls relay_repost after generate_text. The cat-video cargo route:
    telegram_public source  ->  scan t.me/s/<channel> preview
    telegram_bot   source   ->  getUpdates channel_post (bot admin) with
                                real media file_ids -> copyMessage
    max_channel    source   ->  MAX Bot API GET /messages history
Targets:
    telegram -> sendMessage / copyMessage / multipart sendVideo+sendPhoto
    max      -> POST /messages (text) and the two-step upload pipeline
                (POST /uploads?type=... -> multipart "data" -> attachment
                token) for downloaded media.

Security posture:
  - ships with the background loop OFF (relay_poll_enabled=0, fail-closed);
  - sources and targets are admin-configured registry rows (fail-closed:
    an entry without a valid target relays nothing);
  - media downloads are size-capped (relay_media_cap_mb, hard 45 MB) and
    hosts allowlisted (Telegram CDN suffixes only);
  - per-source and fleet-wide daily post caps bound the firehose;
  - every relayed item is journaled (JSONL, retention-capped) and deduped
    by (channel, post id) — a post never relays twice;
  - secrets (tg_bot_token, max_bot_token) stay in the kernel's encrypted
    secret store; nothing is logged or journaled with them.

Stdlib only (httpx comes with the kernel). Ships disabled — README.md
inside has the whole setup walk-through.
"""
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

try:  # the kernel ships httpx; plugins run in the same interpreter
    import httpx
except ImportError:  # pragma: no cover - httpx is a kernel dependency
    httpx = None

CTX = None
_STOP = threading.Event()
_WAKE = threading.Event()

UA = "TarelGo-AIA channel-relay/1.0 +https://tarelgo.com"
TG_API = "https://api.telegram.org"
TG_FILE = "https://api.telegram.org/file/bot"
MAX_API = "https://platform-api2.max.ru"
TME_BASE = "https://t.me/s/"

JOURNAL_FILE = "journal.jsonl"
JOURNAL_LINE_CAP = 2000
JOURNAL_MAX_LINES = 500
MEDIA_DIR = "media"
MEDIA_RETENTION_HOURS = 12
HARD_MEDIA_CAP_MB = 45

SOURCE_KINDS = ("telegram_bot", "telegram_public", "max_channel")
TARGET_KINDS = ("telegram", "max")
MEDIA_HOST_SUFFIXES = (".telesco.pe", ".cdn.telegram.org")
VIDEO_RE = re.compile(r"""<video[^>]+src=["']([^"']+)["']""", re.I)
PHOTO_RE = re.compile(r"url\((['\"]?)(https://[^'\")]+)\1\)", re.I)


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    _restore_state()
    threading.Thread(target=_loop, name="channel-relay-loop",
                     daemon=True).start()
    CTX.log("info", "channel-relay loaded (background loop idle until "
                    "relay_poll_enabled=1)")


def on_unload(ctx) -> None:
    _STOP.set()
    _WAKE.set()


# ------------------------------------------------------------------ config
def _cfg(key: str, default: str = "") -> str:
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 - unset config key
        return default


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(str(_cfg(key, str(default))).strip()
                                or default)))
    except (TypeError, ValueError):
        return default


def _flag(key: str) -> bool:
    return str(_cfg(key, "0")).strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------------------------- store
def _con():
    con = sqlite3.connect(str(CTX.data_path("channel-relay.db")), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS sources("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT UNIQUE NOT NULL,"
                " kind TEXT NOT NULL,"
                " channel TEXT NOT NULL,"
                " target_kind TEXT NOT NULL,"
                " target_chat TEXT NOT NULL,"
                " caption_tpl TEXT DEFAULT '',"
                " mode TEXT DEFAULT 'auto',"
                " interval_min INTEGER DEFAULT 30,"
                " max_posts_per_day INTEGER DEFAULT 20,"
                " media INTEGER DEFAULT 1,"
                " status TEXT DEFAULT 'active',"
                " last_run_ts REAL DEFAULT 0)")
    con.execute("CREATE TABLE IF NOT EXISTS seen("
                " source_id INTEGER NOT NULL,"
                " post_key TEXT NOT NULL,"
                " relayed_at REAL,"
                " PRIMARY KEY(source_id, post_key))")
    con.execute("CREATE TABLE IF NOT EXISTS cursors("
                " source_id INTEGER PRIMARY KEY,"
                " value TEXT DEFAULT '')")
    con.execute("CREATE TABLE IF NOT EXISTS stats("
                " day TEXT PRIMARY KEY, relayed INTEGER DEFAULT 0)")
    return con


def _restore_state() -> None:
    try:
        with closing(_con()) as con, con:
            pass
        _rotate_journal()
        _media_retention()
    except Exception as exc:  # noqa: BLE001 - never block load
        try:
            CTX.log("warn", f"state init: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------- journal
def _journal(entry: dict) -> None:
    try:
        path = Path(CTX.data_path(JOURNAL_FILE))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP]
                     + "\n")
        _rotate_journal()
    except Exception:  # noqa: BLE001 - journaling never breaks a relay
        pass


def _rotate_journal() -> None:
    try:
        path = Path(CTX.data_path(JOURNAL_FILE))
        if not path.exists():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > JOURNAL_MAX_LINES:
            path.write_text("\n".join(lines[-JOURNAL_MAX_LINES:]) + "\n",
                            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _media_retention() -> None:
    """Media files are transit cargo: anything older than the retention
    window is wiped (the deck never becomes a media warehouse)."""
    try:
        media = Path(CTX.data_path(MEDIA_DIR))
        if not media.exists():
            return
        horizon = time.time() - MEDIA_RETENTION_HOURS * 3600
        for item in media.iterdir():
            try:
                if item.is_file() and item.stat().st_mtime < horizon:
                    item.unlink()
            except OSError:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------- http
def _get(url: str, *, headers: dict | None = None) -> dict:
    """GET with bounded memory; returns {ok, status, text/json, error}."""
    if httpx is None:
        return {"ok": False, "status": 0, "error": "httpx unavailable"}
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          headers={"User-Agent": UA, **(headers or {})}) as c:
            r = c.get(url)
        body = r.text
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                "text": body[:20000], "json": data, "error": ""}
    except Exception as exc:  # noqa: BLE001 - network errors are results
        return {"ok": False, "status": 0, "text": "", "json": None,
                "error": f"{type(exc).__name__}: {exc}"}


def _post_json(url: str, body: dict, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    if httpx is None:
        return {"ok": False, "status": 0, "error": "httpx unavailable"}
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          headers={"User-Agent": UA, **headers}) as c:
            r = c.post(url, json=body)
        try:
            data = json.loads(r.text)
        except ValueError:
            data = None
        return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                "text": r.text[:2000], "json": data, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 0, "text": "", "json": None,
                "error": f"{type(exc).__name__}: {exc}"}


def _media_host_ok(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "cdn.telegram.org" or \
        host.endswith(MEDIA_HOST_SUFFIXES)


def _download(url: str, name: str) -> tuple[str, str]:
    """Stream-download media into the fs-jailed media dir with a hard size
    cap. Returns (path, error)."""
    if httpx is None:
        return "", "httpx unavailable"
    if not url.lower().startswith("https://") or not _media_host_ok(url):
        return "", f"media host refused: {url[:80]}"
    cap_mb = _cfg_int("relay_media_cap_mb", 25, 1, HARD_MEDIA_CAP_MB)
    cap = cap_mb * 1024 * 1024
    target = Path(CTX.data_path(f"{MEDIA_DIR}/{name}"))
    try:
        with httpx.Client(timeout=60.0, follow_redirects=True,
                          headers={"User-Agent": UA}) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code < 200 or resp.status_code >= 300:
                    return "", f"HTTP {resp.status_code}"
                total = 0
                with open(target, "wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        total += len(chunk)
                        if total > cap:
                            fh.close()
                            target.unlink(missing_ok=True)
                            return "", (f"media over the {cap_mb} MB cap "
                                        f"({total // (1024 * 1024)} MB)")
                        fh.write(chunk)
        return str(target), ""
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        return "", f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------- telegram source
def _tg_token() -> str:
    try:
        return CTX.secret("tg_bot_token") or ""
    except Exception:  # noqa: BLE001 - unset secret
        return ""


def _max_token() -> str:
    try:
        return CTX.secret("max_bot_token") or ""
    except Exception:  # noqa: BLE001 - unset secret
        return ""


def _tg_call(method: str, token: str, params: dict | None = None) -> dict:
    url = f"{TG_API}/bot{token}/{method}"
    if params:
        import urllib.parse
        url += "?" + urllib.parse.urlencode(params)
    return _get(url)


def _tg_scan_bot(source: dict) -> tuple[list, str]:
    """Drain channel_post updates for a bot-admin channel. Returns
    (posts, error); posts carry file_ids — no download needed."""
    token = _tg_token()
    if not token:
        return [], "tg_bot_token secret is not set"
    with closing(_con()) as con:
        row = con.execute("SELECT value FROM cursors WHERE source_id=?",
                          [source["id"]]).fetchone()
    offset = int(row["value"] or 0) if row else 0
    res = _tg_call("getUpdates", token, {
        "offset": offset, "timeout": 0, "limit": 50,
        "allowed_updates": '["channel_post"]'})
    if not res["ok"]:
        return [], f"getUpdates: HTTP {res['status']} {res['error']}"
    updates = ((res.get("json") or {}).get("result")) or []
    posts, max_update = [], 0
    chat = str(source["channel"]).strip()
    for upd in updates:
        max_update = max(max_update, int(upd.get("update_id") or 0))
        post = upd.get("channel_post") or {}
        if str((post.get("chat") or {}).get("id") or "") != chat.lstrip("@"):
            continue
        vid = post.get("video") or {}
        photo = (post.get("photo") or [{}])[-1] if post.get("photo") else {}
        doc = post.get("document") or {}
        file_id = vid.get("file_id") or photo.get("file_id") \
            or doc.get("file_id") or ""
        posts.append({
            "id": int(post.get("message_id") or 0),
            "post_key": f"{chat}:{post.get('message_id')}",
            "text": str(post.get("text") or post.get("caption") or ""),
            "media_file_id": file_id,
            "media_kind": "video" if vid else ("photo" if photo else
                                               ("document" if doc else "")),
            "url": "",
        })
    if max_update:
        with closing(_con()) as con, con:
            con.execute("INSERT INTO cursors(source_id, value) VALUES(?,?)"
                        " ON CONFLICT(source_id) DO UPDATE SET "
                        "value=excluded.value",
                        [source["id"], str(max_update + 1)])
    return posts, ""


_TME_TEXT_RE = re.compile(
    r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
_TME_POST_RE = re.compile(r'data-post="([^"/]+)/(\d+)"')


def _clean_html(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    import html as _html
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    return text.strip()


def _tg_scan_public(source: dict) -> tuple[list, str]:
    """Scan the public web preview of a channel (t.me/s/<name>) — no bot
    membership needed; media arrives as CDN urls (downloadable within the
    size cap). Best effort: the preview shows the recent window."""
    name = str(source["channel"]).strip().lstrip("@")
    if not re.match(r"^[A-Za-z0-9_]{3,64}$", name):
        return [], f"bad public channel name: {name!r}"
    res = _get(TME_BASE + name)
    if not res["ok"]:
        return [], f"t.me preview: HTTP {res['status']} {res['error']}"
    html = res["text"]
    posts = []
    # one message block per data-post marker; media and text live inside
    blocks = re.split(r'(?=<div class="tgme_widget_message\b)', html)
    for block in blocks:
        m = _TME_POST_RE.search(block)
        if not m:
            continue
        channel, post_id = m.group(1), int(m.group(2))
        text_m = _TME_TEXT_RE.search(block)
        text = _clean_html(text_m.group(1)) if text_m else ""
        video = VIDEO_RE.search(block)
        photo = PHOTO_RE.search(block)
        media_url = (video.group(1) if video else
                     (photo.group(2) if photo else ""))
        posts.append({
            "id": post_id,
            "post_key": f"{channel}/{post_id}",
            "text": text,
            "media_file_id": "",
            "media_kind": "video" if video else
                          ("photo" if photo and not video else ""),
            "media_url": media_url,
            "url": f"https://t.me/{channel}/{post_id}",
        })
    posts.sort(key=lambda p: p["id"])
    return posts, ""


# ------------------------------------------------------------- max source
def _max_scan(source: dict) -> tuple[list, str]:
    """Read channel history through the MAX Bot API (bot inside the chat).
    Text-only posts relay as text; attachments relay by their public url
    when one is present."""
    token = _max_token()
    if not token:
        return [], "max_bot_token secret is not set"
    res = _get(f"{MAX_API}/messages?chat_id={source['channel']}&limit=30",
               headers={"Authorization": token})
    if not res["ok"]:
        return [], f"max history: HTTP {res['status']} {res['error']}"
    messages = ((res.get("json") or {}).get("messages")
                or res.get("json") or [])
    posts = []
    for msg in messages if isinstance(messages, list) else []:
        body = msg.get("body") or {}
        mid = str(msg.get("seq") or msg.get("timestamp") or
                  body.get("mid") or "")
        if not mid:
            continue
        url = ""
        kind = ""
        for att in (body.get("attachments") or []):
            payload = att.get("payload") or {}
            url = payload.get("url") or url
            kind = att.get("type") or kind
            if url:
                break
        posts.append({
            "id": int(float(mid)) if re.match(r"^\d+(\.\d+)?$", mid) else
                  abs(hash(mid)) % 10 ** 9,
            "post_key": f"{source['channel']}:{mid}",
            "text": str(body.get("text") or ""),
            "media_file_id": "",
            "media_kind": kind if url else "",
            "media_url": url,
            "url": "",
        })
    posts.reverse()  # oldest first
    return posts, ""


# ------------------------------------------------------------- publishing
def _tpl_fill(tpl: str, post: dict, source: dict) -> str:
    tpl = tpl or "From {channel}: {text}\n{url}"
    out = tpl.replace("{channel}", str(source["channel"]).lstrip("@"))
    out = out.replace("{text}", (post.get("text") or "").strip())
    out = out.replace("{url}", post.get("url") or "")
    out = out.replace("{title}", (post.get("text") or "").strip()[:80])
    return out.strip()[:3800]


def _tg_send_text(token: str, chat: str, text: str) -> tuple[bool, str]:
    import urllib.parse
    res = _get(f"{TG_API}/bot{token}/sendMessage?" +
               urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}))
    if not res["ok"]:
        detail = ((res.get("json") or {}).get("description") or
                  res["error"] or f"HTTP {res['status']}")
        return False, f"sendMessage: {detail}"
    return True, "sent"


def _tg_copy(token: str, from_chat: str, message_id: int, chat: str,
             caption: str) -> tuple[bool, str]:
    import urllib.parse
    params = {"chat_id": chat, "from_chat_id": from_chat,
              "message_id": message_id}
    if caption:
        params["caption"] = caption[:1000]
    res = _get(f"{TG_API}/bot{token}/copyMessage?" +
               urllib.parse.urlencode(params))
    if not res["ok"]:
        detail = ((res.get("json") or {}).get("description") or
                  res["error"] or f"HTTP {res['status']}")
        return False, f"copyMessage: {detail}"
    return True, "copied with media"


def _tg_send_media(token: str, chat: str, kind: str, path: str,
                   caption: str) -> tuple[bool, str]:
    """Multipart upload of downloaded media through the Bot API."""
    if httpx is None:
        return False, "httpx unavailable"
    method = "sendVideo" if kind == "video" else (
        "sendPhoto" if kind == "photo" else "sendDocument")
    mime = {"video": "video/mp4", "photo": "image/jpeg"}.get(kind,
                                                             "application/octet-stream")
    field = {"video": "video", "photo": "photo"}.get(kind, "document")
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        files = {field: (Path(path).name, data, mime)}
        with httpx.Client(timeout=90.0, follow_redirects=True,
                          headers={"User-Agent": UA}) as client:
            r = client.post(f"{TG_API}/bot{token}/{method}",
                            data={"chat_id": chat, "caption": caption[:1000]},
                            files=files)
        try:
            data_json = json.loads(r.text)
        except ValueError:
            data_json = {}
        if r.status_code < 200 or r.status_code >= 300:
            return False, (f"{method}: "
                           f"{data_json.get('description') or r.status_code}")
        return True, f"sent media ({len(data) // 1024} KB)"
    except Exception as exc:  # noqa: BLE001
        return False, f"{method}: {type(exc).__name__}: {exc}"


def _max_upload(token: str, kind: str, path: str) -> tuple[str, str]:
    """Two-step MAX upload: POST /uploads?type=... -> upload url, then the
    bytes as multipart 'data'. Returns (token, error)."""
    if httpx is None:
        return "", "httpx unavailable"
    att_type = "video" if kind == "video" else (
        "image" if kind == "photo" else "file")
    mime = {"video": "video/mp4", "photo": "image/jpeg"}.get(kind,
                                                             "application/octet-stream")
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True,
                          headers={"User-Agent": UA,
                                   "Authorization": token}) as client:
            r = client.post(f"{MAX_API}/uploads?type={att_type}")
            if r.status_code < 200 or r.status_code >= 300:
                return "", f"uploads: HTTP {r.status_code} {r.text[:120]}"
            try:
                url = (json.loads(r.text) or {}).get("url") or ""
            except ValueError:
                return "", f"uploads: unexpected body {r.text[:120]}"
            if not url:
                return "", "uploads: no url in response"
            with open(path, "rb") as fh:
                up = client.post(url, files={
                    "data": (Path(path).name, fh.read(), mime)})
        if up.status_code < 200 or up.status_code >= 300:
            return "", f"upload data: HTTP {up.status_code} {up.text[:120]}"
        try:
            tok = (json.loads(up.text) or {}).get("token") or ""
        except ValueError:
            return "", f"upload data: unexpected body {up.text[:120]}"
        if not tok:
            return "", "upload data: no token in response"
        return tok, ""
    except Exception as exc:  # noqa: BLE001
        return "", f"upload: {type(exc).__name__}: {exc}"


def _max_send(token: str, chat: str, text: str, attachment: dict | None
              ) -> tuple[bool, str]:
    body: dict = {"text": text[:4000]}
    if attachment:
        body["attachments"] = [attachment]
    res = _post_json(f"{MAX_API}/messages?chat_id={chat}", body, token=token)
    if not res["ok"] and "attachment.not.ready" in (res.get("text") or ""):
        time.sleep(2.0)  # MAX processes uploads asynchronously
        res = _post_json(f"{MAX_API}/messages?chat_id={chat}", body,
                         token=token)
    if not res["ok"]:
        detail = (res.get("json") or {}).get("message") or \
                 res["error"] or f"HTTP {res['status']}"
        return False, f"max send: {detail}"
    return True, "sent"


# --------------------------------------------------------------- core loop
def _new_posts(source: dict) -> tuple[list, str]:
    posts, err = ({"telegram_bot": _tg_scan_bot,
                   "telegram_public": _tg_scan_public,
                   "max_channel": _max_scan}[source["kind"]])(source)
    if err:
        return [], err
    with closing(_con()) as con:
        fresh = []
        for post in posts:
            seen = con.execute("SELECT 1 FROM seen WHERE source_id=? AND "
                               "post_key=?", [source["id"],
                                              post["post_key"]]).fetchone()
            if not seen:
                fresh.append(post)
    return fresh, ""


def _relay_one(source: dict, post: dict, caption: str) -> tuple[bool, str]:
    """Deliver one post to the entry's target. Media routes depend on what
    the scan produced (file_id, CDN url) and the entry's media switch."""
    media_on = int(source["media"] or 0) == 1 and _flag("relay_media")
    target = str(source["target_chat"]).strip()
    if source["target_kind"] == "telegram":
        token = _tg_token()
        if not token:
            return False, "tg_bot_token secret is not set"
        if media_on and post.get("media_file_id"):
            # source chat id for copyMessage lives in the post key
            from_chat = str(post["post_key"]).rsplit(":", 1)[0]
            return _tg_copy(token, from_chat, int(post["id"]), target,
                            caption)
        path = ""
        if media_on and post.get("media_url"):
            safe = re.sub(r"[^a-z0-9_.-]", "_",
                          f"{source['id']}_{post['id']}")[:60]
            path, err = _download(post["media_url"], safe)
            if err:
                CTX.log("warn", f"media download: {err}")
        if media_on and path:
            ok, detail = _tg_send_media(token, target,
                                        post.get("media_kind") or "document",
                                        path, caption)
            Path(path).unlink(missing_ok=True)
            return ok, detail
        text = caption or (post.get("text") or "").strip()
        if post.get("url") and post.get("url") not in text:
            text = f"{text}\n{post['url']}".strip()
        return _tg_send_text(token, target, text)
    # ---- MAX target ----
    token = _max_token()
    if not token:
        return False, "max_bot_token secret is not set"
    path = ""
    if media_on and post.get("media_url"):
        safe = re.sub(r"[^a-z0-9_.-]", "_",
                      f"{source['id']}_{post['id']}")[:60]
        path, err = _download(post["media_url"], safe)
        if err:
            CTX.log("warn", f"media download: {err}")
    if media_on and path:
        tok, err = _max_upload(token, post.get("media_kind") or "file", path)
        Path(path).unlink(missing_ok=True)
        if err:
            CTX.log("warn", f"max upload: {err}")
        else:
            att = {"type": "video" if (post.get("media_kind") == "video")
                   else ("image" if post.get("media_kind") == "photo"
                         else "file"),
                   "payload": {"token": tok}}
            return _max_send(token, target, caption, att)
    text = caption or (post.get("text") or "").strip()
    if post.get("url"):
        text = f"{text}\n{post['url']}".strip()
    return _max_send(token, target, text, None)


def _relay_cycle(source: dict, caption_override: str = "",
                 limit: int | None = None) -> tuple[int, str]:
    """Scan + relay + bookkeep for one source. Returns (relayed, error)."""
    posts, err = _new_posts(source)
    if err:
        return 0, err
    if not posts:
        with closing(_con()) as con, con:
            con.execute("UPDATE sources SET last_run_ts=? WHERE id=?",
                        [time.time(), source["id"]])
        return 0, ""
    today = time.strftime("%Y-%m-%d")
    with closing(_con()) as con:
        fleet = con.execute("SELECT relayed FROM stats WHERE day=?",
                            [today]).fetchone()
        fleet_today = int(fleet["relayed"] or 0) if fleet else 0
    fleet_cap = _cfg_int("relay_max_posts_per_day", 60, 1, 500)
    source_cap = int(source["max_posts_per_day"] or 20)
    room = max(0, min(fleet_cap - fleet_today, source_cap))
    if limit is not None:
        room = max(0, min(room, int(limit)))
    relayed = 0
    errors = []
    for post in posts:
        if relayed >= room:
            break
        caption = caption_override or _tpl_fill(source["caption_tpl"], post,
                                                source)
        ok, detail = _relay_one(source, post, caption)
        with closing(_con()) as con, con:
            if ok:
                con.execute("INSERT OR IGNORE INTO seen(source_id, post_key,"
                            " relayed_at) VALUES(?,?,?)",
                            [source["id"], post["post_key"], time.time()])
                con.execute("INSERT INTO stats(day, relayed) VALUES(?,1)"
                            " ON CONFLICT(day) DO UPDATE SET "
                            "relayed=relayed+1", [today])
            else:
                # a failed post is retried next cycle: not marked seen
                pass
        if ok:
            relayed += 1
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "source": source["name"], "post": post["post_key"],
                      "event": "relayed", "detail": detail[:150]})
        else:
            errors.append(detail)
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "source": source["name"], "post": post["post_key"],
                      "event": "error", "detail": detail[:150]})
    with closing(_con()) as con, con:
        con.execute("UPDATE sources SET last_run_ts=? WHERE id=?",
                    [time.time(), source["id"]])
    if errors and relayed == 0:
        return 0, errors[0]
    return relayed, ""


def _get_source(name: str):
    with closing(_con()) as con:
        row = con.execute("SELECT * FROM sources WHERE name=?",
                          [name.strip()]).fetchone()
    return dict(row) if row else None


def _loop() -> None:
    """The conveyor: every tick, run due auto-mode sources."""
    while not _STOP.is_set():
        _WAKE.wait(timeout=max(30, _cfg_int("relay_poll_tick_s", 60, 30,
                                            3600)))
        _WAKE.clear()
        if _STOP.is_set():
            return
        try:
            if not _flag("relay_poll_enabled"):
                continue
            with closing(_con()) as con:
                rows = con.execute(
                    "SELECT * FROM sources WHERE status='active' AND "
                    "mode='auto'").fetchall()
            now = time.time()
            for row in rows:
                if now - (row["last_run_ts"] or 0) < \
                        max(5, int(row["interval_min"] or 30)) * 60:
                    continue
                relayed, err = _relay_cycle(dict(row))
                if err:
                    CTX.log("warn", f"relay '{row['name']}': {err}")
                elif relayed:
                    CTX.log("info", f"relay '{row['name']}': {relayed} "
                                    f"post(s) delivered")
            _media_retention()
        except Exception as exc:  # noqa: BLE001 - the belt never jams
            try:
                CTX.log("warn", f"relay tick: {type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass


# ----------------------------------------------------------------- actions
def action_relay_source(params: dict, run_ctx: dict) -> tuple:
    """The cargo manifest: op=list | add | set | remove.
    add needs: name, kind (telegram_bot | telegram_public | max_channel),
    channel, target_kind (telegram | max), target_chat; optional
    caption_tpl ({channel} {text} {url} {title}), mode (auto|manual),
    interval_min, max_posts_per_day, media (1/0)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    op = str(params.get("op") or "list").strip().lower()
    name = str(params.get("name") or "").strip()
    try:
        with closing(_con()) as con, con:
            if op == "list":
                rows = con.execute("SELECT * FROM sources ORDER BY name"
                                   ).fetchall()
                sources = [dict(r) for r in rows]
                text = "\n".join(
                    f"- {r['name']} [{r['status']}] {r['kind']} "
                    f"{str(r['channel']).lstrip('@')} -> {r['target_kind']} "
                    f"{r['target_chat']} | {r['mode']} every "
                    f"{r['interval_min']}min, media {'on' if r['media'] else 'off'}"
                    for r in rows) or "(no sources — relay_source add one)"
                run_ctx.setdefault("vars", {})["relay"] = {
                    "sources": sources, "text": text}
                return True, f"{len(sources)} source(s)"
            if not name or not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", name):
                return False, "name must match [a-z0-9][a-z0-9_-]{1,63}"
            if op == "remove":
                cur = con.execute("DELETE FROM sources WHERE name=?",
                                  [name])
                if cur.rowcount == 0:
                    return False, f"source '{name}' not found"
                return True, f"source '{name}' removed"
            if op in ("add", "set"):
                if op == "add":
                    kind = str(params.get("kind") or "").strip().lower()
                    channel = str(params.get("channel") or "").strip()
                    target_kind = str(params.get("target_kind") or ""
                                      ).strip().lower()
                    target_chat = str(params.get("target_chat") or "").strip()
                    if kind not in SOURCE_KINDS:
                        return False, ("kind must be one of: "
                                       + ", ".join(SOURCE_KINDS))
                    if target_kind not in TARGET_KINDS:
                        return False, ("target_kind must be one of: "
                                       + ", ".join(TARGET_KINDS))
                    if not channel or not target_chat:
                        return False, "channel and target_chat are required"
                    if kind == "telegram_bot" and not \
                            re.match(r"^-?\d+$", channel):
                        return False, ("telegram_bot channels are numeric "
                                       "chat ids (-100...): the bot sees "
                                       "them in channel_post updates")
                    if target_kind == "max" and not \
                            re.match(r"^-?\d+$", target_chat):
                        return False, "MAX target_chat must be numeric"
                    caption_tpl = str(params.get("caption_tpl") or "").strip()
                    mode = str(params.get("mode") or "auto").strip().lower()
                    if mode not in ("auto", "manual"):
                        return False, "mode must be auto or manual"
                    try:
                        interval = max(5, min(1440,
                                              int(params.get("interval_min")
                                                  or 30)))
                    except (TypeError, ValueError):
                        interval = 30
                    try:
                        per_day = max(1, min(100,
                                             int(params.get(
                                                 "max_posts_per_day") or 20)))
                    except (TypeError, ValueError):
                        per_day = 20
                    media = 0 if str(params.get("media") or "").strip() \
                        .lower() in ("0", "false", "no", "off") else 1
                    con.execute(
                        "INSERT INTO sources(name, kind, channel,"
                        " target_kind, target_chat, caption_tpl, mode,"
                        " interval_min, max_posts_per_day, media, status)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,'active')"
                        " ON CONFLICT(name) DO UPDATE SET kind=excluded.kind,"
                        " channel=excluded.channel, target_kind=excluded."
                        "target_kind, target_chat=excluded.target_chat,"
                        " caption_tpl=excluded.caption_tpl, mode=excluded."
                        "mode, interval_min=excluded.interval_min,"
                        " max_posts_per_day=excluded.max_posts_per_day,"
                        " media=excluded.media, status='active'",
                        [name, kind, channel, target_kind, target_chat,
                         caption_tpl[:500], mode, interval, per_day, media])
                    return True, (f"source '{name}' saved: {kind} "
                                  f"{channel} -> {target_kind} "
                                  f"{target_chat} ({mode})")
                # op == "set": narrow updates of an existing entry
                row = con.execute("SELECT id FROM sources WHERE name=?",
                                  [name]).fetchone()
                if not row:
                    return False, f"source '{name}' not found"
                updates, values = [], []
                for key, cast in (("caption_tpl", str), ("mode", str),
                                  ("status", str), ("target_chat", str),
                                  ("channel", str)):
                    if key in params:
                        updates.append(f"{key}=?")
                        values.append(str(params[key])[:500])
                for key in ("interval_min", "max_posts_per_day", "media"):
                    if key in params:
                        updates.append(f"{key}=?")
                        values.append(int(params[key]))
                if not updates:
                    return False, ("set needs at least one of: caption_tpl, "
                                   "mode, status, interval_min, "
                                   "max_posts_per_day, media, channel, "
                                   "target_chat")
                if "status" in params and str(params["status"]) not in \
                        ("active", "paused"):
                    return False, "status must be active or paused"
                if "mode" in params and str(params["mode"]) not in \
                        ("auto", "manual"):
                    return False, "mode must be auto or manual"
                values.append(name)
                con.execute(f"UPDATE sources SET {', '.join(updates)} "
                            f"WHERE name=?", values)
                return True, f"source '{name}' updated"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return False, "op must be list | add | set | remove"


def action_relay_scan(params: dict, run_ctx: dict) -> tuple:
    """Scan one source now without relaying (params: source=<name>,
    limit?) -> {relay.posts} + {relay.text}. The read half for LLM caption
    trees: feed {relay.text} to generate_text, then relay_repost with the
    drafted caption."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("source") or "").strip()
    if not name:
        return False, "source=<name> is required"
    row = _get_source(name)
    if not row:
        return False, f"source '{name}' not found (relay_source list)"
    posts, err = _new_posts(row)
    if err:
        return False, f"scan failed: {err}"
    try:
        limit = max(1, min(50, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    posts = posts[-limit:]
    numbered = "\n".join(
        f"{i}. [{p['post_key']}] {(p['text'] or '(media only)')[:200]}"
        f"{' | media: ' + p['media_kind'] if p['media_kind'] else ''}"
        for i, p in enumerate(posts, 1)) or "(nothing new)"
    run_ctx.setdefault("vars", {})["relay"] = {
        "posts": posts, "text": numbered,
        "count": len(posts), "source": name}
    return True, f"scan '{name}': {len(posts)} new post(s)"


def action_relay_repost(params: dict, run_ctx: dict) -> tuple:
    """Relay new posts of one source to its target NOW (params:
    source=<name>, caption?, limit?, dry_run=1). caption overrides the
    entry template for THIS run — pass {llm_output} to publish an LLM
    caption drafted from relay_scan. dry_run=1 scans and reports without
    delivering."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("source") or "").strip()
    if not name:
        return False, "source=<name> is required"
    row = _get_source(name)
    if not row:
        return False, f"source '{name}' not found (relay_source list)"
    if str(row["status"]) != "active":
        return False, f"source '{name}' is {row['status']} — relay_source " \
                      f"set status=active first"
    if str(params.get("dry_run") or "").strip().lower() in ("1", "true"):
        posts, err = _new_posts(row)
        if err:
            return False, f"scan failed: {err}"
        return True, (f"dry run '{name}': {len(posts)} post(s) would relay "
                      f"-> {row['target_kind']} {row['target_chat']}")
    try:
        limit = max(1, min(50, int(params.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    relayed, err = _relay_cycle(row, str(params.get("caption") or "").strip(),
                                limit)
    if err and relayed == 0:
        return False, f"repost failed: {err}"
    return True, (f"relay '{name}': {relayed} post(s) delivered to "
                  f"{row['target_kind']} {row['target_chat']}"
                  + (f" (last error: {err})" if err else ""))


def action_relay_run(params: dict, run_ctx: dict) -> tuple:
    """One conveyor cycle over ALL active auto sources (what the
    background loop does per tick) — callable from trees for manual
    sweeps."""
    if CTX is None:
        return False, "plugin context is not initialized"
    with closing(_con()) as con:
        rows = con.execute("SELECT * FROM sources WHERE status='active' AND"
                           " mode='auto'").fetchall()
    total, failures = 0, []
    for row in rows:
        relayed, err = _relay_cycle(dict(row))
        total += relayed
        if err:
            failures.append(f"{row['name']}: {err}")
    text = f"conveyor: {total} post(s) over {len(rows)} source(s)"
    if failures:
        text += " | " + "; ".join(failures[:3])
    return True, text


def action_relay_status(params: dict, run_ctx: dict) -> tuple:
    """Counters and the flight log: active sources, relayed today vs the
    fleet cap, recent journal rows -> {relay.status} + {relay.text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    today = time.strftime("%Y-%m-%d")
    try:
        with closing(_con()) as con:
            active = con.execute("SELECT COUNT(*) c FROM sources WHERE "
                                 "status='active'").fetchone()["c"]
            total = con.execute("SELECT COUNT(*) c FROM sources"
                                ).fetchone()["c"]
            fleet = con.execute("SELECT relayed FROM stats WHERE day=?",
                                [today]).fetchone()
        cap = _cfg_int("relay_max_posts_per_day", 60, 1, 500)
        relayed_today = int((fleet or {"relayed": 0})["relayed"] or 0)
        journal = []
        try:
            path = Path(CTX.data_path(JOURNAL_FILE))
            if path.exists():
                for line in path.read_text(encoding="utf-8"
                                           ).splitlines()[-10:]:
                    try:
                        journal.append(json.loads(line))
                    except ValueError:
                        pass
        except Exception:  # noqa: BLE001
            pass
        text = (f"sources {active}/{total} active | relayed today "
                f"{relayed_today}/{cap} | loop "
                f"{'ON' if _flag('relay_poll_enabled') else 'OFF'}")
        run_ctx.setdefault("vars", {})["relay"] = {
            "status": {"sources_active": int(active),
                       "sources_total": int(total),
                       "relayed_today": relayed_today,
                       "fleet_cap": cap, "journal": journal},
            "text": text}
        return True, text
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
