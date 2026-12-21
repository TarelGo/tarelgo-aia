# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — discourse-bridge: maximum Discourse integration (API 1.4).

The inbound half of the forum integration (the outbound half — posts and
replies — already lives in the kernel's discourse_post_reply action with its
idempotency ledger, HITL propose-mode and 429 respect; this plugin never
duplicates a publish path).

INBOUND (on_ingest, through the kernel /ingest/discourse-bridge door):
  - verifies X-Discourse-Event-Signature (HMAC-SHA256 of the raw body with
    the webhook_secret secret) when the secret is set;
  - dedupes by X-Discourse-Event-Id / body hash (Discourse retries
    deliveries; the pride must not double-react);
  - journals every delivery into the fs-jailed events.jsonl (rotated);
  - watch filters: category allowlist + keyword watchlist (case-insensitive
    substrings over title + post text);
  - on a watch hit: event-bell entry and — when the admin configured
    task_agent_id + task_tree_json — a REAL kernel task via
    ctx.tasks_submit with {{topic_id}}, {{topic_title}}, {{topic_url}},
    {{post_raw}}, {{username}} injected. The reaction tree composes with
    kernel actions: discourse_read_topic -> generate_text -> wait_approval
    -> discourse_post_reply is the flagship "draft an answer for my
    approval" chain.

READ ACTIONS (trees compose them with the kernel write side):
  discourse_latest {category?, max?}   -> {discourse.topics}, {discourse.text}
  discourse_search {query, max?}       -> {discourse.results}, {discourse.text}
  discourse_topic  {topic_id, max_posts?} -> {discourse.topic}, {discourse.text}
  discourse_digest {hours?, category?, max_chars?} -> {discourse.digest}

Transport: own httpx calls to the admin-configured base_url (runtime-
configured target, same trust model as net-doctor). The api_key secret is
sent as Api-Key/Api-Username headers; a READ-ONLY admin key is enough for
everything this plugin does. Nothing is posted here — reads only.

