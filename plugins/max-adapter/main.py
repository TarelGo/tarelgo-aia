# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — max-adapter (free community plugin).

TarelGo AIA adapter for the MAX messenger Bot API (platform-api2.max.ru).
Implements the kernel transport contract:

    message.send  ->  max_send       (text + inline_keyboard; format html|markdown)
    hitl.request  ->  max_hitl       (standalone approval, announced as buttons)
    chat.read     ->  max_chat_read  (NATIVE: GET /messages history by chat_id —
                                      the one thing WhatsApp/WeChat cannot do)

Inbound — both transports, config `transport`:
    webhook       MAX subscription points straight at the kernel ingest door
                  (no bridge needed: MAX only requires 200 within 30 s); the
                  plugin checks X-Max-Bot-Api-Secret (fail-closed) and keeps the
                  subscription alive (MAX auto-unsubscribes after 8 h of silence).
    long_polling  GET /updates with a persisted `marker` cursor in one background
                  thread — dev/fallback mode, no open ports required.

Verdicts: callback button payloads "tarelgo:approve:<id>" / "tarelgo:reject:<id>"
(or text commands "approve 12" / "reject 12") from the allowlisted admins,
attributed to the kernel journal as `tarelgo:max:<user_id>`.

Fail-closed: ingest deliveries with a missing/mismatched secret are rejected;
verdicts only from the allowlist; secrets only in the kernel secrets store;
audit lines to data/plugins/.
"""
from __future__ import annotations

import hmac
import json
import re
import threading
import time
from collections import deque

PLUGIN_NAME = "max-adapter"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"                      # the one and only brand prefix
API_BASE_DEFAULT = "https://platform-api2.max.ru"   # NOT platform-api.max.ru

TEXT_LIMIT = 4000                      # MAX text limit (not 4096!)
BUTTON_TEXT_MAX = 128                  # button text 1..128
BUTTON_PAYLOAD_MAX = 1024              # callback payload limit
BUTTON_URL_MAX = 2048                  # link button url limit
ROWS_MAX = 30                          # inline keyboard rows
PER_ROW_MAX = 7                        # buttons per row (link/open_app rows: 3)
PER_ROW_LINK_MAX = 3                   # rows containing link/open_app/request_* buttons
UPDATE_TYPES = ["message_created", "message_callback", "bot_started"]

VERDICT_RE = re.compile(r"^tarelgo:(approve|reject|custom):(.+)$", re.IGNORECASE)
COMMAND_RE = re.compile(r"^(approve|reject|одобрить|отклонить)\s+(\d+)$", re.IGNORECASE)

BACKOFF_S = (1.0, 2.0, 4.0, 8.0)       # exponential ladder for 429/5xx
ATTACH_NOT_READY = "attachment.not.ready"


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _fill(value, run_ctx):
    """Replace the {text} placeholder with the run's llm_output (kernel rule)."""
    if isinstance(value, str) and "{text}" in value and isinstance(run_ctx, dict):
        return value.replace("{text}", str(run_ctx.get("llm_output") or ""))
    return value


