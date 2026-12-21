# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — rss-reader: feeds in, events out (Plugin API 1.3).

The pride reads the web so you don't have to: RSS 2.0 and Atom feeds
polled on a schedule, new items journaled into the fs jail and — when a
feed declares a trigger — turned into REAL reaction tasks through
ctx.tasks_submit(), the same door the admin's own Run button uses.

feeds_json secret (Fernet-encrypted, edited on the Plugins page):

    {
      "blog":  {"url": "https://example.com/feed.xml"},
      "rivals": {"url": "https://news.example.org/rss",
                 "max_per_hour": 5,
                 "trigger": {"agent_id": 3, "task_name": "News digest",
                             "tree": {"act": "log_event",
                                      "params": {"message":
                                          "{{item_title}} {{item_link}}"}}}}
    }

Per feed: url (required), optional max_per_hour (default 10 — a chatty
feed cannot flood the task cap) and optional trigger (tree + agent_id +
task_name). Placeholders inside trigger trees: {{item_title}} /
{{item_link}} / {{item_summary}} / {{item_id}} / {{feed_id}}.

One seen-store is shared by the poller and the `rss_poll` tree action:
an item surfaces in exactly ONE report — either a poller-triggered task
or a patrol-tree digest, whoever polls first. `rss_poll` with
`fresh_only: false` reads the latest items without touching the store
(the "just show me the feed" mode).

