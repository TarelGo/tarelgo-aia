# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — courier plugin v1.0.0 (Plugin API 2.x, official TarelGo Development pack).

The carrier pigeon of the pride. "Find the urgent emails of the past week",
"Send me the gist of my mail once a week", "Collect today's mail highlights" — the
inbox is where deadlines hide, and no agent can act on what it cannot read.
courier reads, classifies and digests — never sends, never auto-replies
(sending is notify-hub's job; an auto-reply to the tax office without a human
is a plot for a sad story):

  mail_list      recent inbox messages, normalized to one shape no matter
                 the provider: {id, subject, from, date, unread, snippet}.
  mail_read      one message, body clipped to mail_body_max_chars.
  mail_search    provider-native search: Gmail `q`, Graph `$search`,
                 IMAP SEARCH through the bridge.
  mail_classify  urgent / important / noise / spam + the matched reasons.
                 Two engines: `heuristic` (keyword scores — offline,
                 deterministic, works in tests and air-gapped installs)
                 and `auto` (try the kernel's NEURO generate_text, fall
                 back to heuristic when the kernel doesn't expose it).
  mail_digest    the deliverable: everything NEW since the persistent
                 cursor (data/plugins/courier/cursor.json per provider),
                 classified, top N items, spam counted not quoted; emits
                 custom.tarelgo.courier.digest.ready and, if
                 mail_digest_send=true and the kernel exposes
                 ctx.action_call, hands the digest to notify-hub itself.

Provider adapters: gmail (Gmail API, Bearer courier_gmail_token), graph (Microsoft
Graph Outlook, Bearer courier_graph_token), bridge-imap — a LOCAL sidecar over
stdlib imaplib (`python main.py serve`): any server behind it — Yandex,
Mail.ru, QQ, NetEase, a corporate Exchange with IMAP. One config key
switches the provider, the kernel stays untouched — as per the spec.

Privacy, in code: message bodies NEVER hit the logs or the audit trail
(subjects clipped to 120, senders shown, bodies only in action responses
and clipped). The plugin is READ-ONLY by design.

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO              the brand hub (log tag, event namespace custom.
                       tarelgo.courier.*, the JSONL audit trail)
  TARELGO_MAIL_STAMP   "tarelgo:courier:v1" — the greppable stamp on
                       every digest and audit line

The intended Trail (see examples/trail.courier.json):

    mail_digest → [urgent items?] → IF urgent → wait_approval → pc_call
    → ELSE notify_send (the digest, calm)

The plugin ships disabled (default_on: false), needs zero extra
dependencies inside the kernel (all network via ctx.http), and refuses
loudly instead of guessing when the provider is unconfigured.
"""
from __future__ import annotations

import json
import re
import time

PLUGIN_NAME = "courier"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_MAIL_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

SUBJECT_CLIP = 120
SNIPPET_CLIP = 160
LIST_MAX = 25
BODY_MAX_DEFAULT = 400
DIGEST_TOP_MAX = 20

PROVIDERS = ("bridge-imap", "gmail", "graph")

# the heuristic classifier — deterministic, offline, greppable reasons
URGENT_WORDS = (
    "urgent", "today", "now", "asap", "deadline", "action required",
    "due date", "overdue", "incident", "outage", "down",
    "immediately", "loss", "fine", "penalty", "blocked", "suspended",
)
IMPORTANT_WORDS = (
    "invoice", "receipt", "payment", "pay", "contract",
    "meeting", "interview", "offer",
    "report", "application", "confirm", "order",
    "delivery", "passport", "visa",
)
SPAM_WORDS = (
    "win", "prize", "lottery", "promo", "discount", "profit", "bitcoin",
    "crypto", "million", "rich", "casino", "subscription", "unsubscribe",
    "sale", "loan", "debt", "drug", "viagra", "forex", "free money",
)


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """TarelGo brand hub: kernel context, brand constants, the cursor store
    and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.courier"  # custom.tarelgo.courier.*
        self.log_tag = f"[{BRAND}:{plugin}]"       # [tarelgo:courier]
        self.stats = {"listed": 0, "read": 0, "searched": 0, "classified": 0,
                      "digests": 0, "handoffs": 0, "errors": 0}

    def bind(self, ctx) -> None:
        self.ctx = ctx

    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(float(self.cfg(key, str(default))))
        except Exception:  # noqa: BLE001
            value = default
        return max(lo, min(hi, value))

    def cfg_bool(self, key: str, default: bool = False) -> bool:
        raw = self.cfg(key, "true" if default else "")
        return str(raw).strip().lower() in ("1", "true", "yes", "on")

    def secret(self, key: str) -> str:
        try:
            return self.ctx.secret(key)
        except Exception as exc:  # noqa: BLE001
            raise PermissionError(f"unset secret: {key}") from exc

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_MAIL_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}",
                                    _clip_obj(data, 6000))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass

    # -- the persistent per-provider cursor ------------------------------------
    def load_cursor(self, provider: str) -> str:
        try:
            with open(self.ctx.data_path("cursor.json"), encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            data = {}
        return str(data.get(provider, ""))

    def save_cursor(self, provider: str, value: str) -> None:
        try:
            path = self.ctx.data_path("cursor.json")
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh) or {}
            except Exception:  # noqa: BLE001
                data = {}
            data[provider] = value
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Provider adapters — one inbox shape, several carriers
# ---------------------------------------------------------------------------
def _provider() -> str:
    prov = TARELGO.cfg("mail_provider", "bridge-imap")
    if prov not in PROVIDERS:
        raise RuntimeError(f"unknown mail provider {prov} (one of: {', '.join(PROVIDERS)})")
    return prov


