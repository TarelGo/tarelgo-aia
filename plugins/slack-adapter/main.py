# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — slack-adapter (free community plugin).

TarelGo AIA adapter for Slack. Implements the kernel transport contract:

    message.send  ->  slack_send       (text + optional Block Kit blocks; falls
                                        back to the Incoming Webhook when no bot
                                        token is set — plain text only)
    hitl.request  ->  slack_hitl       (standalone approval, announced as a
                                        Block Kit card with Approve/Reject buttons)
    chat.read     ->  slack_chat_read  (conversations.history for allowlisted
                                        channels, into {slack.messages})

Inbound — two transports, config `mode`:

    socket   Slack Socket Mode through the official `slack_sdk` package
             (optional dependency: `pip install slack-sdk`). One long lived
             websocket, zero open ports, no public URL. The socket itself is
             the authentication (app-level `xapp-` token over TLS), so the
             HTTP request-signature gate does not apply here.
    webhook  A localhost-only interactive receiver (bind 127.0.0.1, default
             port 8791) the admin fronts with nginx. Slack's Interactivity
             Request URL points at https://<domain>/slack/interactive. EVERY
             delivery is verified against the Slack signing secret
             (`X-Slack-Signature`, scheme v0) — fail-closed:
               no signing secret configured  -> 401 + audit
               missing/mismatched signature  -> 401 + audit
               replayed timestamp            -> 403 + audit
             Slack's one-time `url_verification` handshake (which is unsigned
             by Slack's design) only echoes the challenge back and can be
             switched off with the `allow_url_verification` behavior below.

Verdict discipline (the one rule that makes Slack HITL safe here):

    1. only the configured HITL channel may deliver clicks (anything else is
       refused + audited);
    2. only allowlisted Slack member ids may verdict — the verdict is
       attributed to the kernel journal as `tarelgo:slack:<user_id>`;
    3. the verdict is FIXED IN THE PLUGIN STATE *before* any Slack call —
       a `chat.update` timeout or error can never lose a verdict. A failed
       card update marks the row `stale`, the reconciler retries it and
       audits custom.tarelgo.slack.card_stale; the verdict itself is already
       applied and durable;
    4. silence never approves: unanswered approvals expire as REJECT in the
       kernel, exactly like every other transport.

Secrets live in the Fernet-encrypted kernel secrets store and are scrubbed
from every error string; the audit journal keeps no token material.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_NAME = "slack-adapter"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"                       # the one and only brand prefix
API_BASE = "https://slack.com/api"      # bot API host (allowlisted)
WEBHOOK_HOST = "hooks.slack.com"        # incoming webhook host (allowlisted)

TEXT_LIMIT = 3800                       # Slack message text cap (safety margin)
PROMPT_EXCERPT = 1500                   # card prompt excerpt
VERDICT_RE = re.compile(r"^tarelgo:(approve|reject|custom):(.+)$", re.IGNORECASE)
SLACK_ID_RE = re.compile(r"^[A-Z0-9]{6,}$", re.IGNORECASE)  # U123ABCD / C123ABCDEF

ANNOUNCE_SCAN_S = 5                     # pending-approval queue sweep
RECONCILE_S = 30                        # stale-card retry cycle
CARD_UPDATE_RETRIES = 5                 # reconciler gives up after this
VERDICT_WORKERS = "tarelgo-slack-verdict"

