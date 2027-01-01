# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — page-watch: who moved my page (Plugin API 1.3).

Diff monitoring without a single new dependency: the poller fetches the
pages the admin declared in `pages_json`, strips the HTML with the stdlib
HTMLParser, hashes the normalized text (SHA-256) and compares it with the
stored hash. First check = baseline (recorded, NOT an alert — a new page
is not a change). A changed hash = a journaled event, a warn in the bell
and — when the page declares a trigger — a REAL reaction task through
ctx.tasks_submit().

pages_json secret (Fernet-encrypted, edited on the Plugins page):

    {
      "docs":  {"url": "https://docs.example.com/changelog"},
      "price": {"url": "https://shop.example.com/pricing",
                "interval_min": 15,
                "trigger": {"agent_id": 2, "task_name": "Pricing changed",
                            "tree": {"act": "notify_send",
                                     "params": {"title": "Pricing!",
                                                "text": "{{page_url}} changed:\n{{page_text}}"}}}}
    }

Per page: url (required), interval_min (optional, default
`default_interval_min` config, floor 5) and optional trigger (agent_id +
task_name + tree). Placeholders: {{page_id}} / {{page_url}} /
{{page_title}} / {{page_text}} (excerpt cap) / {{page_hash}}.

The `page_check` tree action runs the same fetch-compare-store core on
demand (patrol trees) but NEVER fires triggers — the tree itself is the
reaction. The `page_tail` action reads the journal back for digests.

Transport: own httpx connections to the declared URLs only (runtime-
configured targets, the net-doctor trust model). Text is normalized
(whitespace collapsed) before hashing, so a CDN's whitespace jitter does
not create phantom alerts; everything is size-capped for a 2 GB VPS.
"""
import hashlib
import json
import re
import threading
import time
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

import httpx
import sqlite3

CTX = None

TEXT_CAP_DEFAULT = 4000    # stored/injected excerpt cap (config text_cap)
HASH_TEXT_CAP = 65_536     # normalized text hashed up to this size
FETCH_CAP = 3_000_000      # response body cap
TITLE_CAP = 200
EXCERPT_JOURNAL_CAP = 1200
INJECT_CAP = 4000
JOURNAL_LINE_CAP = 3000
MAX_PAGES = 50
MIN_INTERVAL_MIN = 5
DEFAULT_INTERVAL_MIN = 30

_stop = threading.Event()
_thread = None


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_cfg(key) or default)))
    except (TypeError, ValueError):
        return default


def _pages() -> dict:
    try:
        raw = CTX.secret("pages_json") if CTX else ""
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
    for pid, p in list(data.items())[:MAX_PAGES]:
        if isinstance(p, dict) and str(p.get("url") or "").strip():
            out[str(pid)[:64]] = p
    return out


def _scrub(text: str) -> str:
    return str(text)[:400]


def _text_cap() -> int:
    return _cfg_int("text_cap", TEXT_CAP_DEFAULT, 200, 20_000)


# --------------------------------------------------------------- text work
class _TextExtractor(HTMLParser):
    """Collect visible text + the <title>; skip script/style bodies."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("script", "style"):
            self.skip += 1
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style") and self.skip:
            self.skip -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip and data.strip():
            self.parts.append(data.strip())


def _extract_text(body: bytes) -> tuple[str, str]:
    """(normalized text, title). Whitespace collapsed — a CDN's formatting
    jitter must not become a phantom alert."""
    raw = body.decode("utf-8", errors="replace")
    ex = _TextExtractor()
    try:
        ex.feed(raw)
    except Exception:  # noqa: BLE001 — broken markup still yields text
        pass
    text = " ".join(ex.parts)
    text = re.sub(r"\s+", " ", text).strip()[:HASH_TEXT_CAP]
    return text, ex.title.strip()[:TITLE_CAP]


# ------------------------------------------------------------------- state
def _db():
    return CTX.data_path("state.db")


def _get_state(page_id: str) -> dict | None:
    with closing(sqlite3.connect(_db(), timeout=15)) as con:
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE IF NOT EXISTS pages("
                    " page_id TEXT PRIMARY KEY, url TEXT, hash TEXT,"
                    " title TEXT, excerpt TEXT, checked_at REAL,"
                    " changed_at REAL)")
        row = con.execute("SELECT * FROM pages WHERE page_id=?",
                          [page_id]).fetchone()
    return dict(row) if row else None


