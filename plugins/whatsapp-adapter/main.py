# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — whatsapp-adapter (free community plugin).

TarelGo AIA adapter for the WhatsApp Cloud API. Implements the kernel
transport contract:

    message.send  ->  wa_send        (text / media / buttons / list / template)
    hitl.request  ->  wa_hitl       (standalone approval, announced as buttons)
    chat.read     ->  wa_chat_read  (cached inbound traffic; Cloud API has no history)

Inbound: Meta webhook -> bridge sidecar (``python main.py serve``) -> kernel
ingest door (``on_ingest``) -> verdicts ``approve / reject / custom:<id>``.
Verdicts are attributed to the kernel journal as ``tarelgo:whatsapp:<wa_id>``.

Fail-closed: webhook signature (X-Hub-Signature-256) verified when
waba_app_secret is set; verdicts only from the allowlisted admin ids;
secrets only in the kernel secrets store; audit lines to data/plugins/.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from collections import deque

PLUGIN_NAME = "whatsapp-adapter"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"                      # the one and only brand prefix
GRAPH_HOST = "graph.facebook.com"

TEXT_LIMIT = 4096                      # WhatsApp text body limit
BUTTONS_MAX = 3                        # interactive button limit
BUTTON_TITLE_MAX = 20                  # interactive button title limit
BUTTON_ID_MAX = 256                    # interactive button id limit
LIST_SECTIONS_MAX = 10                 # list sections limit
LIST_ROWS_TOTAL_MAX = 10               # list rows total limit
LIST_SECTION_TITLE_MAX = 24            # list section title limit
LIST_ROW_TITLE_MAX = 24                # list row title limit
MEDIA_TYPES = ("image", "document", "video", "audio", "sticker")

VERDICT_RE = re.compile(r"^tarelgo:(approve|reject|custom):(.+)$", re.IGNORECASE)
COMMAND_RE = re.compile(r"^(approve|reject|одобрить|отклонить)\s+(\d+)$", re.IGNORECASE)

BACKOFF_S = (1.0, 2.0, 4.0, 8.0)       # exponential ladder for 429/5xx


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
        self.verdict_source = f"{BRAND}:{platform}"      # by="tarelgo:whatsapp:7900..."
        self.event_ns = f"custom.{BRAND}.{platform}"     # custom.tarelgo.whatsapp.*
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
        """One API call through ctx.http with 429/5xx exponential backoff.

        Returns {ok, status, json, text, error}. Meta's Retry-After header is
        not exposed by ctx.http (it returns status/text/error only), so the
        ladder BACKOFF_S is used instead — deliberately conservative.
        """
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
            return last  # other 4xx: caller decides (token refresh, quotas...)
        return last

    # -- verdict path -------------------------------------------------------------
    def allowed_ids(self, cfg_key: str) -> set:
        raw = self.cfg(cfg_key, "")
        return {p.strip().lstrip("+") for p in raw.replace(" ", "").split(",") if p.strip().lstrip("+")}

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


TARELGO = TarelgoHub(PLUGIN_NAME, "whatsapp")


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Payload builders (pure — unit-testable, no network)
# ---------------------------------------------------------------------------
def build_text_payload(to: str, text: str, preview_url: bool = False, reply_to=None):
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
               "to": to, "type": "text",
               "text": {"preview_url": bool(preview_url), "body": _clip(text, TEXT_LIMIT)}}
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    return payload, None


def build_buttons_payload(to: str, body_text: str, buttons, reply_to=None,
                          header=None, footer=None):
    """Interactive buttons: <=3 buttons, title <=20 chars, id <=256 chars."""
    if not buttons:
        return None, "buttons list is empty"
    if len(buttons) > BUTTONS_MAX:
        return None, f"WhatsApp allows at most {BUTTONS_MAX} buttons, got {len(buttons)}"
    reply = []
    for btn in buttons:
        title = _clip((btn.get("title") or "").strip(), BUTTON_TITLE_MAX)
        bid = _clip((btn.get("id") or "").strip(), BUTTON_ID_MAX)
        if not title or not bid:
            return None, "each button needs non-empty id and title"
        reply.append({"type": "reply", "reply": {"id": bid, "title": title}})
    interactive = {"type": "button", "body": {"text": _clip(body_text, TEXT_LIMIT)},
                   "action": {"buttons": reply}}
    if header:
        interactive["header"] = header
    if footer:
        interactive["footer"] = {"text": _clip(footer, 60)}
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
               "to": to, "type": "interactive", "interactive": interactive}
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    return payload, None