Parsing is stdlib xml.etree — no dependencies, no new daemon, no ports.
Feeds live in the Fernet-encrypted feeds_json namespace; summaries are
HTML-stripped and size-capped so a bloated feed cannot fill the jail.
"""
import html as html_mod
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

import httpx
import sqlite3

CTX = None

SUMMARY_CAP = 1200         # per-item summary cap (parse/journal)
INJECT_CAP = 4000          # {{item_summary}} cap inside trigger trees
ITEMS_PER_POLL = 20        # max NEW items per feed per poller cycle
POLL_LATEST = 30           # rss_poll: max items parsed per fetch
SEEN_KEEP = 500            # seen-rows kept per feed
DEFAULT_MAX_PER_HOUR = 10
JOURNAL_LINE_CAP = 3000
MAX_FEEDS = 50
RATE_LOCK = threading.Lock()

_stop = threading.Event()
_thread = None


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _feeds() -> dict:
    try:
        raw = CTX.secret("feeds_json") if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret == tree-driven only
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for fid, f in list(data.items())[:MAX_FEEDS]:
        if isinstance(f, dict) and str(f.get("url") or "").strip():
            out[str(fid)[:64]] = f
    return out


def _scrub(text: str) -> str:
    return str(text)[:400]


# ------------------------------------------------------------------- state
def _db():
    return CTX.data_path("state.db")


def _seen_before(feed_id: str, guid: str) -> bool:
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS seen("
                    " feed TEXT, guid TEXT, seen_at REAL,"
                    " PRIMARY KEY(feed, guid))")
        row = con.execute("SELECT 1 FROM seen WHERE feed=? AND guid=?",
                          [feed_id, guid]).fetchone()
    return row is not None


def _mark_seen(feed_id: str, guids: list[str]) -> None:
    now = time.time()
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS seen("
                    " feed TEXT, guid TEXT, seen_at REAL,"
                    " PRIMARY KEY(feed, guid))")
        con.executemany("INSERT OR IGNORE INTO seen(feed, guid, seen_at) "
                        "VALUES(?,?,?)",
                        [(feed_id, g, now) for g in guids])
        con.execute("DELETE FROM seen WHERE feed=? AND seen_at < ? "
                    "AND guid NOT IN (SELECT guid FROM seen WHERE feed=? "
                    "ORDER BY seen_at DESC LIMIT ?)",
                    [feed_id, now - 86400 * 30, feed_id, SEEN_KEEP])


def _rate_ok(feed_id: str, max_per_hour: int) -> bool:
    bucket = time.strftime("%Y%m%d%H")
    with RATE_LOCK:
        with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS rate("
                        " feed TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                        " PRIMARY KEY(feed, bucket))")
            row = con.execute("SELECT count FROM rate WHERE feed=? AND "
                              "bucket=?", [feed_id, bucket]).fetchone()
            used = int(row[0]) if row else 0
            if used >= max_per_hour:
                return False
            con.execute("INSERT INTO rate(feed, bucket, count) VALUES(?,?,1) "
                        "ON CONFLICT(feed, bucket) DO UPDATE SET "
                        "count=count+1", [feed_id, bucket])
    return True


# ------------------------------------------------------------------ parse
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _strip_html(text: str) -> str:
    if not text or "<" not in text:
        return str(text or "").strip()
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).replace("\r", "").strip()


_DTD_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.I)


def _xml_guard(data):
    """Entity-expansion gate: expansion requires a DOCTYPE/ENTITY
    declaration, and legit RSS/Atom/WeChat payloads never carry one —
    refuse the payload before it reaches the XML parser."""
    if _DTD_RE.search(data):
        raise ValueError("XML declares DOCTYPE/ENTITY — refused")


def _parse_feed(body: bytes) -> list[dict]:
    """RSS 2.0 or Atom -> normalized items. Raises ET.ParseError."""
    if len(body) > 2_000_000:
        raise ValueError("feed over the 2 MB parse cap — refused")
    _xml_guard(body)
    root = ET.fromstring(body)
    items = []
    for el in root.iter():
        tag = _local(el.tag)
        if tag not in ("item", "entry"):
            continue
        item = {"title": "", "link": "", "id": "", "summary": "", "date": ""}
        for child in el:
            ctag = _local(child.tag)
            if ctag == "title" and child.text:
                item["title"] = child.text.strip()[:300]
            elif ctag == "link":
                href = child.get("href") or ""
                rel = (child.get("rel") or "alternate").lower()
                if href and rel in ("alternate", "self") and not item["link"]:
                    item["link"] = href.strip()[:500]
                elif href and not item["link"]:
                    item["link"] = href.strip()[:500]
                elif child.text and child.text.strip():
                    item["link"] = child.text.strip()[:500]
            elif ctag in ("guid", "id") and child.text:
                item["id"] = child.text.strip()[:300]
            elif ctag in ("description", "summary", "content"):
                text = _strip_html(child.text or "")
                if text and not item["summary"]:
                    item["summary"] = text[:SUMMARY_CAP]
            elif ctag in ("pubdate", "updated", "published", "dc:date"):
                if child.text and not item["date"]:
                    item["date"] = child.text.strip()[:60]
        if not item["id"]:
            item["id"] = item["link"] or item["title"]  # hash fallback
        items.append(item)
    return items


def _fetch(url: str) -> tuple[bytes, str]:
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          headers={"User-Agent": "TarelGo-AIA rss-reader/1.0 "
                                                 "+https://tarelgo.com"}) as c:
            r = c.get(url)
        if r.status_code < 200 or r.status_code >= 300:
            return b"", f"HTTP {r.status_code}"
        return r.content[:2_000_000], ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return b"", f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- journal
def _journal(entry: dict) -> None:
    path = Path(CTX.data_path("feeds.jsonl"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


# ---------------------------------------------------------------- trigger
def _inject(tree: dict, repl: dict) -> dict:
    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, str):
            for k, v in repl.items():
                if k in node:
                    node = node.replace(k, v)
            return node
        return node
    return walk(tree)


def _maybe_trigger(feed_id: str, feed: dict, item: dict) -> bool:
    """Submit the reaction task for one new item. True = a REAL task was
    submitted; False = capped / no tree / refused (journal-only either way)."""
    trig = feed.get("trigger")
    if not isinstance(trig, dict):
        return False
    try:
        max_per_hour = max(1, min(60, int(feed.get("max_per_hour")
                                        or DEFAULT_MAX_PER_HOUR)))
    except (TypeError, ValueError):
        max_per_hour = DEFAULT_MAX_PER_HOUR
    if not _rate_ok(feed_id, max_per_hour):
        CTX.log("warn", f"feed '{feed_id}' hourly trigger cap reached "
                        f"({max_per_hour}) — item '{item['title'][:60]}' "
                        "journal-only")
        return False
    if not isinstance(trig.get("tree"), dict):
        CTX.log("info", f"feed '{feed_id}' new item (no tree): "
                        f"{item['title'][:80]}")
        return False
    tree = _inject(json.loads(json.dumps(trig["tree"])), {
        "{{item_title}}": item["title"][:300],
        "{{item_link}}": item["link"][:500],
        "{{item_summary}}": item["summary"][:INJECT_CAP],
        "{{item_id}}": item["id"][:300],
        "{{feed_id}}": feed_id,
    })
    ok, detail = CTX.tasks_submit(
        trig.get("agent_id"),
        str(trig.get("task_name") or f"Feed '{feed_id}' update"),
        tree)
    if ok:
        CTX.log("info", f"feed '{feed_id}' item '{item['title'][:60]}' "
                        f"-> {detail}")
        return True
    CTX.log("warn", f"feed '{feed_id}' trigger refused: {_scrub(detail)}")
    return False


# ----------------------------------------------------------------- poller
def _poll_feed(feed_id: str, feed: dict) -> None:
    body, err = _fetch(str(feed["url"]).strip())
    if err:
        CTX.log("warn", f"feed '{feed_id}' fetch failed: {_scrub(err)}")
        return
    try:
        items = _parse_feed(body)
    except ET.ParseError as exc:
        CTX.log("warn", f"feed '{feed_id}' is not valid XML: {exc}")
        return
    fresh = [i for i in items if not _seen_before(feed_id, i["id"])]
    if fresh:
        for item in fresh[:ITEMS_PER_POLL]:
            fired = _maybe_trigger(feed_id, feed, item)
            _journal({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "feed": feed_id,
                "title": item["title"][:200],
                "link": item["link"][:300],
                "summary": item["summary"][:600],
                "date": item["date"],
                "triggered": bool(fired),
            })
        _mark_seen(feed_id, [i["id"] for i in fresh])
        CTX.log("info", f"feed '{feed_id}': {len(fresh)} new item(s)")
    else:
        _mark_seen(feed_id, [i["id"] for i in items])  # housekeeping


def _loop() -> None:
    err_streak = 0
    while not _stop.is_set():
        try:
            interval = max(120, _interval())
            if (_cfg("poll_enabled") or "1").strip() not in ("1", "true",
                                                             "yes"):
                _stop.wait(interval)
                continue
            feeds = _feeds()
            for feed_id, feed in feeds.items():
                if _stop.is_set():
                    break
                try:
                    _poll_feed(feed_id, feed)
                except Exception as exc:  # noqa: BLE001 — one feed never
                    # kills the rest of the cycle
                    CTX.log("error", f"feed '{feed_id}' poll crashed: "
                                     f"{type(exc).__name__}: {exc}")
            err_streak = 0
            _stop.wait(interval)
        except Exception as exc:  # noqa: BLE001 — the poller never dies
            err_streak += 1
            CTX.log("error", f"rss poller cycle failed (streak {err_streak}): "
                             f"{type(exc).__name__}: {exc}")
            _stop.wait(min(30 + err_streak * 10, 300))


def _interval() -> int:
    try:
        return max(120, min(21600, int(_cfg("poll_interval_s") or 600)))
    except (TypeError, ValueError):
        return 600


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread
    CTX = ctx
    _stop = threading.Event()
    _thread = threading.Thread(target=_loop, name="aia-plugin-rss-reader",
                               daemon=True)
    _thread.start()
    ctx.log("info", "rss-reader loaded — feeds poller online "
                    f"(interval {_interval()}s), stdlib parser, no ports")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=3)
    ctx.log("info", "rss-reader unloaded — poller stopped")


# ----------------------------------------------------------------- actions
def action_rss_poll(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `rss_poll`: fetch one feed, return items -> {rss.items}.
    fresh_only (default true) reports unseen items only and marks them
    seen; false returns the latest n untouched."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(50, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    fresh_only = True
    if params.get("fresh_only") is not None:
        fresh_only = str(params["fresh_only"]).strip() not in ("0", "false",
                                                               "no")
    fid = str(params.get("feed") or "").strip()
    url = str(params.get("url") or "").strip()
    feed = {}
    if fid:
        feed = _feeds().get(fid) or {}
        url = url or str(feed.get("url") or "")
    if not url:
        return False, ("no feed: pass url= or feed=<id from feeds_json> "
                       "(fetched feeds only)")
    body, err = _fetch(url)
    if err:
        return False, f"fetch failed: {_scrub(err)}"
    try:
        items = _parse_feed(body)
    except ET.ParseError as exc:
        return False, f"feed is not valid XML: {exc}"
    key = fid or url[:64]
    if fresh_only:
        fresh = [i for i in items if not _seen_before(key, i["id"])][:n]
        _mark_seen(key, [i["id"] for i in fresh])
        items = fresh
    else:
        items = items[:n]
    lines = [f"- {i['title'][:150]}" + (f" — {i['link'][:200]}"
             if i["link"] else "")
             + (f": {i['summary'][:200]}" if i["summary"] else "")
             for i in items]
    text = (f"{len(items)} new item(s)" if fresh_only
            else f"{len(items)} latest item(s)") + \
        (":\n" + "\n".join(lines) if lines else "")
    try:
        run_ctx.setdefault("vars", {})["rss"] = {"items": items, "text": text}
    except Exception:  # noqa: BLE001
        pass
    return True, text


def action_rss_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `rss_tail`: recent poller journal rows -> {rss.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = []
    try:
        with open(Path(CTX.data_path("feeds.jsonl")), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    rows = rows[-n:]
    lines = [f"{r.get('ts')} [{r.get('feed')}] {str(r.get('title') or '')[:80]}"
             for r in rows]
    text = "\n".join(lines) or "no feed events yet"
    try:
        run_ctx.setdefault("vars", {})["rss"] = {"events": rows, "text": text}
    except Exception:  # noqa: BLE001
        pass
    return True, text