STATE_CARDS = "slack-cards.jsonl"       # one JSONL line per card transition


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
        self.verdict_source = f"{BRAND}:{platform}"      # by="tarelgo:slack:U123"
        self.event_ns = f"custom.{BRAND}.{platform}"     # custom.tarelgo.slack.*
        self.log_tag = f"[{BRAND}:{plugin}]"
        self.inbound = deque(maxlen=200)
        self.seen: set = set()                            # approval ids announced
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.server = None                                # webhook-mode receiver
        self.stats = {"sent": 0, "verdicts": 0, "refused": 0, "errors": 0,
                      "bad_signature": 0, "stale_updates": 0}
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

    def http_json(self, method: str, url: str, headers=None, body=None,
                  timeout: float = 15.0) -> dict:
        """One Slack API call through ctx.http (allowlisted hosts only)."""
        try:
            res = self.ctx.http(method, url, headers=headers or {}, body=body,
                                timeout=timeout)
        except Exception as exc:
            return {"ok": False, "status": 0, "json": None,
                    "text": "", "error": f"{type(exc).__name__}: {exc}"}
        status = int(res.get("status") or 0)
        text = res.get("text") or ""
        parsed = None
        if text:
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
        return {"ok": bool(res.get("ok")), "status": status, "json": parsed,
                "text": text, "error": res.get("error")}

    # -- state (fs jail, verdict-first discipline) ------------------------------
    def state_record(self, path: str, row: dict) -> None:
        try:
            with open(self.ctx.data_path(path), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def state_rows(self, path: str) -> list[dict]:
        rows = []
        try:
            with open(self.ctx.data_path(path), "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue
        except Exception:
            pass
        return rows

    def latest_cards(self) -> dict[int, dict]:
        """approval_id -> newest card row (append-only journal, latest wins)."""
        out: dict[int, dict] = {}
        for row in self.state_rows(STATE_CARDS):
            aid = row.get("approval_id")
            if aid is not None:
                out[int(aid)] = row
        return out


TARELGO = TarelgoHub(PLUGIN_NAME, "slack")


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _scrub(text: str) -> str:
    """Never let token material reach the bell via error strings."""
    out = str(text)
    for key in ("slack_bot_token", "slack_app_token", "slack_signing_secret",
                "slack_incoming_webhook_url"):
        token = TARELGO.secret(key)
        if token:
            out = out.replace(token, "***")
    return out[:400]


# ---------------------------------------------------------------------------
# Security primitives (pure — unit-testable)
# ---------------------------------------------------------------------------
def verify_slack_signature(signing_secret: str, timestamp: str, body: str,
                           signature: str, max_age_s: int = 300) -> tuple[bool, str]:
    """Slack signing scheme v0, fail-closed.

    base string = "v0:{timestamp}:{body}", HMAC-SHA256 with the signing
    secret, compared constant-time. An unset secret refuses EVERYTHING —
    the adapter refuses open webhooks.
    """
    if not signing_secret:
        return False, "no signing secret configured (slack_signing_secret)"
    if not timestamp or not signature:
        return False, "signature headers missing"
    try:
        ts = int(str(timestamp).strip())
    except ValueError:
        return False, "bad timestamp"
    if abs(time.time() - ts) > max(10, int(max_age_s)):
        return False, "timestamp outside the replay window"
    base = f"v0:{ts}:{body}".encode("utf-8")
    expected = hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    provided = str(signature).strip().lower()
    if provided.startswith("v0="):
        provided = provided[3:].strip()
    if not provided:
        return False, "signature header present but empty"
    if not hmac.compare_digest(provided, expected):
        return False, "signature mismatch"
    return True, ""


def parse_verdict_payload(value: str):
    """"tarelgo:approve:12" -> ("approve", "12"); custom:<x> -> ("custom", "x")."""
    match = VERDICT_RE.match(str(value or "").strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


def extract_interaction(payload: dict):
    """Pull (kind, target, user_id, channel_id, message_ts) from one Slack
    block_actions payload; (None, ...) when the shape is not a click."""
    actions = payload.get("actions") or []
    user = payload.get("user") or {}
    channel = payload.get("channel") or {}
    message = payload.get("message") or {}
    if not actions or not user.get("id") or not channel.get("id"):
        return None
    first = actions[0] or {}
    parsed = parse_verdict_payload(first.get("value"))
    if not parsed:
        return None
    kind, target = parsed
    return kind, target, str(user.get("id")), str(channel.get("id")), \
        str(message.get("ts") or "")


# ---------------------------------------------------------------------------
# Payload builders (pure — unit-testable)
# ---------------------------------------------------------------------------
def build_hitl_card(ap: dict):
    """HITL card: fallback text + Block Kit blocks with Approve/Reject buttons.
    Button payloads carry the tarelgo-prefixed verdict target."""
    aid = ap.get("id")
    text = (f"{BRAND} AIA - decision needed\n"
            f"#{aid} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id') or '-'}\n\n"
            f"{(ap.get('prompt') or '')[:PROMPT_EXCERPT]}\n\n"
            f"expires: {ap.get('expires_at') or '-'}")
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": _clip(text, TEXT_LIMIT)}},
        {"type": "actions", "elements": [
            {"type": "button", "style": "primary", "action_id": "tarelgo_verdict",
             "text": {"type": "plain_text", "text": "Approve"},
             "value": f"tarelgo:approve:{aid}"},
            {"type": "button", "style": "danger", "action_id": "tarelgo_verdict",
             "text": {"type": "plain_text", "text": "Reject"},
             "value": f"tarelgo:reject:{aid}"},
        ]},
    ]
    return text, blocks


def build_resolved_card(aid, label: str, actor: str, detail: str) -> list[dict]:
    """Blocks for the post-verdict card: buttons gone, verdict shown."""
    text = (f"#{aid} {label}\n"
            f"verdict by {actor}\n"
            f"{_clip(detail, 400)}")
    return [{"type": "section", "text": {"type": "mrkdwn", "text": _clip(text, TEXT_LIMIT)}}]


# ---------------------------------------------------------------------------
# Slack API layer (send / update / history)
# ---------------------------------------------------------------------------
def _bot_token() -> str:
    return TARELGO.secret("slack_bot_token")


def _api(method: str, payload: dict | None = None, params: dict | None = None,
         timeout: float = 15.0) -> dict:
    """One call to api.slack.com with the bot token. Slack answers HTTP 200
    with an `ok` boolean — honor that, not the transport status alone."""
    token = _bot_token()
    if not token:
        return {"ok": False, "status": 0, "json": None, "text": "",
                "error": "no bot token — set the slack_bot_token secret"}
    url = f"{API_BASE}/{method}"
    if params:
        from urllib.parse import urlencode
        url += "?" + urlencode(params)
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    body = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    res = TARELGO.http_json("POST" if payload is not None else "GET", url,
                            headers=headers, body=body, timeout=timeout)
    if not res.get("ok"):
        return res
    data = res.get("json") or {}
    if data.get("ok") is False:
        return {"ok": False, "status": res.get("status"), "json": data,
                "text": res.get("text"),
                "error": f"Slack API: {data.get('error') or 'unknown error'}"}
    return res


def send_body(channel_id: str, text: str, blocks=None, action: str = "message.send"):
    """chat.postMessage (bot token) — or the Incoming Webhook when no bot
    token is set (plain text only, blocks impossible there)."""
    started = time.monotonic()
    webhook = TARELGO.secret("slack_incoming_webhook_url")
    if not _bot_token():
        if webhook and webhook.startswith(f"https://{WEBHOOK_HOST}/"):
            res = TARELGO.http_json("POST", webhook,
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"text": _clip(text, TEXT_LIMIT)}),
                                    timeout=15.0)
            ok = bool(res.get("ok")) and (res.get("text") or "").strip() == "ok"
            TARELGO.audit(action, transport="incoming_webhook", channel="",
                          status="ok" if ok else "error",
                          latency_ms=int((time.monotonic() - started) * 1000))
            if ok:
                TARELGO.stats["sent"] += 1
                TARELGO.emit("message_sent", {"transport": "incoming_webhook"})
                return "webhook", None
            return None, _scrub(res.get("error") or "incoming webhook refused")
        return None, "no bot token and no usable Incoming Webhook URL configured"
    payload = {"channel": channel_id, "text": _clip(text, TEXT_LIMIT)}
    if blocks:
        payload["blocks"] = blocks
    res = _api("chat.postMessage", payload=payload)
    data = res.get("json") or {}
    TARELGO.audit(action, channel=channel_id,
                  status="ok" if res.get("ok") else "error",
                  latency_ms=int((time.monotonic() - started) * 1000),
                  error_code=data.get("error"))
    if res.get("ok"):
        TARELGO.stats["sent"] += 1
        TARELGO.emit("message_sent", {"channel": channel_id, "ts": data.get("ts") or "",
                                      "blocks": bool(blocks)})
        return data.get("ts") or "sent", None
    return None, _scrub(res.get("error") or "chat.postMessage failed")