class TarelgoHub:
    """The single most important plugin variable — the TarelGo brand hub.

    Holds the kernel context, brand constants, the inbound cache and every
    observability primitive (event bell log, JSONL audit, event bus emit).
    """

    def __init__(self, plugin: str, platform: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.platform = platform
        self.verdict_source = f"{BRAND}:{platform}"      # by="tarelgo:max:12345"
        self.event_ns = f"custom.{BRAND}.{platform}"     # custom.tarelgo.max.*
        self.log_tag = f"[{BRAND}:{plugin}]"
        self.inbound = deque(maxlen=200)
        self.seen: set = set()                            # approval ids already announced
        self.stop = threading.Event()
        self.thread = None
        self.stats = {"sent": 0, "verdicts": 0, "errors": 0, "inbound": 0}
        self._warned: set = set()

    # -- lifecycle -----------------------------------------------------------
    def bind(self, ctx) -> None:
        self.ctx = ctx

    # -- kernel accessors ------------------------------------------------------
    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def secret(self, key: str) -> str:
        try:
            value = self.ctx.secret(key)
        except Exception:
            return ""
        return (value or "").strip()

    def api_base(self) -> str:
        return self.cfg("max_api_base", API_BASE_DEFAULT).rstrip("/")

    # -- observability ----------------------------------------------------------
    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "origin": self.brand, "plugin": self.plugin, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass  # fs disabled — audit degrades to the event bell
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}", _clip_obj(data, 6000))
        except Exception:
            pass  # event bus is optional sugar — never break the message path

    # -- http with exponential backoff -------------------------------------------
    def http_json(self, method: str, url: str, headers=None, body=None,
                  timeout: float = 15.0, attempts: int = 3) -> dict:
        """One API call through ctx.http with 429/5xx exponential backoff
        (MAX rate limits: 30 req/s per bot, 2 msg/s per chat)."""
        last = {"ok": False, "status": 0, "json": None, "text": "", "error": "not attempted"}
        for attempt in range(max(1, attempts)):
            if attempt:
                time.sleep(BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)])
            try:
                res = self.ctx.http(method, url, headers=headers or {}, body=body, timeout=timeout)
            except Exception as exc:
                last = {"ok": False, "status": 0, "json": None, "text": "",
                        "error": f"{type(exc).__name__}: {exc}"}
                continue
            status = int(res.get("status") or 0)
            text = res.get("text") or ""
            parsed = None
            if text:
                try:
                    parsed = json.loads(text)
                except Exception:
                    parsed = None
            last = {"ok": bool(res.get("ok")), "status": status, "json": parsed,
                    "text": text, "error": res.get("error")}
            if last["ok"] and status < 500:
                return last
            if status == 429 or status >= 500:
                self.log("warn", f"HTTP {status} — exponential backoff, retry {attempt + 1}/{attempts}")
                continue
            return last  # other 4xx: caller decides
        return last

    # -- verdict path -------------------------------------------------------------
    def allowed_ids(self, cfg_key: str) -> set:
        raw = self.cfg(cfg_key, "")
        return {p.strip() for p in raw.replace(" ", "").split(",") if p.strip().isdigit()}

    def apply_verdict(self, approval_id, approved: bool, actor: str):
        try:
            ok, detail = self.ctx.approval_resolve(int(approval_id), approved, by=actor)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        if ok:
            self.stats["verdicts"] += 1
        self.log("info" if ok else "warn",
                 f"verdict #{approval_id} {'APPROVE' if approved else 'REJECT'} by {actor}: {detail}")
        self.audit("hitl.verdict", approval_id=int(approval_id), approved=approved,
                   actor=actor, ok=ok, detail=_clip(detail, 200))
        self.emit("verdict", {"approval_id": int(approval_id), "approved": approved, "actor": actor})
        return ok, detail


TARELGO = TarelgoHub(PLUGIN_NAME, "max")


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Payload builders (pure — unit-testable)
# ---------------------------------------------------------------------------
def build_keyboard(buttons, per_row: int = 3):
    """Flat button list -> inline_keyboard attachment rows.

    Limits: <=30 rows, <=PER_ROW_MAX buttons per row (rows with link buttons:
    <=PER_ROW_LINK_MAX), text 1..128, payload <=1024, url <=2048.
    """
    if not buttons:
        return None, "buttons list is empty"
    rows = []
    current = []
    for btn in buttons:
        btype = (btn.get("type") or "callback").lower()
        text = (btn.get("text") or "").strip()
        if not text:
            return None, "each button needs non-empty text"
        out = {"type": btype, "text": _clip(text, BUTTON_TEXT_MAX)}
        if btype == "link":
            out["url"] = _clip(btn.get("url") or "", BUTTON_URL_MAX)
            if len(current) + 1 > PER_ROW_LINK_MAX and current:
                rows.append(current)
                current = []
        else:
            payload = btn.get("payload")
            if payload is not None:
                out["payload"] = _clip(payload, BUTTON_PAYLOAD_MAX)
            if btn.get("intent") in ("positive", "negative", "neutral"):
                out["intent"] = btn.get("intent")
        current.append(out)
        if len(current) >= max(1, min(per_row, PER_ROW_MAX)):
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    if len(rows) > ROWS_MAX:
        return None, f"inline keyboard allows at most {ROWS_MAX} rows, got {len(rows)}"
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}, None