def build_list_payload(to: str, body_text: str, listing, reply_to=None,
                       header=None, footer=None):
    """Interactive list: <=10 sections, <=10 rows total, button title <=20."""
    if not isinstance(listing, dict):
        return None, "list must be {button, sections: [...]}"
    sections = listing.get("sections") or []
    if not sections or len(sections) > LIST_SECTIONS_MAX:
        return None, f"list needs 1..{LIST_SECTIONS_MAX} sections"
    total = 0
    out_sections = []
    for sec in sections:
        rows = []
        for row in (sec.get("rows") or []):
            total += 1
            if total > LIST_ROWS_TOTAL_MAX:
                return None, f"list rows total limit is {LIST_ROWS_TOTAL_MAX}"
            rows.append({"id": _clip(row.get("id"), 200),
                         "title": _clip(row.get("title"), LIST_ROW_TITLE_MAX),
                         "description": _clip(row.get("description"), 72)})
        if not rows:
            return None, "each list section needs at least one row"
        out_sections.append({"title": _clip(sec.get("title"), LIST_SECTION_TITLE_MAX),
                             "rows": rows})
    interactive = {"type": "list",
                   "body": {"text": _clip(body_text, TEXT_LIMIT)},
                   "action": {"button": _clip(listing.get("button") or "Menu", BUTTON_TITLE_MAX),
                              "sections": out_sections}}
    if header:
        interactive["header"] = header
    if footer:
        interactive["footer"] = {"text": _clip(footer, 60)}
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
               "to": to, "type": "interactive", "interactive": interactive}
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    return payload, None


def build_media_payload(to: str, media, reply_to=None):
    mtype = (media.get("type") or "").lower()
    if mtype not in MEDIA_TYPES:
        return None, f"media.type must be one of {MEDIA_TYPES}"
    slot = {"link": media.get("link") or ""}
    if media.get("caption"):
        slot["caption"] = _clip(media.get("caption"), 1024)
    if mtype == "document" and media.get("filename"):
        slot["filename"] = _clip(media.get("filename"), 200)
    if media.get("id"):
        slot = {"id": media.get("id")}
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
               "to": to, "type": mtype, mtype: slot}
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    return payload, None


def build_template_payload(to: str, tpl, reply_to=None):
    name = (tpl.get("name") or "").strip()
    if not name:
        return None, "template.name is required (templates are mandatory outside the 24h window)"
    template = {"name": name, "language": {"code": tpl.get("language") or "en"}}
    if tpl.get("components"):
        template["components"] = tpl.get("components")
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
               "to": to, "type": "template", "template": template}
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    return payload, None


def hitl_card(ap: dict):
    """HITL card body + tarelgo-prefixed Approve/Reject buttons."""
    aid = ap.get("id")
    body = (f"{BRAND} AIA · требуется решение\n"
            f"#{aid} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id') or '-'}\n\n"
            f"{(ap.get('prompt') or '')[:1500]}\n\n"
            f"expires: {ap.get('expires_at') or '-'}")
    buttons = [{"id": f"tarelgo:approve:{aid}", "title": "✅ Approve"},
               {"id": f"tarelgo:reject:{aid}", "title": "❌ Reject"}]
    return body, buttons


# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------
def verify_signature(raw: str, signature: str, secret: str):
    """Meta X-Hub-Signature-256 check — enforced only when the secret is set."""
    if not secret:
        return True, "signature check disabled (no waba_app_secret set)"
    expected = "sha256=" + hmac.new(secret.encode(), (raw or "").encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(expected, (signature or "").strip()):
        return True, "ok"
    return False, "signature mismatch"


def verify_challenge(query: dict, verify_token: str):
    """Meta GET verification (bridge sidecar): echo hub.challenge on match."""
    mode = (query.get("hub.mode") or "").strip()
    token = (query.get("hub.verify_token") or "").strip()
    challenge = (query.get("hub.challenge") or "").strip()
    if mode == "subscribe" and token and verify_token and hmac.compare_digest(token, verify_token):
        return True, challenge
    return False, "bad hub.mode/verify_token"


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
def _api_url() -> str:
    version = TARELGO.cfg("waba_api_version", "v21.0")
    number_id = TARELGO.cfg("waba_number_id")
    return f"https://{GRAPH_HOST}/{version}/{number_id}/messages"


def send_payload(payload: dict, action: str = "message.send"):
    """POST one payload to the Cloud API. Returns (message_id, error)."""
    token = TARELGO.secret("waba_access_token")
    if not token:
        return None, "no token — set the waba_access_token secret on the Plugins page"
    if not TARELGO.cfg("waba_number_id"):
        return None, "no sender — set the waba_number_id config on the Plugins page"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    started = time.monotonic()
    res = TARELGO.http_json("POST", _api_url(), headers=headers,
                            body=json.dumps(payload, ensure_ascii=False), timeout=15.0, attempts=3)
    latency_ms = int((time.monotonic() - started) * 1000)
    data = res.get("json") or {}
    message_id = ((data.get("messages") or [{}])[0]).get("id", "")
    error = (data.get("error") or {})
    TARELGO.audit(action, message_id=message_id,
                  status="ok" if res.get("ok") else "error",
                  latency_ms=latency_ms, error_code=error.get("code"))
    if res.get("ok") and message_id:
        TARELGO.stats["sent"] += 1
        TARELGO.emit("message_sent", {"message_id": message_id, "latency_ms": latency_ms})
        return message_id, None
    reason = error.get("message") or res.get("error") or f"HTTP {res.get('status')}"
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
        to = TARELGO.cfg("waba_hitl_chat_id").lstrip("+")
        if not to:
            if "no-hitl-target" not in TARELGO._warned:
                TARELGO._warned.add("no-hitl-target")
                TARELGO.log("warn", "pending approval waiting — set waba_hitl_chat_id config")
            continue
        body, buttons = hitl_card(ap)
        payload, err = build_buttons_payload(to, body, buttons)
        if err:
            TARELGO.log("error", f"card build failed for #{aid}: {err}")
            continue
        mid, err = send_payload(payload, action="hitl.announce")
        if mid:
            TARELGO.seen.add(aid)
    TARELGO.seen &= ids


def _loop() -> None:
    interval = max(2.0, float(TARELGO.cfg("poll_interval", "5") or 5))
    while not TARELGO.stop.is_set():
        try:
            _announce_pending()
        except Exception as exc:  # a transport hiccup must never kill the thread
            TARELGO.log("error", f"transport loop error: {type(exc).__name__}: {exc}")
        TARELGO.stop.wait(interval)


# ---------------------------------------------------------------------------
# Inbound webhook (kernel ingest door)
# ---------------------------------------------------------------------------
def _handle_message(msg: dict) -> None:
    sender = str(msg.get("from") or "").lstrip("+")
    mid = msg.get("id") or ""
    mtype = msg.get("type") or ""
    text = ""
    reply_id = ""
    if mtype == "text":
        text = (msg.get("text") or {}).get("body") or ""
    elif mtype == "interactive":
        inner = msg.get("interactive") or {}
        reply = inner.get("button_reply") or inner.get("list_reply") or {}
        text = reply.get("title") or ""
        reply_id = reply.get("id") or ""
    TARELGO.inbound.append({"ts": int(msg.get("timestamp") or time.time()),
                            "sender": sender, "message_id": mid,
                            "type": mtype, "text": text})
    TARELGO.stats["inbound"] += 1
    TARELGO.audit("message.received", message_id=mid, sender=sender, type=mtype)
    if reply_id:
        _dispatch_verdict(parse_verdict_payload(reply_id), sender)
    elif text:
        _dispatch_verdict(parse_command_text(text), sender)


def _dispatch_verdict(parsed, sender: str) -> None:
    if not parsed:
        return
    kind, target = parsed
    if sender not in TARELGO.allowed_ids("waba_admin_ids"):
        if sender not in TARELGO._warned:
            TARELGO._warned.add(sender)
            TARELGO.log("warn", f"verdict from non-allowlisted wa_id {sender} refused")
        TARELGO.audit("verdict.refused", sender=sender, kind=kind, target=target)
        return
    if kind == "custom":
        TARELGO.audit("verdict.custom", sender=sender, target=_clip(target, 120))
        TARELGO.emit("custom_reply", {"sender": sender, "target": _clip(target, 120)})
        return
    TARELGO.apply_verdict(target, kind == "approve",
                          actor=f"{TARELGO.verdict_source}:{sender}")


def _handle_webhook(data: dict) -> None:
    for entry in data.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for msg in value.get("messages") or []:
                _handle_message(msg)
            for st in value.get("statuses") or []:
                err = (st.get("errors") or [{}])[0]
                TARELGO.audit("delivery.status", message_id=st.get("id"),
                              status=st.get("status"), error_code=err.get("code"))


def on_ingest(ctx, event) -> None:
    """Kernel ingest door: one Meta webhook delivery. Raise to reject (fail-closed)."""
    raw = event.get("raw_text") or ""
    headers = event.get("headers") or {}
    ok, reason = verify_signature(raw, headers.get("x-hub-signature-256") or "",
                                  TARELGO.secret("waba_app_secret"))
    if not ok:
        TARELGO.audit("webhook.rejected", reason=reason)
        TARELGO.log("warn", f"webhook rejected: {reason}")
        raise PermissionError(reason)
    data = event.get("json")
    if not isinstance(data, dict):
        TARELGO.audit("webhook.skipped", reason="non-json body")
        return  # Meta GET challenges are answered by the bridge, not the door
    try:
        _handle_webhook(data)
    except Exception as exc:
        TARELGO.log("error", f"webhook handling failed: {type(exc).__name__}: {exc}")
        raise  # fail-closed: 500 -> Meta retries the delivery


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.thread = threading.Thread(target=_loop, name="tarelgo-whatsapp-transport", daemon=True)
    TARELGO.thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — wa_send/wa_hitl/wa_chat_read active; "
                    "run `python main.py serve` for the Meta verification bridge")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — transport stopped, "
                    f"stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))