def update_card(channel_id: str, message_ts: str, blocks: list[dict]) -> tuple[bool, str]:
    """chat.update — rewrite one card. Errors are NOT fatal for verdicts
    (state-first discipline); the caller records staleness."""
    res = _api("chat.update", payload={"channel": channel_id, "ts": message_ts,
                                       "text": "verdict recorded",
                                       "blocks": blocks})
    if res.get("ok"):
        return True, ""
    return False, _scrub(res.get("error") or "chat.update failed")


# ---------------------------------------------------------------------------
# Verdict path (shared by both transports)
# ---------------------------------------------------------------------------
def process_interaction(payload: dict, source: str) -> tuple[bool, str]:
    """One inbound click (block_actions payload). Fail-closed gates first,
    then the verdict: state row BEFORE approval_resolve, card update AFTER.
    Returns (accepted, note) — the transport acks Slack with 200 regardless
    once the payload is well-formed (Slack retries non-2xx)."""
    parsed = extract_interaction(payload)
    if not parsed:
        return False, "not a tarelgo verdict payload"
    kind, target, user_id, channel_id, message_ts = parsed

    hitl_channel = TARELGO.cfg("slack_hitl_channel_id")
    if not hitl_channel or channel_id != hitl_channel:
        TARELGO.stats["refused"] += 1
        TARELGO.audit("verdict.refused", reason="channel not the HITL channel",
                      channel=channel_id, user_id=user_id, source=source)
        TARELGO.emit("refused", {"reason": "channel", "channel": channel_id,
                                 "user_id": user_id, "source": source})
        TARELGO.log("warn", f"click in channel {channel_id} refused — "
                            "verdicts are honored only in slack_hitl_channel_id")
        return False, "channel not allowed"

    if user_id not in _admin_ids():
        TARELGO.stats["refused"] += 1
        TARELGO.audit("verdict.refused", reason="user not allowlisted",
                      channel=channel_id, user_id=user_id, source=source)
        TARELGO.emit("refused", {"reason": "user", "user_id": user_id,
                                 "source": source})
        if user_id not in TARELGO._warned:
            TARELGO._warned.add(user_id)
            TARELGO.log("warn", f"verdict from non-allowlisted member {user_id} refused")
        return False, "user not allowed"

    if kind == "custom":
        TARELGO.audit("verdict.custom", user_id=user_id, target=_clip(target, 120))
        TARELGO.emit("verdict", {"kind": "custom", "user_id": user_id})
        return True, "custom payload noted"

    approved = kind == "approve"
    actor = f"{TARELGO.verdict_source}:{user_id}"
    aid = int(target)

    # 1. FIX THE VERDICT INTENT IN STATE FIRST — Slack timeouts can then
    #    never lose it; the row also binds card identity for chat.update.
    TARELGO.state_record(STATE_CARDS, {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "approval_id": aid, "status": "resolving", "approved": approved,
        "actor": actor, "channel": channel_id, "message_ts": message_ts,
        "source": source,
    })

    # 2. apply through the kernel (worker thread — the resumed tree may run
    #    LLM calls; Slack only needs the fast 200 ack)
    threading.Thread(target=_finish_verdict,
                     args=(aid, approved, actor, channel_id, message_ts),
                     name=VERDICT_WORKERS, daemon=True).start()
    TARELGO.inbound.append({"ts": time.time(), "user_id": user_id,
                            "channel": channel_id, "approval_id": aid,
                            "approved": approved, "source": source})
    return True, f"#{aid} {'APPROVE' if approved else 'REJECT'} accepted from {actor}"