def build_message_payload(text: str, buttons=None, fmt=None, reply_to=None,
                          notify: bool = True, per_row: int = 3):
    """NewMessageBody: text <=4000, optional format, link(reply), inline_keyboard."""
    body = {"text": _clip(text, TEXT_LIMIT), "notify": bool(notify)}
    if fmt in ("html", "markdown"):
        body["format"] = fmt
    if reply_to:
        body["link"] = {"type": "reply", "mid": reply_to}
    if buttons:
        keyboard, err = build_keyboard(buttons, per_row=per_row)
        if err:
            return None, err
        body["attachments"] = [keyboard]
    return body, None


def hitl_card(ap: dict):
    """HITL card text + tarelgo-prefixed Approve/Reject callback buttons."""
    aid = ap.get("id")
    text = (f"{BRAND} AIA · требуется решение\n"
            f"#{aid} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id') or '-'}\n\n"
            f"{(ap.get('prompt') or '')[:1500]}\n\n"
            f"expires: {ap.get('expires_at') or '-'}")
    buttons = [{"text": "✅ Одобрить", "payload": f"tarelgo:approve:{aid}", "intent": "positive"},
               {"text": "❌ Отклонить", "payload": f"tarelgo:reject:{aid}", "intent": "negative"}]
    return text, buttons


# ---------------------------------------------------------------------------
# Security + verdict parsing (pure — unit-testable)
# ---------------------------------------------------------------------------
def check_ingest_secret(secret: str, got: str) -> bool:
    """Constant-time X-Max-Bot-Api-Secret check. Fail-closed: an unset secret
    rejects everything — the adapter refuses open webhooks."""
    if not secret:
        return False
    return hmac.compare_digest(secret, (got or "").strip())