# ---------------------------------------------------------------------------
# Actions (contract: message.send / hitl.request / chat.read)
# ---------------------------------------------------------------------------
def action_send(params, run_ctx):
    """Action node: wa_send — the message.send contract."""
    try:
        p = dict(params or {})
        to = _clip(str(p.get("to") or TARELGO.cfg("waba_hitl_chat_id")), 32).lstrip("+")
        if not to:
            return False, "wa_send needs params.to (or the waba_hitl_chat_id config)"
        text = _fill(p.get("text"), run_ctx)
        reply_to = p.get("reply_to")
        if p.get("template"):
            payload, err = build_template_payload(to, p["template"], reply_to=reply_to)
        elif p.get("media"):
            payload, err = build_media_payload(to, p["media"], reply_to=reply_to)
        elif p.get("buttons"):
            payload, err = build_buttons_payload(to, text or "", p["buttons"],
                                                 reply_to=reply_to, header=p.get("header"),
                                                 footer=p.get("footer"))
        elif p.get("list"):
            payload, err = build_list_payload(to, text or "", p["list"], reply_to=reply_to,
                                              header=p.get("header"), footer=p.get("footer"))
        else:
            payload, err = build_text_payload(to, text or "",
                                              preview_url=bool(p.get("preview_url")),
                                              reply_to=reply_to)
        if err:
            return False, err
        mid, err = send_payload(payload, action="message.send")
        return (True, f"sent {mid}") if mid else (False, err or "send failed")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_hitl(params, run_ctx):
    """Action node: wa_hitl — the hitl.request contract (standalone approvals).
    For run-pausing HITL use the kernel's wait_approval with via="whatsapp"."""
    try:
        p = dict(params or {})
        prompt = _clip(_fill(p.get("prompt"), run_ctx) or "", 1500)
        if not prompt:
            return False, "wa_hitl needs params.prompt"
        ttl = p.get("ttl_hours", 24)
        try:
            aid = TARELGO.ctx.approval_request(prompt, ttl)
        except Exception as exc:
            return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
        to = TARELGO.cfg("waba_hitl_chat_id").lstrip("+")
        if to:
            body, buttons = hitl_card({"id": aid, "prompt": prompt,
                                       "agent_name": p.get("agent_name"),
                                       "run_id": p.get("run_id"),
                                       "expires_at": f"TTL {ttl}h"})
            payload, err = build_buttons_payload(to, body, buttons)
            if not err:
                send_payload(payload, action="hitl.request")
        TARELGO.seen.add(aid)
        return True, f"approval #{aid} created and announced in WhatsApp"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_chat_read(params, run_ctx):
    """Action node: wa_chat_read — the chat.read contract. The Cloud API has no
    history endpoint, so this returns the adapter's cached inbound traffic."""
    try:
        p = dict(params or {})
        count = max(1, min(int(p.get("count") or 20), 100))
        sender = str(p.get("from") or p.get("chat") or "").lstrip("+") or None
        items = [m for m in TARELGO.inbound if sender is None or m["sender"] == sender]
        items = items[-count:]
        if not items:
            return True, ("cache empty — inbound traffic appears here once the "
                          "webhook bridge is live and users message the bot")
        lines = [f"[{time.strftime('%Y-%m-%d %H:%M', time.localtime(m['ts']))}] "
                 f"{m['sender']}: {_clip(m['text'] or m['type'], 200)}" for m in items]
        return True, "\n".join(lines)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Webhook bridge (sidecar) — Meta must GET-verify the callback URL by echoing