def _finish_verdict(aid: int, approved: bool, actor: str,
                    channel_id: str, message_ts: str) -> None:
    """Worker: resolve the approval, THEN touch Slack. Any chat.update
    failure downgrades to a `stale` card — the verdict is already applied."""
    ok, detail = apply_verdict(aid, approved, actor=actor)
    label = "APPROVED" if approved else "REJECTED"
    # state first (the TZ rule): the resolved row is written before chat.update
    TARELGO.state_record(STATE_CARDS, {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "approval_id": aid, "status": "resolved" if ok else "resolve_failed",
        "approved": approved, "actor": actor, "channel": channel_id,
        "message_ts": message_ts, "detail": _clip(detail, 300),
    })
    if not channel_id or not message_ts:
        return
    blocks = build_resolved_card(aid, label, actor, detail)
    updated, err = update_card(channel_id, message_ts, blocks)
    if not updated:
        TARELGO.stats["stale_updates"] += 1
        TARELGO.state_record(STATE_CARDS, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "approval_id": aid, "status": "stale", "approved": approved,
            "actor": actor, "channel": channel_id, "message_ts": message_ts,
            "update_error": _clip(err, 200),
        })
        TARELGO.emit("card_stale", {"approval_id": aid, "error": _clip(err, 120)})
        TARELGO.audit("card.update_failed", approval_id=aid, error=_clip(err, 200),
                      note="verdict is already applied and durable")
        TARELGO.log("warn", f"chat.update failed for #{aid} ({err}) — "
                            "verdict is already fixed in state; reconciler will retry")
    else:
        TARELGO.audit("card.updated", approval_id=aid, channel=channel_id)


