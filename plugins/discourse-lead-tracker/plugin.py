# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — discourse-lead-tracker: participants of your own forum
recorded as leads (Plugin API 1.2, the `lead.capture` contract).

The forum swarm (v0.8.0) talks to YOUR Discourse; every reply and like a
stranger leaves is a hand raised. This tracker reads one topic through
the documented Discourse JSON API, counts posts per author, and records
NEW participants as lead rows in the contract's shape:

    {source: "discourse:topic/<id>", contact: "@username",
     intent: "forum_engagement", payload: {posts, name, first, last}}

— journaled into the fs jail (JSONL, replayable) and summarized as a
digest the tree pipes into notify_send or a lead step.

Security posture:

- the Discourse host is admin-configured and DOUBLY guarded: https
  everywhere except loopback (the default `http://127.0.0.1:8800` is the
  house Discourse container bridge) AND the host must be listed in
  `allowed_hosts`;
- the API key lives in the `api_key` secret (Fernet-encrypted at rest,
  decrypted only at call time, scrubbed from every error) and travels
  ONLY to the configured host in the documented `Api-Key` header;
- the tracker READS topics only — no posting, no liking: lead recording
  must never be able to talk back to the forum (the swarm already has
  its own disciplined plane);
- the seen-store (topic, username) keeps one participant in exactly ONE
  digest; `min_posts` filters drive-by authors.