# hub.challenge, which the kernel ingest door cannot answer (JSON only).
#
#   pip install -r requirements-bridge.txt
#   TARELGO_BRIDGE_VERIFY_TOKEN=... TARELGO_BRIDGE_INGEST_URL=... \
#       python main.py serve --host 127.0.0.1 --port 8077
#
# Point the Meta App dashboard callback URL at http://<host>:8077/webhook/whatsapp.
# ---------------------------------------------------------------------------
def forward_to_ingest(raw_body: bytes, headers: dict):
    """Forward one raw Meta delivery into the kernel ingest door."""
    import httpx  # lazy — only the bridge needs it
    url = os.environ.get("TARELGO_BRIDGE_INGEST_URL", "").strip()
    if not url:
        return False, "TARELGO_BRIDGE_INGEST_URL env is not set"
    forward = {"Content-Type": headers.get("content-type") or "application/json",
               "X-Hub-Signature-256": headers.get("x-hub-signature-256") or ""}
    res = httpx.post(url, content=raw_body, headers=forward, timeout=10.0)
    return 200 <= res.status_code < 300, f"HTTP {res.status_code}"


def serve(host: str = "127.0.0.1", port: int = 8077) -> None:
    try:
        from fastapi import FastAPI, Request, Response
        import uvicorn
    except Exception:
        raise SystemExit("bridge needs fastapi + uvicorn + httpx — "
                         "pip install -r requirements-bridge.txt")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} bridge", version=PLUGIN_VERSION)

    @app.get("/webhook/whatsapp")
    def verify(request: Request):
        ok, value = verify_challenge(dict(request.query_params),
                                     os.environ.get("TARELGO_BRIDGE_VERIFY_TOKEN", "").strip())
        return Response(content=value, status_code=200 if ok else 403, media_type="text/plain")

    @app.post("/webhook/whatsapp")
    async def receive(request: Request):
        raw = await request.body()
        headers = {k.lower(): v for k, v in request.headers.items()}
        ok, detail = forward_to_ingest(raw, headers)
        if not ok:
            TARELGO.log("error", f"bridge forward failed: {detail}")
        return Response(content="EVENT_RECEIVED", status_code=200 if ok else 502,
                        media_type="text/plain")

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(f"{BRAND} {PLUGIN_NAME} webhook bridge")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8077)
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.host, args.port)