def _http(resp: dict, what: str) -> dict:
    if not resp.get("ok"):
        TARELGO.stats["errors"] += 1
        raise RuntimeError(f"{what} -> HTTP {resp.get('status')} "
                           f"{_clip(resp.get('error') or resp.get('text'), 200)}")
    try:
        return json.loads(resp.get("text") or "{}")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{what} returned non-JSON") from exc


def _folder() -> str:
    return TARELGO.cfg("mail_folder", "INBOX")


def _limit(params: dict) -> int:
    lo = TARELGO.cfg_int("mail_list_limit", 10, 1, LIST_MAX)
    try:
        lo = max(1, min(LIST_MAX, int(params.get("limit") or lo)))
    except Exception:  # noqa: BLE001
        pass
    return lo


def _bridge_post(path: str, payload: dict) -> dict:
    base = TARELGO.cfg("mail_bridge_url", "http://127.0.0.1:8799").rstrip("/")
    headers = {"Content-Type": "application/json"}
    try:
        headers["X-Bridge-Token"] = TARELGO.secret("courier_bridge_token")
    except PermissionError:
        pass  # the token is optional on a LAN bridge
    return _http(TARELGO.ctx.http("POST", f"{base}{path}", headers=headers,
                                  body=json.dumps(payload), timeout=20), f"bridge {path}")


def _gmail_headers(payload: dict) -> dict:
    out = {}
    for h in (payload or {}).get("payload", {}).get("headers", []):
        name = h.get("name", "").lower()
        if name in ("subject", "from", "date"):
            out[name] = h.get("value")
    return out