def parse_verdict_payload(payload: str):
    """"tarelgo:approve:12" -> ("approve", "12"); custom:<x> -> ("custom", "x")."""
    match = VERDICT_RE.match((payload or "").strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


def parse_command_text(text: str):
    """"approve 12" / "reject 13" / "одобрить 12" -> verdict tuple."""
    match = COMMAND_RE.match((text or "").strip())
    if not match:
        return None
    word = match.group(1).lower()
    kind = "approve" if word in ("approve", "одобрить") else "reject"
    return kind, match.group(2)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------
def send_body(chat_id: int, body: dict, action: str = "message.send"):
    """POST one NewMessageBody. Handles the async attachment pipeline:
    attachment.not.ready -> one extra retry after a pause."""
    token = TARELGO.secret("max_bot_token")
    if not token:
        return None, "no token — set the max_bot_token secret on the Plugins page"
    headers = {"Authorization": token, "Content-Type": "application/json"}
    url = f"{TARELGO.api_base()}/messages?chat_id={int(chat_id)}"
    started = time.monotonic()
    res = TARELGO.http_json("POST", url, headers=headers,
                            body=json.dumps(body, ensure_ascii=False), timeout=15.0, attempts=3)
    if ATTACH_NOT_READY in (res.get("text") or ""):
        # MAX processes uploads asynchronously — wait and retry once
        time.sleep(2.0)
        res = TARELGO.http_json("POST", url, headers=headers,
                                body=json.dumps(body, ensure_ascii=False), timeout=15.0, attempts=1)
    latency_ms = int((time.monotonic() - started) * 1000)
    data = res.get("json") or {}
    mid = ((data.get("message") or {}).get("mid")) or data.get("mid") or ""
    TARELGO.audit(action, message_id=mid, status="ok" if res.get("ok") else "error",
                  latency_ms=latency_ms, error_code=data.get("code"))
    if res.get("ok") and mid:
        TARELGO.stats["sent"] += 1
        TARELGO.emit("message_sent", {"message_id": mid, "chat_id": int(chat_id),
                                      "latency_ms": latency_ms})
        return mid, None
    reason = data.get("message") or res.get("error") or f"HTTP {res.get('status')}"
    TARELGO.stats["errors"] += 1
    return None, _clip(reason, 300)


# ---------------------------------------------------------------------------
# HITL transport (background announcer — the telegram-approval pattern)
# ---------------------------------------------------------------------------
def _announce_pending() -> None:
    try:
        pending = TARELGO.ctx.approvals_pending()
    except Exception as exc:
        TARELGO.log("warn", f"approvals_pending failed: {type(exc).__name__}: {exc}")
        return
    ids = set()
    for ap in pending or []:
        aid = ap.get("id")
        ids.add(aid)
        if aid in TARELGO.seen:
            continue
        chat_id = TARELGO.cfg("max_hitl_chat_id")
        if not chat_id:
            if "no-hitl-target" not in TARELGO._warned:
                TARELGO._warned.add("no-hitl-target")
                TARELGO.log("warn", "pending approval waiting — set max_hitl_chat_id config")
            continue
        text, buttons = hitl_card(ap)
        body, err = build_message_payload(text, buttons=buttons)
        if err:
            TARELGO.log("error", f"card build failed for #{aid}: {err}")
            continue
        mid, err = send_body(int(chat_id), body, action="hitl.announce")
        if mid:
            TARELGO.seen.add(aid)
    TARELGO.seen &= ids


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.is_set():
        try:
            fn()
        except Exception as exc:  # a transport hiccup must never kill the thread
            TARELGO.log("error", f"transport loop error: {type(exc).__name__}: {exc}")
        TARELGO.stop.wait(interval)


# ---------------------------------------------------------------------------
# Subscription management (webhook transport)
# ---------------------------------------------------------------------------
def ensure_subscription() -> None:
    """Keep the MAX webhook subscription alive: MAX auto-unsubscribes a bot
    after 8 h without successful deliveries, so the health loop re-subscribes."""
    url = TARELGO.cfg("ingest_url").strip()
    if not url:
        if "no-ingest-url" not in TARELGO._warned:
            TARELGO._warned.add("no-ingest-url")
            TARELGO.log("warn", "transport=webhook — set the ingest_url config "
                                "(full kernel ingest URL with the key from the Plugins page)")
        return
    headers = {"Authorization": TARELGO.secret("max_bot_token"),
               "Content-Type": "application/json"}
    if not headers["Authorization"]:
        TARELGO.log("error", "no max_bot_token — cannot manage subscriptions")
        return
    res = TARELGO.http_json("GET", f"{TARELGO.api_base()}/subscriptions",
                            headers=headers, timeout=10.0, attempts=2)
    if url in (res.get("text") or ""):
        return  # our subscription is alive
    sub = {"url": url, "update_types": UPDATE_TYPES}
    secret = TARELGO.secret("max_webhook_secret")
    if secret:
        sub["secret"] = secret
    started = time.monotonic()
    created = TARELGO.http_json("POST", f"{TARELGO.api_base()}/subscriptions",
                                headers=headers, body=json.dumps(sub), timeout=10.0, attempts=2)
    TARELGO.audit("subscription.ensure", status="ok" if created.get("ok") else "error",
                  latency_ms=int((time.monotonic() - started) * 1000),
                  update_types=UPDATE_TYPES)
    if created.get("ok"):
        TARELGO.log("info", "MAX webhook subscription (re)created")


# ---------------------------------------------------------------------------
# Long polling transport (dev/fallback — single thread, persisted marker)
# ---------------------------------------------------------------------------
def _marker_path():
    return TARELGO.ctx.data_path("marker.txt")


def _load_marker() -> str:
    try:
        with open(_marker_path(), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _save_marker(value) -> None:
    if value in (None, ""):
        return
    try:
        with open(_marker_path(), "w", encoding="utf-8") as fh:
            fh.write(str(value))
    except Exception:
        pass


def poll_once() -> None:
    """One GET /updates cycle. MAX limit: the ctx.http body cap is ~20 KB, so the
    default poll limit is deliberately small (5 updates)."""
    token = TARELGO.secret("max_bot_token")
    if not token:
        if "no-token" not in TARELGO._warned:
            TARELGO._warned.add("no-token")
            TARELGO.log("error", "no max_bot_token — long polling idle")
        return
    limit = max(1, min(int(TARELGO.cfg("poll_limit", "5") or 5), 50))
    url = f"{TARELGO.api_base()}/updates?timeout=20&limit={limit}&types={','.join(UPDATE_TYPES)}"
    marker = _load_marker()
    if marker:
        url += f"&marker={marker}"
    res = TARELGO.http_json("GET", url, headers={"Authorization": token}, timeout=25.0, attempts=1)
    if int(res.get("status") or 0) == 401:
        TARELGO.log("error", "401 — max_bot_token invalid or revoked (rules violation?)")
        return
    data = res.get("json") or {}
    updates = data.get("updates") or []
    for upd in updates:
        try:
            process_update(upd)
        except Exception as exc:
            TARELGO.log("error", f"update processing failed: {type(exc).__name__}: {exc}")
    if data.get("marker") is not None:
        _save_marker(data["marker"])


# ---------------------------------------------------------------------------
# Update processing (shared by webhook ingest + long polling)
# ---------------------------------------------------------------------------
def _extract_sender(upd: dict) -> str:
    callback = upd.get("callback") or {}
    user = callback.get("user") or {}
    if not user:
        user = ((upd.get("message") or {}).get("sender")) or {}
    return str(user.get("user_id") or "")


def process_update(upd: dict) -> None:
    utype = upd.get("update_type")
    if utype == "message_callback":
        payload = str(((upd.get("callback") or {}).get("payload")) or "")
        TARELGO.audit("callback.received", payload=_clip(payload, 120))
        _dispatch_verdict(parse_verdict_payload(payload), _extract_sender(upd))
    elif utype == "message_created":
        msg = upd.get("message") or {}
        body = msg.get("body") or {}
        recipient = msg.get("recipient") or {}
        text = body.get("text") or ""
        sender = str((msg.get("sender") or {}).get("user_id") or "")
        TARELGO.inbound.append({"ts": int(msg.get("timestamp") or time.time()),
                                "chat_id": recipient.get("chat_id"),
                                "chat_type": recipient.get("chat_type") or "",
                                "sender": sender, "mid": msg.get("mid") or "", "text": text})
        TARELGO.stats["inbound"] += 1
        TARELGO.audit("message.received", mid=msg.get("mid"), sender=sender,
                      chat_id=recipient.get("chat_id"), chat_type=recipient.get("chat_type"))
        _dispatch_verdict(parse_command_text(text), sender)


def _dispatch_verdict(parsed, sender: str) -> None:
    if not parsed:
        return
    kind, target = parsed
    if sender not in TARELGO.allowed_ids("max_admin_user_ids"):
        if sender not in TARELGO._warned:
            TARELGO._warned.add(sender)
            TARELGO.log("warn", f"verdict from non-allowlisted user_id {sender} refused")
        TARELGO.audit("verdict.refused", sender=sender, kind=kind, target=target)
        return
    if kind == "custom":
        TARELGO.audit("verdict.custom", sender=sender, target=_clip(target, 120))
        TARELGO.emit("custom_reply", {"sender": sender, "target": _clip(target, 120)})
        return
    approved = kind == "approve"
    actor = f"{TARELGO.verdict_source}:{sender}"
    ok, detail = TARELGO.apply_verdict(target, approved, actor=actor)
    # second message, telegram-approval style: one verdict, then the outcome
    chat_id = TARELGO.cfg("max_hitl_chat_id")
    if ok and chat_id:
        label = "✅ APPROVE" if approved else "❌ REJECT"
        body, err = build_message_payload(f"#{target} {label} -> {detail}")
        if not err:
            send_body(int(chat_id), body, action="hitl.outcome")


def on_ingest(ctx, event) -> None:
    """Kernel ingest door: one MAX webhook delivery. Raise to reject (fail-closed)."""
    headers = event.get("headers") or {}
    if not check_ingest_secret(TARELGO.secret("max_webhook_secret"),
                               headers.get("x-max-bot-api-secret") or ""):
        TARELGO.audit("webhook.rejected", reason="secret unset or mismatch")
        TARELGO.log("warn", "webhook rejected: X-Max-Bot-Api-Secret unset or mismatch")
        raise PermissionError("x-max-bot-api-secret check failed")
    upd = event.get("json")
    if not isinstance(upd, dict) or not upd.get("update_type"):
        TARELGO.audit("webhook.skipped", reason="not an update object")
        return
    try:
        process_update(upd)
    except Exception as exc:
        TARELGO.log("error", f"webhook handling failed: {type(exc).__name__}: {exc}")
        raise  # fail-closed: 500 -> MAX retries the delivery


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    transport = TARELGO.cfg("transport", "webhook").lower()
    if transport == "long_polling":
        TARELGO.thread = threading.Thread(target=_loop, args=(2.0, poll_once),
                                          name="tarelgo-max-longpoll", daemon=True)
        mode = "long polling GET /updates (dev/fallback, no open ports)"
    else:
        TARELGO.thread = threading.Thread(
            target=_loop,
            args=(max(30.0, float(TARELGO.cfg("health_interval", "300") or 300)), ensure_subscription),
            name="tarelgo-max-subscription-health", daemon=True)
        mode = "webhook -> kernel ingest door (subscription health loop)"
        # first ensure runs inside the thread right after start — on_load must
        # never risk the 15 s kernel hook timeout on a dead network
    TARELGO.thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — transport={transport} "
                    f"({mode}); max_send/max_hitl/max_chat_read active")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — transport stopped, stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))