def _set_state(page_id: str, url: str, hash_, title: str, excerpt: str,
               now: float, changed_at: float | None) -> None:
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS pages("
                    " page_id TEXT PRIMARY KEY, url TEXT, hash TEXT,"
                    " title TEXT, excerpt TEXT, checked_at REAL,"
                    " changed_at REAL)")
        con.execute("INSERT INTO pages(page_id, url, hash, title, excerpt,"
                    " checked_at, changed_at) VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(page_id) DO UPDATE SET url=excluded.url,"
                    " hash=excluded.hash, title=excluded.title,"
                    " excerpt=excluded.excerpt, checked_at=excluded.checked_at,"
                    " changed_at=COALESCE(excluded.changed_at, pages.changed_at)",
                    [page_id, url, hash_, title, excerpt, now, changed_at])


# ---------------------------------------------------------------- journal
def _journal(entry: dict) -> None:
    path = Path(CTX.data_path("pages.jsonl"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


# ------------------------------------------------------------------- core
def _fetch(url: str) -> tuple[bytes, str]:
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          headers={"User-Agent": "TarelGo-AIA page-watch/1.0 "
                                                 "+https://tarelgo.com"}) as c:
            r = c.get(url)
        if r.status_code < 200 or r.status_code >= 300:
            return b"", f"HTTP {r.status_code}"
        return r.content[:FETCH_CAP], ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return b"", f"{type(exc).__name__}: {exc}"


def _check_page(page_id: str, url: str) -> dict:
    """Fetch + extract + hash + compare + store. Returns the result dict;
    raises nothing (errors are results)."""
    body, err = _fetch(url)
    now = time.time()
    if err:
        return {"ok": False, "error": _scrub(err), "page": page_id, "url": url}
    text, title = _extract_text(body)
    hash_ = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cap = _text_cap()
    prev = _get_state(page_id)
    first = prev is None
    changed = (not first) and prev["url"] == url and prev["hash"] != hash_
    moved = (not first) and prev["url"] != url  # url changed -> new baseline
    _set_state(page_id, url, hash_, title, text[:cap], now,
               now if (changed or moved) else None)
    return {
        "ok": True, "page": page_id, "url": url, "title": title,
        "hash": hash_, "text": text[:cap], "changed": changed,
        "first": first, "url_moved": moved,
        "old_hash": (prev or {}).get("hash") or "",
    }


# ---------------------------------------------------------------- trigger
def _maybe_trigger(page_id: str, page: dict, res: dict) -> None:
    trig = page.get("trigger")
    if not isinstance(trig, dict):
        return
    if not isinstance(trig.get("tree"), dict):
        CTX.log("info", f"page '{page_id}' changed (no tree): {res['url']}")
        return
    tree = json.loads(json.dumps(trig["tree"]))
    repl = {
        "{{page_id}}": page_id,
        "{{page_url}}": res["url"][:500],
        "{{page_title}}": res["title"][:TITLE_CAP],
        "{{page_text}}": res["text"][:INJECT_CAP],
        "{{page_hash}}": res["hash"],
    }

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

    ok, detail = CTX.tasks_submit(
        trig.get("agent_id"),
        str(trig.get("task_name") or f"Page '{page_id}' changed"),
        walk(tree))
    if ok:
        CTX.log("info", f"page '{page_id}' changed -> {detail}")
    else:
        CTX.log("warn", f"page '{page_id}' trigger refused: {_scrub(detail)}")


def _poll_page(page_id: str, page: dict) -> None:
    res = _check_page(page_id, str(page["url"]).strip())
    if not res["ok"]:
        CTX.log("warn", f"page '{page_id}' fetch failed: {res['error']}")
        return
    if res["first"]:
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "page": page_id, "url": res["url"][:300],
                  "title": res["title"], "event": "baseline",
                  "hash": res["hash"], "excerpt": res["text"]
                  [:EXCERPT_JOURNAL_CAP]})
        CTX.log("info", f"page '{page_id}' baseline recorded "
                        f"({len(res['text'])} chars)")
        return
    if res["url_moved"]:
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "page": page_id, "url": res["url"][:300],
                  "title": res["title"], "event": "url-changed",
                  "hash": res["hash"], "excerpt": res["text"]
                  [:EXCERPT_JOURNAL_CAP]})
        return
    if res["changed"]:
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "page": page_id, "url": res["url"][:300],
                  "title": res["title"], "event": "changed",
                  "hash": res["hash"], "excerpt": res["text"]
                  [:EXCERPT_JOURNAL_CAP]})
        CTX.log("warn", f"page '{page_id}' CHANGED: {res['url']}")
        _maybe_trigger(page_id, page, res)