def _gmail_list(params: dict) -> list:
    token = TARELGO.secret("courier_gmail_token")
    q = str(params.get("query") or "").strip()
    url = (f"https://gmail.googleapis.com/v1/users/me/messages?labelIds={_folder()}"
           f"&maxResults={_limit(params)}")
    if q:
        url += f"&q={q}"
    if params.get("unread_only"):
        url += "&q=is:unread"
    data = _http(TARELGO.ctx.http("GET", url,
                                  headers={"Authorization": f"Bearer {token}"},
                                  timeout=20), "gmail list")
    out = []
    for m in (data.get("messages") or [])[:_limit(params)]:
        mid = m.get("id")
        full = _http(TARELGO.ctx.http(
            "GET", f"https://gmail.googleapis.com/v1/users/me/messages/{mid}"
                   f"?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date",
            headers={"Authorization": f"Bearer {token}"}, timeout=20), "gmail get")
        heads = _gmail_headers(full)
        out.append({"id": mid, "subject": _clip(heads.get("subject"), SUBJECT_CLIP),
                    "from": _clip(heads.get("from"), 200),
                    "date": heads.get("date") or full.get("internalDate"),
                    "unread": "UNREAD" in (full.get("labelIds") or []),
                    "snippet": _clip(full.get("snippet"), SNIPPET_CLIP)})
    return out


def _graph_list(params: dict) -> list:
    token = TARELGO.secret("courier_graph_token")
    select = ("$select=subject,from,receivedDateTime,isRead,bodyPreview"
              "&$orderby=receivedDateTime desc&$top=") + str(_limit(params))
    url = f"https://graph.microsoft.com/v1.0/me/mailFolders/{_folder()}/messages?{select}"
    q = str(params.get("query") or "").strip()
    if q:
        url = f"https://graph.microsoft.com/v1.0/me/messages?$search=\"{q}\"&{select}"
    if params.get("unread_only") and not q:
        url += "&$filter=isRead eq false"
    data = _http(TARELGO.ctx.http("GET", url,
                                  headers={"Authorization": f"Bearer {token}"},
                                  timeout=20), "graph list")
    out = []
    for m in data.get("value") or []:
        out.append({"id": m.get("id"), "subject": _clip(m.get("subject"), SUBJECT_CLIP),
                    "from": _clip((m.get("from") or {}).get("emailAddress", {}).get("address"), 200),
                    "date": m.get("receivedDateTime"),
                    "unread": bool(m.get("isRead") is False),
                    "snippet": _clip(m.get("bodyPreview"), SNIPPET_CLIP)})
    return out


def _bridge_list(params: dict) -> list:
    payload = {"folder": _folder(), "limit": _limit(params)}
    if params.get("query"):
        payload["query"] = str(params["query"])
    if params.get("unread_only"):
        payload["unread_only"] = True
    data = _bridge_post("/mail/list", payload)
    out = []
    for m in (data.get("messages") or [])[:_limit(params)]:
        out.append({"id": m.get("id"), "subject": _clip(m.get("subject"), SUBJECT_CLIP),
                    "from": _clip(m.get("from"), 200), "date": m.get("date"),
                    "unread": bool(m.get("unread")), "snippet": _clip(m.get("snippet"), SNIPPET_CLIP)})
    return out


def mail_list_raw(params: dict) -> list:
    prov = _provider()
    if prov == "gmail":
        return _gmail_list(params)
    if prov == "graph":
        return _graph_list(params)
    return _bridge_list(params)


# ---------------------------------------------------------------------------
# The classifier — two engines, one shape
# ---------------------------------------------------------------------------
def classify_heuristic(text: str) -> dict:
    blob = (text or "").lower()
    hits = {"urgent": [], "important": [], "spam": [], "noise": []}
    for w in URGENT_WORDS:
        if w in blob:
            hits["urgent"].append(w)
    for w in IMPORTANT_WORDS:
        if w in blob:
            hits["important"].append(w)
    for w in SPAM_WORDS:
        if w in blob:
            hits["spam"].append(w)
    urgent, important, spam = (len(hits["urgent"]), len(hits["important"]), len(hits["spam"]))
    if urgent >= 1 and urgent >= important:
        category, score = "urgent", 3 + min(2, urgent)
    elif spam >= 2 or (spam >= 1 and important == 0 and urgent == 0):
        category, score = "spam", 2 + spam
    elif important >= 1:
        category, score = "important", 2 + min(2, important)
    else:
        category, score = "noise", 1
    return {"category": category, "score": score,
            "reasons": hits[category][:5], "engine": "heuristic"}