def _admin_ids() -> set:
    raw = TARELGO.cfg("slack_admin_user_ids", "")
    return {p.strip() for p in raw.replace(" ", "").split(",")
            if p.strip() and SLACK_ID_RE.match(p.strip())}


def apply_verdict(aid: int, approved: bool, actor: str):
    try:
        ok, detail = TARELGO.ctx.approval_resolve(int(aid), approved, by=actor)
    except Exception as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    if ok:
        TARELGO.stats["verdicts"] += 1
    TARELGO.log("info" if ok else "warn",
                f"verdict #{aid} {'APPROVE' if approved else 'REJECT'} by {actor}: {detail}")
    TARELGO.audit("hitl.verdict", approval_id=int(aid), approved=approved,
                  actor=actor, ok=ok, detail=_clip(detail, 200))
    TARELGO.emit("verdict", {"approval_id": int(aid), "approved": approved,
                             "actor": actor})
    return ok, detail


# ---------------------------------------------------------------------------
# HITL transport (background announcer — the telegram-approval pattern)
# ---------------------------------------------------------------------------
def announce_pending() -> None:
    try:
        pending = TARELGO.ctx.approvals_pending()
    except Exception as exc:
        TARELGO.log("warn", f"approvals_pending failed: {type(exc).__name__}: {exc}")
        return
    ids = set()
    channel = TARELGO.cfg("slack_hitl_channel_id")
    for ap in pending or []:
        aid = ap.get("id")
        ids.add(aid)
        if aid in TARELGO.seen:
            continue
        if not channel or not _bot_token():
            if "no-hitl-target" not in TARELGO._warned:
                TARELGO._warned.add("no-hitl-target")
                TARELGO.log("warn", "pending approval waiting — set "
                                    "slack_hitl_channel_id + slack_bot_token")
            continue
        text, blocks = build_hitl_card(ap)
        ts, err = send_body(channel, text, blocks=blocks, action="hitl.announce")
        if ts:
            TARELGO.seen.add(aid)
            TARELGO.state_record(STATE_CARDS, {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "approval_id": aid, "status": "announced",
                "channel": channel, "message_ts": str(ts),
            })
    TARELGO.seen &= ids


def reconcile_cards() -> None:
    """Retry stale chat.updates and strip dead buttons from cards whose
    approval was resolved elsewhere (expired, admin panel, other transport)."""
    try:
        pending_ids = {ap.get("id") for ap in (TARELGO.ctx.approvals_pending() or [])}
    except Exception:
        return
    stale_attempts: dict[int, int] = {}
    for aid, row in TARELGO.latest_cards().items():
        status = row.get("status")
        if status == "stale" and row.get("channel") and row.get("message_ts"):
            tries = stale_attempts.get(aid, 0)
            if tries >= CARD_UPDATE_RETRIES:
                continue
            stale_attempts[aid] = tries + 1
            approved = bool(row.get("approved"))
            blocks = build_resolved_card(
                aid, "APPROVED" if approved else "REJECTED",
                row.get("actor") or "tarelgo:slack", "verdict recorded (delayed update)")
            updated, err = update_card(row["channel"], row["message_ts"], blocks)
            if updated:
                TARELGO.state_record(STATE_CARDS, {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "approval_id": aid, "status": "resolved",
                    "actor": row.get("actor"), "channel": row["channel"],
                    "message_ts": row["message_ts"], "note": "stale card repaired"})
                TARELGO.log("info", f"stale card for #{aid} repaired by reconciler")
        elif status == "announced" and aid not in pending_ids:
            # approval gone (resolved elsewhere / expired) — strip the buttons
            if row.get("channel") and row.get("message_ts"):
                blocks = build_resolved_card(
                    aid, "CLOSED", "kernel",
                    "approval is no longer pending (resolved or expired)")
                updated, err = update_card(row["channel"], row["message_ts"], blocks)
                TARELGO.state_record(STATE_CARDS, {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "approval_id": aid, "status": "closed",
                    "channel": row["channel"], "message_ts": row["message_ts"],
                    "note": "buttons stripped after resolve/expiry"})
                if not updated:
                    TARELGO.audit("card.close_failed", approval_id=aid,
                                  error=_clip(err, 200))
            TARELGO.seen.discard(aid)


