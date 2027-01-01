# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — hashtag-tracker: hashtag listening over official public
platform APIs (Plugin API 1.2, the `mention.listen` contract).

Two documented, free, no-auth endpoints do the whole job:

- Mastodon: `GET /api/v1/timelines/tag/{tag}` on admin-configured
  instances (public timelines need no token);
- Bluesky: `GET /xrpc/app.bsky.feed.searchPosts?q=%23tag` on the
  documented public XRPC endpoint (public.api.bsky.app — no session).

The tracker reports NEW posts per hashtag as a digest the tree pipes
into notify_send, keeps a seen-store (one post surfaces exactly once)
and journals every hit into the fs jail — the hashtags the pride
follows, with timestamps, replayable on demand.

Security posture:

- Mastodon instances are admin-configured and DOUBLY guarded: https only
  (loopback may be plain http) AND the host must be listed in
  `allowed_hosts`; the Bluesky endpoint is FIXED to the documented
  public host unless the admin lists another in allowed_hosts;
- responses are size-capped JSON — a bloated instance cannot fill the
  jail; HTML content is stripped before it enters a digest;
- the tracker reads — it never posts; a tracker with a post button is a
  self-replying swarm waiting to happen.

The digest rides in `{tags.count}` / `{tags.text}` / `{tags.items}`.
"""
import html as html_mod
import json
import re
import sqlite3
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

import httpx

CTX = None

DEFAULT_BSKY = "https://public.api.bsky.app"
DEFAULT_BSKY_HOST = "public.api.bsky.app"
DIGEST_ITEM_CAP = 20
SEEN_KEEP = 2000
JOURNAL_LINE_CAP = 3000
FETCH_TIMEOUT_S = 15
USER_AGENT = "TarelGo-AIA hashtag-tracker/1.0 +https://tarelgo.com"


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


def _base_ok(url: str, fixed_ok: bool = False) -> tuple[str, str]:
    """(base-url-stripped, error): https (loopback may be http), host in
    allowed_hosts; the documented default Bluesky host needs no entry."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return "", "source base is not a valid URL"
    if not host or parts.scheme not in ("http", "https"):
        return "", f"source must be an http(s) URL (got '{url[:60]}')"
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        return "", f"source '{host[:60]}' is plain http — only loopback may be"
    if fixed_ok and host == DEFAULT_BSKY_HOST:
        return url.rstrip("/"), ""
    if not host_allowed(host):
        return "", (f"source host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return url.rstrip("/"), ""


def _instances() -> list[tuple[str, str]]:
    out = []
    for chunk in _cfg("instances").replace(";", ",").split(","):
        base = chunk.strip()
        if not base:
            continue
        _, err = _base_ok(base)
        if err:
            continue  # on_load already named the refusal in the bell
        out.append((base.rstrip("/"), base))
    return out


def _hashtags(override: str) -> list[str]:
    raw = (override or _cfg("hashtags") or "").replace(";", ",")
    tags = []
    for t in raw.split(","):
        t = t.strip().lstrip("#").strip().lower()
        if t and re.fullmatch(r"[a-z0-9_]{1,64}", t):
            tags.append(t)
    return tags


# ------------------------------------------------------------------ store
def _db():
    return CTX.data_path("hashtags.db")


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
    path = Path(CTX.data_path("hashtags.jsonl"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


# ------------------------------------------------------------------ fetch
def _strip_html(text: str) -> str:
    if not text or "<" not in text:
        return str(text or "").strip()
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).replace("\r", "").strip()


def _http_get(url: str) -> tuple[bytes, str]:
    try:
        with httpx.Client(timeout=FETCH_TIMEOUT_S, follow_redirects=False,
                          headers={"User-Agent": USER_AGENT}) as c:
            r = c.get(url)
        if r.status_code < 200 or r.status_code >= 300:
            return b"", f"HTTP {r.status_code}"
        return r.content[:2_000_000], ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return b"", f"{type(exc).__name__}: {exc}"


def _masto_posts(base: str, tag: str, limit: int) -> list[dict]:
    """Mastodon public hashtag timeline -> normalized items."""
    body, err = _http_get(f"{base}/api/v1/timelines/tag/"
                          f"{urllib.parse.quote(tag)}?limit={limit}")
    if err:
        return [{"error": f"{base}: {err}"}]
    try:
        data = json.loads(body)
    except ValueError:
        return [{"error": f"{base}: non-JSON timeline"}]
    if not isinstance(data, list):
        return [{"error": f"{base}: unexpected timeline shape"}]
    out = []
    for st in data[:limit]:
        out.append({
            "id": f"masto:{base.split('//')[-1]}:{st.get('id', '')}",
            "platform": "mastodon", "author": (st.get("account") or {})
            .get("acct", ""),
            "url": (st.get("url") or "")[:300],
            "text": _strip_html(st.get("content") or "")[:400],
            "date": (st.get("created_at") or "")[:32],
        })
    return out


def _bsky_posts(base: str, tag: str, limit: int) -> list[dict]:
    """Bluesky public searchPosts -> normalized items."""
    q = urllib.parse.quote(f"#{tag}")
    body, err = _http_get(f"{base}/xrpc/app.bsky.feed.searchPosts?"
                          f"q={q}&limit={limit}")
    if err:
        return [{"error": f"{base}: {err}"}]
    try:
        data = json.loads(body)
    except ValueError:
        return [{"error": f"{base}: non-JSON response"}]
    out = []
    for post in (data.get("posts") or [])[:limit]:
        rec = post.get("record") or {}
        handle = (post.get("author") or {}).get("handle") or ""
        uri = str(post.get("uri") or "")
        url = ""
        if uri.startswith("at://") and uri.count("/") >= 3:
            rkey = uri.rsplit("/", 1)[-1]
            url = f"https://bsky.app/profile/{handle}/post/{rkey}"
        out.append({
            "id": f"bsky:{uri}" if uri else f"bsky:?",
            "platform": "bluesky", "author": handle,
            "url": url[:300], "text": str(rec.get("text") or "")[:400],
            "date": str(rec.get("createdAt") or "")[:32],
        })
    return out


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    inst = _instances()
    refused = []
    for chunk in _cfg("instances").replace(";", ",").split(","):
        base = chunk.strip()
        if base:
            _, err = _base_ok(base)
            if err:
                refused.append(f"{base[:50]}: {err}")
    bsky, err = _base_ok(_cfg("bluesky_base", DEFAULT_BSKY), fixed_ok=True)
    if err:
        refused.append(f"bluesky_base: {err}")
    ctx.log("info", "hashtag-tracker loaded — "
                    f"{len(inst)} mastodon instance(s), bluesky "
                    f"{'on ' + bsky if bsky else 'refused'}"
                    + (f"; REFUSED: {' | '.join(refused[:3])}" if refused
                       else ""))


def on_unload(ctx) -> None:
    ctx.log("info", "hashtag-tracker unloaded")


# ------------------------------------------------------------- action
def action_hashtag_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `hashtag_check`: {tag?, limit?, digest_var?} — poll
    every configured source for every hashtag, report NEW posts.
    One `tag` param checks exactly that tag; without it ALL configured
    hashtags are checked (one source call per tag)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    override = str(params.get("tag") or "").strip()
    tags = _hashtags(override) or _hashtags("")
    if not tags:
        return False, ("no hashtag: fill the 'hashtags' config "
                       "(comma-separated) or pass the 'tag' param")
    try:
        limit = max(1, min(50, int(params.get("limit")
                                      or _cfg("default_limit", "20"))))
    except (TypeError, ValueError):
        limit = 20
    digest_var = str(params.get("digest_var") or "tags").strip() or "tags"
    masto = [base for base, _url in _instances()]
    bsky_base, err = _base_ok(_cfg("bluesky_base", DEFAULT_BSKY), fixed_ok=True)
    if not masto and not bsky_base:
        return False, ("no sources: configure mastodon 'instances' (hosts "
                       "also in allowed_hosts) or keep the default bluesky "
                       f"endpoint ({DEFAULT_BSKY})")
    fresh_all: list[dict] = []
    errors: list[str] = []
    for tag in tags:
        for base in masto:
            source = f"masto:{base}"
            items = _masto_posts(base, tag, limit)
            _absorb(source, tag, items, fresh_all, errors)
        if bsky_base:
            source = f"bsky:{bsky_base}"
            items = _bsky_posts(bsky_base, tag, limit)
            _absorb(source, tag, items, fresh_all, errors)
    lines = [f"- [{i['platform']}] #{i['tag']} @{i['author'][:40]}: "
             f"{i['text'][:130]}"
             + (f" — {i['url'][:130]}" if i["url"] else "")
             for i in fresh_all[:DIGEST_ITEM_CAP]]
    digest = (f"{len(fresh_all)} new post(s) across {len(tags)} hashtag(s)"
              + (f" ({len(errors)} source error(s))" if errors else "")
              + ":\n" + "\n".join(lines)).strip() \
        if fresh_all else (f"nothing new across {len(tags)} hashtag(s)"
                           + (f" ({len(errors)} source error(s))" if errors
                              else ""))
    try:
        run_ctx.setdefault("vars", {})[digest_var] = {
            "count": len(fresh_all), "text": digest, "items": fresh_all}
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass
    CTX.log("info", f"hashtag_check: {len(fresh_all)} new across "
                    f"{len(tags)} tag(s)")
    return True, digest


def _absorb(source: str, tag: str, items: list[dict],
            fresh_all: list, errors: list) -> None:
    """One source call: journal + mark the new items, count the errors."""
    errors.extend(str(i["error"])[:120] for i in items if i.get("error"))
    clean = [i for i in items if not i.get("error")]
    fresh = [i for i in clean if not _seen_before(source, i["id"])]
    for i in fresh:
        try:
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "source": source, "tag": tag, **i})
        except Exception as exc:  # noqa: BLE001 — best-effort
            CTX.log("warn", f"journal write failed: "
                            f"{type(exc).__name__}: {exc}")
    _mark_seen(source, [i["id"] for i in clean])
    for i in fresh:
        fresh_all.append({"platform": i["platform"], "tag": tag,
                          "author": i["author"][:60],
                          "url": i["url"], "text": i["text"],
                          "date": i["date"]})