def classify_engine(text: str) -> dict:
    """Engine switch from the config: heuristic = always offline and
    deterministic; auto = try the kernel NEURO, fall back to heuristic."""
    if TARELGO.cfg("mail_classify_engine", "heuristic") == "heuristic":
        return classify_heuristic(text)
    return classify_neuro(text)


def classify_neuro(text: str) -> dict:
    """Try the kernel's NEURO (generate_text); fall back to heuristic."""
    fn = getattr(TARELGO.ctx, "generate_text", None)
    if not callable(fn):
        result = classify_heuristic(text)
        result["note"] = "NEURO bridge not available in this kernel build — heuristic used"
        return result
    prompt = ("Classify the email as one JSON object "
              '{"category": "urgent|important|noise|spam", "score": 1-5, "reason": "brief"}. '
              "Text:\n" + _clip(text, 2000))
    try:
        raw = fn(prompt)
        data = json.loads(re.search(r"\{.*\}", str(raw), re.S).group(0))
        category = str(data.get("category") or "noise").lower()
        if category not in ("urgent", "important", "noise", "spam"):
            category = "noise"
        return {"category": category,
                "score": max(1, min(5, int(data.get("score") or 1))),
                "reasons": [_clip(data.get("reason"), 120)], "engine": "neuro"}
    except Exception:  # noqa: BLE001 — NEURO hiccup must never kill a digest
        result = classify_heuristic(text)
        result["note"] = "NEURO call failed — heuristic fallback"
        return result


def _classify_message(msg: dict) -> dict:
    blob = f"{msg.get('subject')} {msg.get('snippet')}"
    return classify_engine(blob)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def mail_list(params, run_ctx=None):
    try:
        items = mail_list_raw(params)
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["listed"] += 1
    TARELGO.audit("mail.listed", provider=_provider(), count=len(items))
    TARELGO.emit("mail.listed", {"provider": _provider(), "count": len(items)})
    return True, {"provider": _provider(), "count": len(items), "messages": items,
                  "stamp": TARELGO_MAIL_STAMP}


def mail_read(params, run_ctx=None):
    mid = str(params.get("id") or "").strip()
    if not mid:
        return False, "mail_read needs params.id (from mail_list)"
    limit = TARELGO.cfg_int("mail_body_max_chars", BODY_MAX_DEFAULT, 100, 20000)
    prov = _provider()
    try:
        if prov == "gmail":
            token = TARELGO.secret("courier_gmail_token")
            data = _http(TARELGO.ctx.http(
                "GET", f"https://gmail.googleapis.com/v1/users/me/messages/{mid}?format=full",
                headers={"Authorization": f"Bearer {token}"}, timeout=20), "gmail get")
            heads = _gmail_headers(data)
            body = _clip(data.get("snippet"), limit)
        elif prov == "graph":
            token = TARELGO.secret("courier_graph_token")
            data = _http(TARELGO.ctx.http(
                "GET", f"https://graph.microsoft.com/v1.0/me/messages/{mid}"
                       f"?$select=subject,from,receivedDateTime,isRead,body",
                headers={"Authorization": f"Bearer {token}"}, timeout=20), "graph get")
            heads = {"subject": data.get("subject"), "from": (data.get("from") or {})
                     .get("emailAddress", {}).get("address"), "date": data.get("receivedDateTime")}
            body = _clip((data.get("body") or {}).get("content"), limit)
        else:
            data = _bridge_post("/mail/read", {"id": mid, "max_chars": limit,
                                               "folder": _folder()})
            heads = {"subject": data.get("subject"), "from": data.get("from"),
                     "date": data.get("date")}
            body = _clip(data.get("body"), limit)
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["read"] += 1
    # the body NEVER lands in the audit trail — subject and sender only
    TARELGO.audit("mail.read", id=_clip(mid, 80), subject=_clip(heads.get("subject"), SUBJECT_CLIP),
                  from_=_clip(heads.get("from"), 120))
    TARELGO.emit("mail.read", {"id": _clip(mid, 80)})
    return True, {"id": _clip(mid, 80), "subject": _clip(heads.get("subject"), SUBJECT_CLIP),
                  "from": _clip(heads.get("from"), 200), "date": heads.get("date"),
                  "body": body, "clipped": len(body) >= limit}