The digest rides in `{leads.count}` / `{leads.text}` / `{leads.items}`.
"""
import json
import re
import sqlite3
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

import httpx

CTX = None

DEFAULT_URL = "http://127.0.0.1:8800"   # the house Discourse bridge
DIGEST_ITEM_CAP = 25
SEEN_KEEP = 5000
JOURNAL_LINE_CAP = 2000
FETCH_TIMEOUT_S = 15
USER_AGENT = "TarelGo-AIA discourse-lead-tracker/1.0 +https://tarelgo.com"


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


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


def _base() -> tuple[str, str]:
    """(base, error): https everywhere except loopback, host in
    allowed_hosts."""
    raw = (_cfg("discourse_url", DEFAULT_URL) or DEFAULT_URL).rstrip("/")
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return "", "discourse_url is not a valid URL"
    if not host or parts.scheme not in ("http", "https"):
        return "", "discourse_url must be an http(s) URL"
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        return "", f"discourse_url '{host[:60]}' is plain http — loopback only"
    if host not in ("127.0.0.1", "localhost", "::1") \
            and not host_allowed(host):
        return "", (f"discourse host '{host[:60]}' is not in allowed_hosts "
                    "— add it on the Plugins page")
    return raw, ""


def _scrub(text: str) -> str:
    out = str(text)
    key = _secret("api_key")
    if key:
        out = out.replace(key, "***")
    return out[:400]


def _http_get(url: str, headers: dict) -> tuple[bytes, str]:
    try:
        with httpx.Client(timeout=FETCH_TIMEOUT_S, follow_redirects=False,
                          headers={"User-Agent": USER_AGENT, **headers}) as c:
            r = c.get(url)
        if r.status_code < 200 or r.status_code >= 300:
            return b"", f"HTTP {r.status_code}"
        return r.content[:4_000_000], ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return b"", f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------------ store
def _db():
    return CTX.data_path("leads.db")


def _seen_before(topic_id: str, username: str) -> bool:
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS leads_seen("
                    " topic TEXT, username TEXT, seen_at REAL,"
                    " PRIMARY KEY(topic, username))")
        row = con.execute("SELECT 1 FROM leads_seen WHERE topic=? AND "
                          "username=?", [topic_id, username]).fetchone()
    return row is not None


def _mark_seen(topic_id: str, usernames: list[str]) -> None:
    now = time.time()
    with closing(sqlite3.connect(_db(), timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS leads_seen("
                    " topic TEXT, username TEXT, seen_at REAL,"
                    " PRIMARY KEY(topic, username))")
        con.executemany("INSERT OR IGNORE INTO leads_seen(topic, username, "
                        "seen_at) VALUES(?,?,?)",
                        [(topic_id, u, now) for u in usernames])
        con.execute("DELETE FROM leads_seen WHERE seen_at < ? AND "
                    "(topic, username) NOT IN (SELECT topic, username "
                    "FROM leads_seen ORDER BY seen_at DESC LIMIT ?)",
                    [now - 86400 * 180, SEEN_KEEP])


def _journal(entry: dict) -> None:
    path = Path(CTX.data_path("leads.jsonl"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


def _tail(n: int) -> list[dict]:
    rows = []
    try:
        with open(Path(CTX.data_path("leads.jsonl")), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        return []
    return rows[-n:]


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base()
    ctx.log("info", "discourse-lead-tracker loaded — reads topics from "
                    f"{base or 'discourse_url misconfigured: ' + err}"
                    + ("" if _secret("api_key") else
                       "; api_key secret NOT set"))


def on_unload(ctx) -> None:
    ctx.log("info", "discourse-lead-tracker unloaded")


# ------------------------------------------------------------- action
def action_discourse_leads(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `discourse_leads`: {topic_id, min_posts?, digest_var?,
    tail?} — count a topic's authors, record NEW ones as leads."""
    if CTX is None:
        return False, "plugin context is not initialized"
    key = _secret("api_key")
    if not key:
        return False, "api_key secret is not set — add it on the Plugins page"
    base, err = _base()
    if not base:
        return False, err
    try:
        topic_id = str(int(str(params.get("topic_id") or "").strip()))
    except (TypeError, ValueError):
        return False, ("param 'topic_id' must be the numeric topic id (the "
                       "tail of the topic URL /t/.../<id>)")
    try:
        min_posts = max(1, int(params.get("min_posts")
                               or _cfg("min_posts", "1")))
    except (TypeError, ValueError):
        min_posts = 1
    digest_var = str(params.get("digest_var") or "leads").strip() or "leads"
    headers = {"Api-Key": key,
               "Api-Username": _cfg("api_username", "system")}
    body, err = _http_get(f"{base}/t/{topic_id}.json", headers)
    if err:
        return False, _scrub(f"topic fetch failed: {err}")
    try:
        data = json.loads(body)
    except ValueError:
        return False, "topic fetch returned non-JSON"
    title = str(data.get("title") or "")[:150]
    posts = ((data.get("post_stream") or {}).get("posts")) or []
    authors: dict[str, dict] = {}
    for p in posts:
        username = str(p.get("username") or "").strip().lower()
        if not username:
            continue
        slot = authors.setdefault(username, {
            "posts": 0, "name": str(p.get("name") or "")[:80],
            "first": str(p.get("created_at") or "")[:32],
            "last": str(p.get("created_at") or "")[:32]})
        slot["posts"] += 1
        last = str(p.get("created_at") or "")[:32]
        if last:
            slot["last"] = max(slot["last"], last)
            slot["first"] = min(slot["first"] or last, last)
    fresh = []
    for username, slot in sorted(authors.items(),
                                 key=lambda kv: -kv[1]["posts"]):
        if slot["posts"] < min_posts:
            continue
        if _seen_before(topic_id, username):
            continue
        lead = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source": f"discourse:topic/{topic_id}",
                "contact": f"@{username}", "intent": "forum_engagement",
                "payload": {"posts": slot["posts"], "name": slot["name"],
                            "first": slot["first"], "last": slot["last"],
                            "topic_title": title}}
        try:
            _journal(lead)
        except Exception as exc:  # noqa: BLE001 — best-effort
            CTX.log("warn", f"journal write failed: "
                            f"{type(exc).__name__}: {exc}")
        fresh.append(lead)
    _mark_seen(topic_id, [l["contact"][1:] for l in fresh])
    lines = [f"- {l['contact']} ({l['payload']['posts']} post(s), last "
             f"{l['payload']['last'][:16]})" for l in
             fresh[:DIGEST_ITEM_CAP]]
    digest = (f"{len(fresh)} new lead(s) in topic {topic_id}"
              + (f" ({title[:80]})" if title else "")
              + f" — {len(posts)} post(s) by {len(authors)} author(s):\n"
              + "\n".join(lines)).strip() \
        if fresh else (f"no new leads in topic {topic_id} "
                       f"({len(authors)} author(s) already seen)")
    try:
        run_ctx.setdefault("vars", {})[digest_var] = {
            "count": len(fresh), "text": digest,
            "items": [{"contact": l["contact"], "source": l["source"],
                       "payload": l["payload"]} for l in fresh]}
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass
    CTX.log("info", f"discourse_leads topic {topic_id}: {len(fresh)} new, "
                    f"{len(authors)} author(s)")
    return True, digest


def action_leads_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `leads_tail`: {n?} — the last lead journal rows into
    {leads.rows} (the O3 funnel reads this ledger)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = _tail(n)
    lines = [f"{r.get('ts')} {r.get('contact')} <- {r.get('source')} "
             f"({(r.get('payload') or {}).get('posts', '?')} post(s))"
             for r in rows]
    text = "\n".join(lines) or "no leads recorded yet"
    try:
        run_ctx.setdefault("vars", {})["leads"] = {
            "count": len(rows), "text": text, "rows": rows}
    except Exception:  # noqa: BLE001
        pass
    return True, text