Discourse in Docker on 127.0.0.1:8800 is the reference topology: point
Discourse's webhook at http://<vps-ip>:<aia-port>/ingest/discourse-bridge
?key=... and this plugin at http://127.0.0.1:8800 — the loopback stays
inside the VPS.
"""
import hashlib
import hmac
import json
import re
import time
from pathlib import Path

import httpx

CTX = None

HTTP_TIMEOUT_S = 8
EVENTS_FILE = "events.jsonl"
MAX_FILES = 5
FILE_MAX_BYTES = 512_000
LINE_CAP = 2000
DEDUPE_H = 24
MAX_TOPICS = 30
MAX_SEARCH = 20
MAX_POSTS = 40
TAG_RE = re.compile(r"<[^>]+>")
UA = "TarelGo-AIA-discourse-bridge/1.0"


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _int_cfg(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_cfg(key, str(default)))))
    except ValueError:
        return default


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret == feature off
        return ""


def _base() -> str:
    return _cfg("base_url", "http://127.0.0.1:8800").rstrip("/")


def _headers() -> dict:
    key = _secret("api_key")
    if not key:
        return {"User-Agent": UA}
    return {"User-Agent": UA, "Api-Key": key,
            "Api-Username": _cfg("api_username", "system")}


def _get(path: str, params: dict | None = None) -> dict:
    """One GET against the forum. Returns {ok, status, data, error}; never raises."""
    url = f"{_base()}{path}"
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_S,
                          headers=_headers(), follow_redirects=False) as c:
            r = c.get(url, params=params or {})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return {"ok": False, "status": 0, "data": None,
                "error": f"{type(exc).__name__}: {exc}"}
    if r.status_code != 200:
        hint = ""
        if r.status_code == 403 and not _secret("api_key"):
            hint = " (admin-only endpoint? set the api_key secret)"
        return {"ok": False, "status": r.status_code, "data": None,
                "error": f"HTTP {r.status_code}{hint}: {r.text[:150]}"}
    try:
        return {"ok": True, "status": 200, "data": r.json(), "error": ""}
    except ValueError:
        return {"ok": False, "status": r.status_code, "data": None,
                "error": "non-JSON response"}


def _strip_html(cooked: str) -> str:
    text = TAG_RE.sub(" ", cooked or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _store(run_ctx: dict, value: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["discourse"] = value
    except Exception:  # noqa: BLE001
        pass


def _journal(row: dict) -> None:
    base = Path(CTX.data_path(EVENTS_FILE))
    with open(base, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False)[:LINE_CAP] + "\n")
    if base.stat().st_size > FILE_MAX_BYTES:
        _rotate(base)


def _rotate(active: Path) -> None:
    for i in range(MAX_FILES - 1, 0, -1):
        older = active.with_name(f"events.{i}.jsonl")
        newer = active.with_name(f"events.{i - 1}.jsonl") if i > 1 else active
        if newer.exists():
            older.replace(newer)


# ------------------------------------------------------------- watch filters
def _cat_list() -> list[str]:
    return [x.strip().lower() for x in _cfg("watch_categories", "").split(",")
            if x.strip()]


def _kw_list() -> list[str]:
    return [x.strip().lower() for x in _cfg("watch_keywords", "").split(",")
            if x.strip()]


def _matches(payload: dict) -> tuple[bool, str]:
    """(matched, reason) against category allowlist + keyword watchlist.
    Empty lists mean 'everything matches' for that dimension."""
    topic = payload.get("topic") or {}
    post = payload.get("post") or {}
    cats = _cat_list()
    if cats:
        cid = str(topic.get("category_id") or "")
        slug = str(topic.get("category_slug") or "").lower()
        if cid not in cats and slug not in cats:
            return False, f"category {cid or slug or '?'} not watched"
    kws = _kw_list()
    if kws:
        hay = " ".join([
            str(topic.get("title") or ""),
            str(topic.get("fancy_title") or ""),
            str(post.get("raw") or ""),
            _strip_html(str(post.get("cooked") or "")),
        ]).lower()
        hit = next((k for k in kws if k.lower() in hay), None)
        if hit is None:
            return False, "no keyword match"
        return True, f"keyword '{hit[:40]}'"
    return True, "all categories pass"


# ------------------------------------------------------------- hook: ingest
def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one Discourse webhook delivery."""
    global CTX
    CTX = ctx
    headers = event.get("headers") or {}
    body = str(event.get("raw_text") or "")

    secret = _secret("webhook_secret")
    if secret:
        sig = headers.get("x-discourse-event-signature", "")
        provided = sig.strip()
        if provided.lower().startswith("sha256="):
            provided = provided[7:].strip()
        expected = hmac.new(secret.encode(), body.encode(),
                            hashlib.sha256).hexdigest()
        if not provided or not hmac.compare_digest(provided.lower(), expected):
            ctx.log("warn", "discourse webhook rejected: signature mismatch")
            raise ValueError("signature mismatch")

    # dedupe: explicit event id first, body hash as fallback
    eid = headers.get("x-discourse-event-id", "")
    fingerprint = f"{eid}|{hashlib.sha256(body.encode()).hexdigest()}"
    seen_path = Path(CTX.data_path("dedupe.jsonl"))
    now = time.time()
    rows, seen = [], False
    try:
        with open(seen_path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    ts, fp = ln.strip().split("|", 1)
                except ValueError:
                    continue
                if now - float(ts) < DEDUPE_H * 3600:
                    rows.append((ts, fp))
                    if fp == fingerprint:
                        seen = True
    except FileNotFoundError:
        pass
    event_type = headers.get("x-discourse-event", "") or \
        headers.get("x-discourse-event-type", "") or "unknown"
    if seen:
        _journal({"ts": event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": event_type[:60], "event_id": eid[:40],
                  "matched": False, "reason": "skipped duplicate",
                  "excerpt": ""})
        ctx.log("info", "discourse webhook: duplicate delivery skipped "
                        f"(event {eid or 'no id'}, window {DEDUPE_H}h)")
        return
    rows.append((str(now), fingerprint))
    tmp = Path(str(seen_path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for ts, fp in rows[-5000:]:
            fh.write(f"{ts}|{fp}\n")
    tmp.replace(seen_path)

    try:
        payload = json.loads(body) if body else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    topic = payload.get("topic") or {}
    post = payload.get("post") or {}
    title = str(topic.get("title") or topic.get("fancy_title") or "")
    matched, reason = _matches(payload)

    _journal({
        "ts": event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "event": event_type[:60],
        "event_id": eid[:40],
        "topic_id": topic.get("id"),
        "title": title[:160],
        "category_id": topic.get("category_id"),
        "username": str(post.get("username") or "")[:60],
        "matched": matched,
        "reason": reason[:80],
        "excerpt": _strip_html(str(post.get("cooked") or ""))[:300],
    })
    ctx.log("info", f"discourse {event_type[:40]}: topic {topic.get('id')} "
                    f"'{title[:60]}' — {'WATCH HIT' if matched else 'recorded'}")

    if not matched:
        return

    agent_id = _cfg("task_agent_id", "").strip()
    tree_tpl = _cfg("task_tree_json", "").strip()
    if not agent_id or not tree_tpl:
        return
    try:
        tree = json.loads(tree_tpl)
    except ValueError:
        ctx.log("error", "task_tree_json is not valid JSON — reaction skipped")
        return
    tid = topic.get("id")
    slug = str(topic.get("slug") or "topic")
    repl = {
        "{{topic_id}}": str(tid or ""),
        "{{topic_title}}": title[:200],
        "{{topic_url}}": f"{_base()}/t/{slug}/{tid or ''}",
        "{{post_raw}}": str(post.get("raw") or "")[:4000],
        "{{username}}": str(post.get("username") or "")[:60],
    }
    def _walk(node):
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(x) for x in node]
        if isinstance(node, str):
            for k, v in repl.items():
                if k in node:
                    node = node.replace(k, v)
            return node
        return node
    ok, detail = CTX.tasks_submit(agent_id,
                                  f"Discourse reaction: {title[:80]}",
                                  _walk(tree))
    if ok:
        ctx.log("info", f"reaction task started: {detail}")
    else:
        ctx.log("warn", f"reaction task refused: {detail}")


# ------------------------------------------------------------- read actions
def action_discourse_latest(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """{category?, max?} -> recent topics -> {discourse.topics}, {discourse.text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        mx = max(1, min(MAX_TOPICS, int(params.get("max") or 15)))
    except (TypeError, ValueError):
        mx = 15
    q = {}
    category = str(params.get("category") or "").strip()
    if category:
        q["category"] = category
    res = _get("/latest.json", q)
    if not res["ok"]:
        return False, f"latest.json failed: {res['error']}"
    topics = (res["data"] or {}).get("topic_list", {}).get("topics") or []
    topics = topics[:mx]
    compact = [{"id": t.get("id"), "title": t.get("title"),
                "slug": t.get("slug"), "category_id": t.get("category_id"),
                "posts_count": t.get("posts_count"),
                "created_at": t.get("created_at")} for t in topics]
    lines = [f"{i}. [#{t.get('id')}] {t.get('title')} "
             f"(cat {t.get('category_id')}, {t.get('posts_count')} posts)"
             for i, t in enumerate(compact, 1)]
    text = "\n".join(lines) or "no topics found"
    _store(run_ctx, {"topics": compact, "text": text})
    return True, f"{len(compact)} topic(s) listed"


def action_discourse_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """{query, max?} -> {discourse.results}, {discourse.text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "query is required"
    try:
        mx = max(1, min(MAX_SEARCH, int(params.get("max") or 10)))
    except (TypeError, ValueError):
        mx = 10
    res = _get("/search.json", {"q": query})
    if not res["ok"]:
        return False, f"search.json failed: {res['error']}"
    data = res["data"] or {}
    titles = {t.get("id"): t.get("title")
              for t in (data.get("topics") or [])}
    posts = (data.get("posts") or [])[:mx]
    results = []
    for p in posts:
        results.append({
            "topic_id": p.get("topic_id"),
            "topic_title": titles.get(p.get("topic_id")) or "",
            "username": p.get("username"),
            "blurb": _strip_html(str(p.get("blurb") or ""))[:300],
        })
    lines = [f"{i}. [#{r['topic_id']}] {r['topic_title']} "
             f"({r['username']}): {r['blurb'][:120]}"
             for i, r in enumerate(results, 1)]
    text = "\n".join(lines) or "nothing found"
    _store(run_ctx, {"results": results, "text": text})
    return True, f"{len(results)} result(s) for '{query[:60]}'"


def action_discourse_topic(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """{topic_id, max_posts?} -> {discourse.topic}, {discourse.text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        tid = int(params.get("topic_id"))
    except (TypeError, ValueError):
        return False, "topic_id must be an integer"
    try:
        mx = max(1, min(MAX_POSTS, int(params.get("max_posts") or 20)))
    except (TypeError, ValueError):
        mx = 20
    res = _get(f"/t/{tid}.json")
    if not res["ok"]:
        return False, f"t/{tid}.json failed: {res['error']}"
    data = res["data"] or {}
    posts = ((data.get("post_stream") or {}).get("posts") or [])[:mx]
    parts = []
    for p in posts:
        who = str(p.get("username") or "?")
        body = _strip_html(str(p.get("cooked") or ""))[:1000]
        num = p.get("post_number")
        parts.append(f"#{num} {who}: {body}")
    text = "\n".join(parts) or "(empty topic)"
    topic_meta = {"id": data.get("id"), "title": data.get("title"),
                  "slug": data.get("slug"),
                  "posts_count": data.get("posts_count"),
                  "category_id": data.get("category_id")}
    _store(run_ctx, {"topic": topic_meta, "text": text})
    return True, (f"topic #{tid} '{str(data.get('title') or '')[:60]}' — "
                  f"{len(parts)} post(s) read")


def action_discourse_digest(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """{hours?, category?, max_chars?} -> digest of fresh topics -> {discourse.digest}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    hours = _int_cfg("digest_hours", 24, 1, 240)
    try:
        hours = max(1, min(240, int(params.get("hours") or hours)))
    except (TypeError, ValueError):
        pass
    max_chars = _int_cfg("digest_max_chars", 3000, 200, 20000)
    try:
        max_chars = max(200, min(20000, int(params.get("max_chars") or max_chars)))
    except (TypeError, ValueError):
        pass
    q = {}
    category = str(params.get("category") or "").strip()
    if category:
        q["category"] = category
    res = _get("/latest.json", q)
    if not res["ok"]:
        return False, f"latest.json failed: {res['error']}"
    topics = (res["data"] or {}).get("topic_list", {}).get("topics") or []
    cut = time.time() - hours * 3600
    fresh = []
    for t in topics:
        created = str(t.get("created_at") or "")
        try:
            ts = time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        if ts >= cut:
            fresh.append(t)
    lines = [f"- [#{t.get('id')}] {t.get('title')} "
             f"({t.get('posts_count')} posts, {str(t.get('created_at') or '')[:16].replace('T', ' ')})"
             for t in fresh]
    header = (f"Discourse digest — {len(fresh)} new topic(s) "
              f"in the last {hours}h"
              + (f", category '{category}'" if category else ""))
    text = header + (":\n" + "\n".join(lines) if lines else " — quiet hours.")
    text = text[:max_chars]
    _store(run_ctx, {"digest": {"text": text, "count": len(fresh),
                                "hours": hours, "category": category}})
    return True, f"digest ready: {len(fresh)} topic(s) over {hours}h"