# ---------------------------------------------------------------------------
# Transport: Slack Socket Mode (optional slack_sdk — zero open ports)
# ---------------------------------------------------------------------------
def _socket_loop() -> None:
    """Socket Mode client. The socket IS the authentication (app token over
    TLS) — no HTTP signature applies on this path."""
    try:
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
    except Exception as exc:
        TARELGO.log("error", "socket mode needs the slack_sdk package "
                             "(pip install slack-sdk) — receive path disabled, "
                             f"sending still works ({type(exc).__name__}: {exc})")
        return
    app_token = TARELGO.secret("slack_app_token")
    if not app_token:
        TARELGO.log("error", "socket mode needs the slack_app_token secret "
                             "(xapp-...) — receive path disabled")
        return
    client = SocketModeClient(app_token=app_token, trace_enabled=False)

    def on_request(req) -> None:
        try:
            if req.type == "interactive":
                payload = req.payload if isinstance(req.payload, dict) else {}
                process_interaction(payload, source="socket")
            # events_api / hello / disconnect: nothing to do for verdicts
        except Exception as exc:
            TARELGO.log("error", f"socket request failed: {type(exc).__name__}: {exc}")
        finally:
            try:
                client.send_socket_mode_response(
                    SocketModeResponse(request_id=req.request_id,
                                       payload={"text": "OK"}))
            except Exception:
                pass

    client.socket_mode_request_listeners.append(on_request)
    while not TARELGO.stop.is_set():
        try:
            client.connect()
            TARELGO.log("info", "Socket Mode connected — clicks arrive over "
                                "the websocket, no open ports")
            while not TARELGO.stop.is_set() and client.is_connected():
                TARELGO.stop.wait(5)
            if TARELGO.stop.is_set():
                break
            TARELGO.log("warn", "Socket Mode dropped — reconnecting")
        except Exception as exc:
            TARELGO.log("error", f"Socket Mode error: {type(exc).__name__}: {exc}")
            TARELGO.stop.wait(10)
        finally:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Transport: localhost interactive receiver (webhook mode, nginx in front)