# ---------------------------------------------------------------------------
# Actions (contract: message.send / hitl.request / chat.read)
# ---------------------------------------------------------------------------
def action_send(params, run_ctx):
    """Action node: max_send — the message.send contract.
    Text + inline_keyboard (v1). Media uploads are two-step (POST /uploads ->
    token) and need binary transport; see README roadmap."""
    try:
        p = dict(params or {})
        chat_id = p.get("chat_id") or TARELGO.cfg("max_hitl_chat_id")
        if not chat_id:
            return False, "max_send needs params.chat_id (or the max_hitl_chat_id config)"
        text = _fill(p.get("text"), run_ctx)
        if not text and not p.get("buttons"):
            return False, "max_send needs text or buttons"
        body, err = build_message_payload(text or "", buttons=p.get("buttons"),
                                          fmt=p.get("format"), reply_to=p.get("reply_to"),
                                          notify=p.get("notify", True))
        if err:
            return False, err
        mid, err = send_body(int(chat_id), body, action="message.send")
        return (True, f"sent {mid}") if mid else (False, err or "send failed")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_hitl(params, run_ctx):
    """Action node: max_hitl — the hitl.request contract (standalone approvals).
    For run-pausing HITL use the kernel's wait_approval with via="max"."""
    try:
        p = dict(params or {})
        prompt = _clip(_fill(p.get("prompt"), run_ctx) or "", 1500)
        if not prompt:
            return False, "max_hitl needs params.prompt"
        ttl = p.get("ttl_hours", 24)
        try:
            aid = TARELGO.ctx.approval_request(prompt, ttl)
        except Exception as exc:
            return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
        chat_id = TARELGO.cfg("max_hitl_chat_id")
        if chat_id:
            text, buttons = hitl_card({"id": aid, "prompt": prompt,
                                       "agent_name": p.get("agent_name"),
                                       "run_id": p.get("run_id"),
                                       "expires_at": f"TTL {ttl}h"})
            body, err = build_message_payload(text, buttons=buttons)
            if not err:
                send_body(int(chat_id), body, action="hitl.request")
        TARELGO.seen.add(aid)
        return True, f"approval #{aid} created and announced in MAX"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_chat_read(params, run_ctx):
    """Action node: max_chat_read — the chat.read contract. MAX can do what
    WhatsApp/WeChat cannot: native history via GET /messages?chat_id=..."""
    try:
        p = dict(params or {})
        chat_id = p.get("chat_id") or TARELGO.cfg("max_hitl_chat_id")
        if not chat_id:
            return False, "max_chat_read needs params.chat_id (or the max_hitl_chat_id config)"
        token = TARELGO.secret("max_bot_token")
        if not token:
            return False, "no token — set the max_bot_token secret"
        count = max(1, min(int(p.get("count") or 20), 50))
        url = f"{TARELGO.api_base()}/messages?chat_id={int(chat_id)}&limit={count}"
        started = time.monotonic()
        res = TARELGO.http_json("GET", url, headers={"Authorization": token},
                                timeout=15.0, attempts=2)
        TARELGO.audit("chat.read", chat_id=int(chat_id),
                      status="ok" if res.get("ok") else "error",
                      latency_ms=int((time.monotonic() - started) * 1000))
        data = res.get("json") or {}
        messages = data.get("messages") or []
        if not messages:
            return True, "history empty (or the bot has no access to this chat)"
        lines = []
        for m in reversed(messages):
            body = m.get("body") or {}
            sender = str(((m.get("sender") or {}).get("user_id")) or "?")
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.get("timestamp") or 0))
            lines.append(f"[{ts}] {sender}: {_clip(body.get('text') or '(attachment)', 200)}")
        return True, "\n".join(lines)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
