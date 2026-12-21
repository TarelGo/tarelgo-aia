# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — brand-mention-listener: keyword listening over configured
feeds (Plugin API 1.2, the `mention.listen` contract).

The pride cannot hear its own name unless somebody keeps an ear out.
This listener polls admin-configured RSS/Atom feeds (news-search feeds
included — Google News and friends expose search as RSS), matches every
item against a keyword list (case-insensitive substring over title and
summary), and reports the NEW mentions as a digest the tree pipes into
notify_send. Every matched mention lands in a JSONL journal inside the
fs jail — the lead waves (O3) will read this ledger, and an audit never
has to guess what the pride heard and when.

Security posture:

- feed hosts are admin-configured and DOUBLY guarded: a URL only passes
  when it is https (loopback may be plain http) AND its host is listed
  in `allowed_hosts` — a prompt-injected tree cannot aim the listener
  (and therefore the reading habits) at an attacker or an exfil host;
- parsing is stdlib xml.etree with size-capped text fields — a bloated
  or hostile feed cannot fill the jail; summaries are HTML-stripped;
- the seen-store is a small sqlite table in the fs jail: one mention
  surfaces in exactly ONE digest, no repeats across runs;
- the listener reads — it never posts anywhere; publishing the digest is
  the tree's business (notify_send / a publisher), so volume is visible
  before anything leaves the box.