# ----------------------------------------------------------------- poller
def _interval_min(page: dict) -> int:
    try:
        return max(MIN_INTERVAL_MIN, int(page.get("interval_min")
                                         or _cfg_int("default_interval_min",
                                                     DEFAULT_INTERVAL_MIN,
                                                     MIN_INTERVAL_MIN, 1440)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MIN


def _loop() -> None:
    err_streak = 0
    while not _stop.is_set():
        try:
            tick = _cfg_int("poll_tick_s", 60, 30, 3600)
            if (_cfg("poll_enabled") or "1").strip() not in ("1", "true",
                                                             "yes"):
                _stop.wait(tick)
                continue
            pages = _pages()
            now = time.time()
            for page_id, page in pages.items():
                if _stop.is_set():
                    break
                state = _get_state(page_id)
                interval = _interval_min(page) * 60
                if state and now - float(state.get("checked_at") or 0) < \
                        interval:
                    continue  # not due yet
                try:
                    _poll_page(page_id, page)
                except Exception as exc:  # noqa: BLE001 — one page never
                    # kills the sweep
                    CTX.log("error", f"page '{page_id}' poll crashed: "
                                     f"{type(exc).__name__}: {exc}")
            err_streak = 0
            _stop.wait(tick)
        except Exception as exc:  # noqa: BLE001 — the poller never dies
            err_streak += 1
            CTX.log("error", f"page-watch poller failed (streak {err_streak}): "
                             f"{type(exc).__name__}: {exc}")
            _stop.wait(min(30 + err_streak * 10, 300))


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread
    CTX = ctx
    _stop = threading.Event()
    _thread = threading.Thread(target=_loop, name="aia-plugin-page-watch",
                               daemon=True)
    _thread.start()
    ctx.log("info", "page-watch loaded — diff poller online (tick "
                    f"{_cfg_int('poll_tick_s', 60, 30, 3600)}s), stdlib "
                    "parser, no ports")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=3)
    ctx.log("info", "page-watch unloaded — poller stopped")


# ----------------------------------------------------------------- actions
def action_page_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `page_check`: fetch + diff one page now -> {page.*}.
    Marks the stored hash (a manual check IS a baseline move) but never
    fires triggers — the calling tree is the reaction."""
    if CTX is None:
        return False, "plugin context is not initialized"
    pid = str(params.get("page") or "").strip()
    url = str(params.get("url") or "").strip()
    page = {}
    if pid:
        page = _pages().get(pid) or {}
        url = url or str(page.get("url") or "")
    if not url:
        return False, ("no page: pass url= or page=<id from pages_json> "
                       "(configured pages only)")
    res = _check_page(pid or url[:64], url)
    if not res["ok"]:
        return False, f"fetch failed: {res['error']}"
    if res["first"]:
        verdict = "baseline recorded (first check)"
    elif res["url_moved"]:
        verdict = "url changed -> new baseline"
    elif res["changed"]:
        verdict = "CHANGED"
    else:
        verdict = "unchanged"
    text = f"{res['url'][:200]} — {verdict}"
    if res["title"]:
        text += f" [{res['title'][:100]}]"
    try:
        run_ctx.setdefault("vars", {})["page"] = dict(
            res, verdict=verdict)
        run_ctx["vars"]["page"]["text"] = res["text"]
    except Exception:  # noqa: BLE001
        pass
    return True, text


def action_page_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `page_tail`: recent watch journal rows -> {page.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = []
    try:
        with open(Path(CTX.data_path("pages.jsonl")), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    rows = rows[-n:]
    lines = [f"{r.get('ts')} [{r.get('page')}] {r.get('event')} — "
             f"{str(r.get('url') or '')[:80]}" for r in rows]
    text = "\n".join(lines) or "no page events yet"
    try:
        run_ctx.setdefault("vars", {})["page"] = dict(
            run_ctx.setdefault("vars", {}).get("page") or {},
            events=rows, text=text)
    except Exception:  # noqa: BLE001
        pass
    return True, text