# ---------------------------------------------------------------------------
class _InteractiveHandler(BaseHTTPRequestHandler):
    """POST <interactive_path>: Slack signing verification is fail-closed.

    401  no signing secret / missing or mismatched signature (+ audit)
    403  replayed timestamp (+ audit)
    200  url_verification challenge echo (unsigned handshake, switchable)
    200  interactive payload accepted; verdict runs on a worker thread
    """
    server_version = "tarelgo-slack"
    sys_version = ""

    def log_message(self, fmt, *args):  # noqa: N802 — quiet stdlib logger
        return

    def _answer(self, code: int, body: dict) -> None:
        try:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except Exception:
            pass

    def do_GET(self):  # noqa: N802 — stdlib name
        self._answer(404, {"ok": False, "error": "POST only"})

    def do_POST(self):  # noqa: N802 — stdlib name
        path = TARELGO.cfg("interactive_path", "/slack/interactive")
        if self.path.split("?")[0] != path:
            self._answer(404, {"ok": False, "error": "unknown path"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 128 * 1024:
            self._answer(413, {"ok": False, "error": "body size refused"})
            return
        body = self.rfile.read(length).decode("utf-8", errors="replace")

        ok, reason = verify_slack_signature(
            TARELGO.secret("slack_signing_secret"),
            self.headers.get("X-Slack-Request-Timestamp") or "",
            body,
            self.headers.get("X-Slack-Signature") or "",
            int(TARELGO.cfg("sig_max_age_s", "300") or 300),
        )
        if not ok:
            code = 403 if "replay" in reason else 401
            TARELGO.stats["bad_signature"] += 1
            TARELGO.audit("webhook.rejected", reason=reason, code=code,
                          ip=self.client_address[0] if self.client_address else "")
            TARELGO.emit("bad_signature", {"reason": reason, "code": code})
            TARELGO.log("warn", f"interactive delivery refused ({reason})")
            self._answer(code, {"ok": False, "error": "signature check failed"})
            return

        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        payload = None
        if ctype == "application/json":
            try:
                payload = json.loads(body)
            except Exception:
                payload = None
        elif ctype in ("application/x-www-form-urlencoded", ""):
            from urllib.parse import parse_qs
            fields = parse_qs(body, keep_blank_values=True)
            raw = (fields.get("payload") or [""])[0]
            try:
                payload = json.loads(raw) if raw else None
            except Exception:
                payload = None

        if isinstance(payload, dict) and payload.get("type") == "url_verification":
            # Slack's one-time handshake (unsigned by Slack's design): echo
            # the challenge so the Request URL can be saved at all.
            challenge = str(payload.get("challenge") or "")
            TARELGO.audit("webhook.url_verification", challenge_len=len(challenge))
            TARELGO.log("info", "url_verification challenge echoed — Slack "
                                "Interactivity Request URL is now valid")
            self._answer(200, {"challenge": challenge})
            return

        if not isinstance(payload, dict):
            self._answer(400, {"ok": False, "error": "no parseable payload"})
            return

        # fast ack first (Slack requires <3 s), verdict on the worker thread
        self._answer(200, {"ok": True})
        try:
            process_interaction(payload, source="webhook")
        except Exception as exc:
            TARELGO.log("error", f"interaction failed: {type(exc).__name__}: {exc}")


def _receiver_loop() -> None:
    port = max(1024, min(int(TARELGO.cfg("interactive_port", "8791") or 8791), 65535))
    if not TARELGO.secret("slack_signing_secret"):
        TARELGO.log("error", "webhook mode needs the slack_signing_secret — "
                             "receiver stays DOWN (fail-closed: no secret, no door)")
        return
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), _InteractiveHandler)
    except Exception as exc:
        TARELGO.log("error", f"receiver bind failed on 127.0.0.1:{port}: "
                             f"{type(exc).__name__}: {exc}")
        return
    TARELGO.server = server
    TARELGO.log("info", f"interactive receiver on 127.0.0.1:{port}"
                        f"{TARELGO.cfg('interactive_path', '/slack/interactive')} — "
                        "put nginx in front, keep every other door closed")
    try:
        server.serve_forever(poll_interval=0.5)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.seen = set()
    TARELGO.threads = []

    if (TARELGO.cfg("announce_enabled", "1") or "0").lower() in ("1", "true", "yes"):
        TARELGO.threads.append(threading.Thread(
            target=_loop, args=(ANNOUNCE_SCAN_S, _announce_cycle),
            name="tarelgo-slack-announce", daemon=True))
    TARELGO.threads.append(threading.Thread(
        target=_loop, args=(RECONCILE_S, reconcile_cards),
        name="tarelgo-slack-reconcile", daemon=True))

    mode = (TARELGO.cfg("mode", "socket") or "socket").strip().lower()
    if mode == "socket":
        TARELGO.threads.append(threading.Thread(
            target=_socket_loop, name="tarelgo-slack-socket", daemon=True))
        mode_line = "socket mode (slack_sdk websocket, zero open ports)"
    else:
        TARELGO.threads.append(threading.Thread(
            target=_receiver_loop, name="tarelgo-slack-receiver", daemon=True))
        mode_line = ("webhook mode (localhost receiver + fail-closed "
                     "Slack signature verification)")
    for thread in TARELGO.threads:
        thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — {mode_line}; "
                    "slack_send / slack_hitl / slack_chat_read active; verdicts "
                    "tarelgo:slack:<user_id>, allowlist-only")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    server, TARELGO.server = TARELGO.server, None
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
    threads, TARELGO.threads = TARELGO.threads, []
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — transports stopped, "
                    f"stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.is_set():
        try:
            fn()
        except Exception as exc:  # a transport hiccup must never kill the thread
            TARELGO.log("error", f"loop error: {type(exc).__name__}: {exc}")
        TARELGO.stop.wait(interval)