def mail_search(params, run_ctx=None):
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "mail_search needs params.query (provider-native syntax)"
    try:
        items = mail_list_raw({"query": query, "limit": params.get("limit"),
                               "unread_only": params.get("unread_only")})
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["searched"] += 1
    TARELGO.audit("mail.searched", provider=_provider(), query=_clip(query, 100),
                  count=len(items))
    return True, {"provider": _provider(), "query": _clip(query, 200),
                  "count": len(items), "messages": items}


def mail_classify(params, run_ctx=None):
    msg = params.get("message") if isinstance(params.get("message"), dict) else None
    text = str(params.get("text") or "").strip()
    if msg is None and not text:
        return False, "mail_classify needs params.text or params.message (from mail_list)"
    if msg is not None:
        blob = f"{msg.get('subject')} {msg.get('snippet')}"
        result = classify_engine(blob)
        result["message_id"] = _clip(msg.get("id"), 80)
        result["subject"] = _clip(msg.get("subject"), SUBJECT_CLIP)
    else:
        result = classify_engine(text)
    TARELGO.stats["classified"] += 1
    TARELGO.audit("mail.classified", engine=result["engine"],
                  category=result["category"], score=result["score"])
    TARELGO.emit("mail.classified", {"category": result["category"]})
    return True, result


def mail_digest(params, run_ctx=None):
    prov = _provider()
    since = str(params.get("since") or "").strip()
    cursor = TARELGO.load_cursor(prov)
    if not since:
        since = cursor
    top_n = TARELGO.cfg_int("mail_digest_top", 8, 1, DIGEST_TOP_MAX)
    try:
        items = mail_list_raw({"limit": params.get("limit") or top_n * 2,
                               "unread_only": params.get("unread_only", True)})
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    if since:
        items = [m for m in items if str(m.get("date") or "") >= since]
    entries, spam_count = [], 0
    for m in items:
        verdict = _classify_message(m)
        if verdict["category"] == "spam":
            spam_count += 1
            continue
        entries.append({"id": _clip(m.get("id"), 80),
                        "subject": _clip(m.get("subject"), SUBJECT_CLIP),
                        "from": _clip(m.get("from"), 120), "date": m.get("date"),
                        "category": verdict["category"], "score": verdict["score"],
                        "reason": "; ".join(verdict.get("reasons") or [])[:120],
                        "snippet": _clip(m.get("snippet"), SNIPPET_CLIP)})
    entries.sort(key=lambda e: (-e["score"], str(e["date"])))
    top = entries[:top_n]
    newest = max((str(m.get("date") or "") for m in items), default="")
    if newest:
        TARELGO.save_cursor(prov, newest)
    digest_text = "\n".join(
        f"[{e['category'].upper()}] {e['subject']} — {e['from']} ({e['date']})\n  {e['snippet']}"
        for e in top) or "No new email — the inbox is calm."
    card = {"provider": prov, "since": since or None, "new_count": len(items),
            "top": top, "spam_count": spam_count,
            "digest_text": _clip(digest_text, 6000), "stamp": TARELGO_MAIL_STAMP,
            "generated_at": _now_iso()}
    TARELGO.stats["digests"] += 1
    TARELGO.audit("mail.digest", provider=prov, new=len(items), top=len(top),
                  spam=spam_count)
    TARELGO.emit("digest.ready", {"provider": prov, "new_count": len(items),
                                  "top_count": len(top), "spam_count": spam_count})
    # optional self-handoff to notify-hub (when the kernel exposes action_call)
    if TARELGO.cfg_bool("mail_digest_send", False):
        fn = getattr(TARELGO.ctx, "action_call", None)
        if callable(fn):
            try:
                fn("notify_send", {"text": _clip(digest_text, 3000),
                                   "title": f"Mail: {len(top)} important items"})
                TARELGO.stats["handoffs"] += 1
                card["handoff"] = "notify_send"
            except Exception as exc:  # noqa: BLE001
                card["handoff"] = f"failed: {type(exc).__name__}"
        else:
            card["handoff"] = "no ctx.action_call in this kernel — deliver via the Trail"
    return True, card