`{text}` in `digest_to` params is not needed — the digest rides in
`{mentions.text}` (count, text, items) for the next tree node.
"""
import html as html_mod
import json
import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

import httpx

CTX = None

SUMMARY_CAP = 600          # per-item summary cap (parse/journal)
ITEMS_PER_FETCH = 30       # max items parsed per feed per check
DIGEST_ITEM_CAP = 20       # max digest lines per check (the rest counted)
SEEN_KEEP = 2000           # seen-rows kept per source
JOURNAL_LINE_CAP = 3000
FETCH_TIMEOUT_S = 15
USER_AGENT = "TarelGo-AIA brand-mention-listener/1.0 +https://tarelgo.com"


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def host_allowed(host: str) -> bool:
    """Exact or `*.suffix` wildcard match against the admin allowlist."""
    host = (host or "").lower()
    if not host:
        return False
    for rule in _cfg("allowed_hosts").replace(";", ",").split(","):
        rule = rule.strip().lower()
        if not rule:
            continue
        if rule.startswith("*."):
            if host.endswith(rule[1:]):
                return True
        elif host == rule:
            return True
    return False


def _url_ok(url: str) -> tuple[str, str]:
    """(host, error): https everywhere, plain http only on loopback, and
    the host must be in allowed_hosts."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return "", "feed is not a valid URL"
    if not host or parts.scheme not in ("http", "https"):
        return "", f"feed must be an http(s) URL (got '{url[:60]}')"
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        return "", f"feed '{host[:60]}' is plain http — only loopback may be"
    if not host_allowed(host):
        return "", (f"feed host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return host, ""


def _feeds() -> list[tuple[str, str]]:
    """The admin's feed URLs, parsed and guard-checked."""
    raw = _cfg("feeds")
    out = []
    for chunk in raw.replace(";", ",").replace("\n", ",").split(","):
        url = chunk.strip()
        if not url:
            continue
        host, err = _url_ok(url)
        if err:
            continue  # on_load already named the refusal in the bell
        out.append((host, url))
    return out


def _keywords(override: str) -> list[str]:
    raw = (override or _cfg("keywords") or "").replace(";", ",")
    return [k.strip().lower() for k in raw.split(",") if k.strip()]


# ------------------------------------------------------------------ store
def _db():
    return CTX.data_path("mentions.db")


def _seen_before(source: str, guid: str) -> bool:
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS seen("
                    " source TEXT, guid TEXT, seen_at REAL,"
                    " PRIMARY KEY(source, guid))")
        row = con.execute("SELECT 1 FROM seen WHERE source=? AND guid=?",
                          [source, guid]).fetchone()
    return row is not None


def _mark_seen(source: str, guids: list[str]) -> None:
    now = time.time()
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS seen("
                    " source TEXT, guid TEXT, seen_at REAL,"
                    " PRIMARY KEY(source, guid))")
        con.executemany("INSERT OR IGNORE INTO seen(source, guid, seen_at) "
                        "VALUES(?,?,?)",
                        [(source, g, now) for g in guids])
        con.execute("DELETE FROM seen WHERE source=? AND seen_at < ? "
                    "AND guid NOT IN (SELECT guid FROM seen WHERE source=? "
                    "ORDER BY seen_at DESC LIMIT ?)",
                    [source, now - 86400 * 60, source, SEEN_KEEP])


def _journal(entry: dict) -> None:
    path = Path(CTX.data_path("mentions.jsonl"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


# ------------------------------------------------------------------ parse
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
    """RSS 2.0 or Atom -> normalized items (the same shape rss-reader
    uses; this module is deliberately self-contained)."""
    if len(body) > 2_000_000:
        raise ValueError("feed over the 2 MB parse cap — refused")
    _xml_guard(body)
    root = ET.fromstring(body)
    items = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("item", "entry"):
            continue
        item = {"title": "", "link": "", "id": "", "summary": "", "date": ""}
        for child in el:
            ctag = child.tag.rsplit("}", 1)[-1].lower()
            if ctag == "title" and child.text:
                item["title"] = child.text.strip()[:300]
            elif ctag == "link":
                href = child.get("href") or ""
                if href and not item["link"]:
                    item["link"] = href.strip()[:500]
                elif child.text and child.text.strip() and not item["link"]:
                    item["link"] = child.text.strip()[:500]
            elif ctag in ("guid", "id") and child.text:
                item["id"] = child.text.strip()[:300]
            elif ctag in ("description", "summary", "content") and \
                    child.text and not item["summary"]:
                item["summary"] = _strip_html(child.text)[:SUMMARY_CAP]
            elif ctag in ("pubdate", "updated", "published", "dc:date") \
                    and child.text and not item["date"]:
                item["date"] = child.text.strip()[:60]
        if not item["id"]:
            item["id"] = item["link"] or item["title"]
        items.append(item)
    return items


def _fetch(url: str) -> tuple[bytes, str]:
    try:
        with httpx.Client(timeout=FETCH_TIMEOUT_S, follow_redirects=False,
                          headers={"User-Agent": USER_AGENT}) as c:
            r = c.get(url)
        if r.status_code < 200 or r.status_code >= 300:
            return b"", f"HTTP {r.status_code}"
        return r.content[:2_000_000], ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return b"", f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    feeds = _feeds()
    bad = []
    for chunk in _cfg("feeds").replace(";", ",").replace("\n", ",").split(","):
        url = chunk.strip()
        if url:
            host, err = _url_ok(url)
            if err:
                bad.append(f"{url[:50]}: {err}")
    kws = _keywords("")
    ctx.log("info", "brand-mention-listener loaded — "
                    f"{len(feeds)} feed(s), {len(kws)} keyword(s)"
                    + (f"; REFUSED feeds: {' | '.join(bad[:3])}" if bad
                       else ""))


def on_unload(ctx) -> None:
    ctx.log("info", "brand-mention-listener unloaded")


# ------------------------------------------------------------- action
def action_mentions_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `mentions_check`: {keywords?, digest_var?} — poll every
    configured feed, report NEW keyword matches, journal them."""
    if CTX is None:
        return False, "plugin context is not initialized"
    feeds = _feeds()
    if not feeds:
        return False, ("no feeds: fill the 'feeds' config (comma-separated "
                       "RSS/Atom URLs, every host also in allowed_hosts)")
    kws = _keywords(str(params.get("keywords") or ""))
    if not kws:
        return False, ("no keywords: fill the 'keywords' config or pass the "
                       "'keywords' param (comma-separated, case-insensitive)")
    digest_var = str(params.get("digest_var") or "mentions").strip() or "mentions"
    hits: list[dict] = []
    scanned = 0
    for host, url in feeds:
        body, err = _fetch(url)
        if err:
            CTX.log("warn", f"mention feed '{host[:40]}' fetch failed: {err}")
            continue
        try:
            items = _parse_feed(body)
        except ET.ParseError as exc:
            CTX.log("warn", f"mention feed '{host[:40]}' is not valid XML: "
                            f"{exc}")
            continue
        scanned += len(items)
        matched = [i for i in items
                   if any(k in (i["title"] + " " + i["summary"]).lower()
                          for k in kws)]
        fresh = [i for i in matched if not _seen_before(host, i["id"])]
        for i in fresh[:ITEMS_PER_FETCH]:
            entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "source": host, "title": i["title"][:200],
                     "link": i["link"][:300], "summary": i["summary"][:400],
                     "date": i["date"], "keywords": kws}
            try:
                _journal(entry)
            except Exception as exc:  # noqa: BLE001 — journaling is best-effort
                CTX.log("warn", f"journal write failed: "
                                f"{type(exc).__name__}: {exc}")
        _mark_seen(host, [i["id"] for i in matched])
        for i in fresh[:ITEMS_PER_FETCH]:
            hits.append({"source": host, "title": i["title"][:200],
                         "link": i["link"][:300],
                         "summary": i["summary"][:400],
                         "date": i["date"]})
    lines = [f"- [{i.get('date') or ''}] {i['title'][:150]}"
             + (f" — {i['link'][:160]}" if i["link"] else "")
             + (f": {i['summary'][:160]}" if i["summary"] else "")
             for i in hits[:DIGEST_ITEM_CAP]]
    digest = (f"{len(hits)} new mention(s) for "
              f"{', '.join(kws[:6])}{'…' if len(kws) > 6 else ''} "
              f"(scanned {scanned} items across {len(feeds)} feed(s)):\n"
              + "\n".join(lines)).strip()
    try:
        run_ctx.setdefault("vars", {})[digest_var] = {
            "count": len(hits), "text": digest, "items": hits}
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass
    CTX.log("info", f"mentions_check: {len(hits)} new, {scanned} scanned")
    return True, digest