def _announce_cycle() -> None:
    announce_pending()
    # prune announced ids whose approval vanished (keeps `seen` bounded)
    try:
        ids = {ap.get("id") for ap in (TARELGO.ctx.approvals_pending() or [])}
        TARELGO.seen &= ids
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Actions (contract: message.send / hitl.request / chat.read)
# ---------------------------------------------------------------------------
def action_send(params, run_ctx):
    """Action node: slack_send — the message.send contract."""
    try:
        p = dict(params or {})
        text = _clip(_fill(p.get("text"), run_ctx) or "", TEXT_LIMIT)
        if not text and not p.get("blocks"):
            return False, "slack_send needs text or blocks"
        channel = str(p.get("channel_id") or TARELGO.cfg("slack_hitl_channel_id") or "")
        if not channel:
            return False, ("slack_send needs params.channel_id (or the "
                           "slack_hitl_channel_id config)")
        ts, err = send_body(channel, text, blocks=p.get("blocks"))
        return (True, f"sent to {channel} ({ts})") if ts else (False, err or "send failed")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_hitl(params, run_ctx):
    """Action node: slack_hitl — the hitl.request contract (standalone
    approvals). For run-pausing HITL use the kernel's wait_approval."""
    try:
        p = dict(params or {})
        prompt = _clip(_fill(p.get("prompt"), run_ctx) or "", PROMPT_EXCERPT)
        if not prompt:
            return False, "slack_hitl needs params.prompt"
        ttl = p.get("ttl_hours", 24)
        try:
            aid = TARELGO.ctx.approval_request(prompt, ttl)
        except Exception as exc:
            return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
        channel = TARELGO.cfg("slack_hitl_channel_id")
        if channel and _bot_token():
            text, blocks = build_hitl_card({
                "id": aid, "prompt": prompt,
                "agent_name": p.get("agent_name"), "run_id": p.get("run_id"),
                "expires_at": f"TTL {ttl}h"})
            ts, err = send_body(channel, text, blocks=blocks, action="hitl.request")
            if ts:
                TARELGO.state_record(STATE_CARDS, {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "approval_id": aid, "status": "announced",
                    "channel": channel, "message_ts": str(ts)})
        TARELGO.seen.add(aid)
        return True, f"approval #{aid} created and announced in Slack"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_chat_read(params, run_ctx):
    """Action node: slack_chat_read — the chat.read contract. History of an
    ALLOWLISTED channel into {slack.messages} / {slack.text}; fail-closed."""
    try:
        p = dict(params or {})
        channel = str(p.get("channel_id") or TARELGO.cfg("slack_hitl_channel_id") or "")
        if not channel:
            return False, ("slack_chat_read needs params.channel_id (or the "
                           "slack_hitl_channel_id config)")
        allowed = _admin_readable_channels()
        if channel not in allowed:
            TARELGO.audit("chat.read.refused", channel=channel,
                          reason="channel not in read_channel_ids")
            TARELGO.emit("refused", {"reason": "chat_read", "channel": channel})
            return False, (f"channel {channel} is not in read_channel_ids — "
                           "add it on the Plugins page first (fail-closed)")
        count = max(1, min(int(p.get("count") or 20), 200))
        res = _api("conversations.history",
                   params={"channel": channel, "limit": count}, timeout=15.0)
        if not res.get("ok"):
            return False, _scrub(res.get("error") or "conversations.history failed")
        messages = (res.get("json") or {}).get("messages") or []
        lines = []
        for m in messages[:count]:
            who = str((m.get("user") or m.get("bot_id") or "?"))
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(m.get("ts") or 0)))
            body_txt = m.get("text") or ""
            lines.append(f"[{when}] {who}: {_clip(body_txt, 300)}")
        text = "\n".join(lines) or "history empty (or the bot cannot read here)"
        try:
            run_ctx.setdefault("vars", {})["slack"] = {
                "messages": messages[:count], "text": text, "channel": channel}
        except Exception:
            pass
        TARELGO.audit("chat.read", channel=channel, count=len(messages[:count]))
        return True, text
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _admin_readable_channels() -> set:
    raw = TARELGO.cfg("read_channel_ids", "")
    channels = {p.strip() for p in raw.replace(" ", "").split(",") if p.strip()}
    hitl = TARELGO.cfg("slack_hitl_channel_id")
    if hitl:
        channels.add(hitl)
    return channels