# ---------------------------------------------------------------------------
# The local IMAP bridge sidecar (`python main.py serve`) — stdlib imaplib
# ---------------------------------------------------------------------------
def serve(host: str = "127.0.0.1", port: int = 8799) -> None:
    """Read-only IMAP sidecar: env COURIER_IMAP_HOST/USER/PASSWORD (app pass)."""
    import os
    try:
        from fastapi import FastAPI
        import uvicorn
    except ImportError:
        raise SystemExit("bridge needs fastapi + uvicorn — pip install -r requirements-bridge.txt")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} bridge", version=PLUGIN_VERSION)

    def _connect():
        import imaplib
        host = os.environ["COURIER_IMAP_HOST"]
        user = os.environ["COURIER_IMAP_USER"]
        pwd = os.environ["COURIER_IMAP_PASSWORD"]
        conn = imaplib.IMAP4_SSL(host)
        conn.login(user, pwd)
        return conn

    @app.get("/health")
    def health():
        return {"ok": True, "plugin": PLUGIN_NAME, "brand": BRAND, "imap": "read-only"}

    @app.post("/mail/list")
    def mail_list_ep(payload: dict):
        import email
        from email.header import decode_header
        conn = _connect()
        folder = payload.get("folder") or "INBOX"
        conn.select(folder, readonly=True)
        search = '(UNSEEN)' if payload.get("unread_only") else '(ALL)'
        ids = conn.uid("search", None, search)[1][0].split()[-int(payload.get("limit", 10)):]
        out = []
        for uid in reversed(ids):
            head = conn.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])")[1]
            raw = b"".join(p[1] for p in head if isinstance(p, tuple))
            msg = email.message_from_bytes(raw)

            def dec(v):
                return "".join(
                    t.decode(c or "utf-8", "ignore") if isinstance(t, bytes) else t
                    for t, c in decode_header(v or ""))
            out.append({"id": uid.decode(), "subject": dec(msg.get("Subject")),
                        "from": dec(msg.get("From")), "date": msg.get("Date"),
                        "unread": True, "snippet": ""})
        conn.logout()
        return {"messages": out}

    @app.post("/mail/read")
    def mail_read_ep(payload: dict):
        import email
        conn = _connect()
        conn.select(payload.get("folder") or "INBOX", readonly=True)
        head = conn.uid("fetch", payload.get("id"), "(BODY.PEEK[])")[1]
        raw = b"".join(p[1] for p in head if isinstance(p, tuple))
        msg = email.message_from_bytes(raw)
        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and not body:
                    body = part.get_payload(decode=True).decode("utf-8", "ignore")
        else:
            body = msg.get_payload(decode=True).decode("utf-8", "ignore")
        conn.logout()
        return {"subject": msg.get("Subject"), "from": msg.get("From"),
                "date": msg.get("Date"), "body": body[:int(payload.get("max_chars", 400))]}
    uvicorn.run(app, host=host, port=port, log_level="info")


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — provider "
                    f"{TARELGO.cfg('mail_provider', 'bridge-imap')}, folder "
                    f"{_folder()}, classifier {TARELGO.cfg('mail_classify_engine', 'heuristic')}, "
                    f"digest top {TARELGO.cfg_int('mail_digest_top', 8, 1, DIGEST_TOP_MAX)}, "
                    f"READ-ONLY (sending is not our job)")


def on_unload(ctx) -> None:
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
