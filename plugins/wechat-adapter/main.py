# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — wechat-adapter (free community plugin).

TarelGo AIA adapter for the WeChat Official / Service Account API. Implements
the kernel transport contract:

    message.send  ->  wx_send        (客服 text / msgmenu / template message)
    hitl.request  ->  wx_hitl        (standalone approval, announced as msgmenu)
    chat.read     ->  wx_chat_read   (cached inbound traffic; no history API in WeChat)

Inbound: WeChat XML webhook -> bridge sidecar (``python main.py serve``, echoes
echostr for the server-config verification) -> kernel ingest door (``on_ingest``)
-> menu clicks (EventKey) resolve verdicts. Verdicts are attributed to the
kernel journal as ``tarelgo:wechat:<openid>``.

Auth: two-step — wx_appid + wx_appsecret -> access_token (TTL 7200 s, cached,
refreshed at 90% lifetime), passed as a query parameter on every call.
Quotas: access_token API 2000/day (200 on test accounts), 客服 messages
500 000/day (50 000 on test accounts) — errcode 45009 is surfaced explicitly
and the HTTP layer backs off exponentially on 429/5xx.

Fail-closed: signature = sha1(sorted(token, timestamp, nonce)) verified when
wx_token is set; verdicts only from the allowlisted admin openids; secrets only
in the kernel secrets store; audit lines to data/plugins/.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

PLUGIN_NAME = "wechat-adapter"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"                       # the one and only brand prefix
API_BASE_DEFAULT = "https://api.weixin.qq.com"

TOKEN_TTL_S = 7200                      # access_token TTL (refresh at 90%)
TOKEN_REFRESH_MARGIN = 0.9
QUOTA_ERRCODES = {45009, 45011, 45002}  # spec: errcode 45009 and related quota codes
TOKEN_ERRCODES = {40001, 42001}         # invalid/expired access_token -> refresh once

VERDICT_RE = re.compile(r"^tarelgo:(approve|reject|custom):(.+)$", re.IGNORECASE)
COMMAND_RE = re.compile(r"^(approve|reject)\s+(\d+)$", re.IGNORECASE)

BACKOFF_S = (1.0, 2.0, 4.0, 8.0)        # exponential ladder for 429/5xx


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

    Holds the kernel context, brand constants, the inbound cache, the
    access_token cache and every observability primitive (event bell log,
    JSONL audit, event bus emit).
    """

    def __init__(self, plugin: str, platform: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.platform = platform
        self.verdict_source = f"{BRAND}:{platform}"      # by="tarelgo:wechat:oXXXX..."
        self.event_ns = f"custom.{BRAND}.{platform}"     # custom.tarelgo.wechat.*
        self.log_tag = f"[{BRAND}:{plugin}]"
        self.inbound = deque(maxlen=200)
        self.seen: set = set()                            # approval ids already announced
        self.stop = threading.Event()
        self.thread = None
        self.stats = {"sent": 0, "verdicts": 0, "errors": 0, "inbound": 0}
        self.token_state = {"value": "", "expires_at": 0.0}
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
        return self.cfg("wx_api_base", API_BASE_DEFAULT).rstrip("/")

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
        """One API call through ctx.http with 429/5xx exponential backoff."""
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
        return {p.strip() for p in raw.replace(" ", "").split(",") if p.strip()}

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


TARELGO = TarelgoHub(PLUGIN_NAME, "wechat")


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Security (pure — unit-testable)
# ---------------------------------------------------------------------------
def check_signature(token: str, timestamp: str, nonce: str, signature: str) -> bool:
    """WeChat server signature: sha1 over the sorted token/timestamp/nonce triple.

    SHA1 is fixed by the WeChat MP server-verification wire protocol (the
    official servers send exactly this digest) and cannot be upgraded to a
    stronger hash. usedforsecurity=False marks it as a protocol-mandated
    wire digest, not a password/KDF choice; the result is compared in
    constant time against the signature WeChat itself supplied."""
    if not (token and timestamp and nonce and signature):
        return False
    raw = "".join(sorted([token, timestamp, nonce])).encode()
    digest = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
    return hmac.compare_digest(digest, str(signature).strip())


_DTD_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.I)


def parse_xml_message(raw: str) -> dict:
    """Inbound WeChat XML -> flat dict of {tag: text} ({} on garbage).

    Hardened: entity expansion requires a DOCTYPE/ENTITY declaration,
    and legitimate WeChat callbacks never carry one — such payloads are
    refused before the parser; the payload is also capped at 1 MB."""
    raw = raw or ""
    if len(raw) > 1_000_000 or _DTD_RE.search(raw):
        return {}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}
    return {child.tag: (child.text or "") for child in root}


def parse_verdict_payload(payload: str):
    """"tarelgo:approve:12" -> ("approve", "12"); custom:<x> -> ("custom", "x")."""
    match = VERDICT_RE.match((payload or "").strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


def parse_command_text(text: str):
    """"approve 12" / "reject 13" -> verdict tuple."""
    match = COMMAND_RE.match((text or "").strip())
    if not match:
        return None
    word = match.group(1).lower()
    kind = "approve" if word == "approve" else "reject"
    return kind, match.group(2)


# ---------------------------------------------------------------------------
# Auth: two-step access_token (TTL 7200 s), cached and force-refreshable
# ---------------------------------------------------------------------------
def get_access_token(force: bool = False):
    """Returns (access_token, error). Cached in-process, refreshed at 90% TTL."""
    state = TARELGO.token_state
    if not force and state["value"] and time.time() < state["expires_at"]:
        return state["value"], None
    appid = TARELGO.secret("wx_appid")
    appsecret = TARELGO.secret("wx_appsecret")
    if not appid or not appsecret:
        return None, "set wx_appid / wx_appsecret secrets on the Plugins page"
    url = (f"{TARELGO.api_base()}/cgi-bin/token?grant_type=client_credential"
           f"&appid={appid}&secret={appsecret}")
    res = TARELGO.http_json("GET", url, timeout=10.0, attempts=2)
    data = res.get("json") or {}
    token = data.get("access_token")
    if not token:
        TARELGO.audit("token.failed", errcode=data.get("errcode"), errmsg=_clip(data.get("errmsg"), 120))
        return None, f"access_token failed: errcode {data.get('errcode')} {data.get('errmsg')}"
    ttl = int(data.get("expires_in") or TOKEN_TTL_S)
    state["value"] = token
    state["expires_at"] = time.time() + max(60, int(ttl * TOKEN_REFRESH_MARGIN))
    TARELGO.audit("token.refreshed", ttl=ttl)
    return token, None


# ---------------------------------------------------------------------------
# Payload builders (pure — unit-testable)
# ---------------------------------------------------------------------------
def build_text_payload(touser: str, text: str) -> tuple:
    return {"touser": touser, "msgtype": "text", "text": {"content": _clip(text, 2048)}}, None


def build_msgmenu_payload(touser: str, head: str, items, tail: str = "") -> tuple:
    """客服 msgmenu: items = [{'id': int>0, 'content': str}] — clicks arrive as
    an event with EventKey == str(id)."""
    lst = []
    for item in items or []:
        try:
            iid = int(item.get("id") or 0)
        except (TypeError, ValueError):
            return None, "msgmenu item id must be an integer"
        content = _clip(item.get("content") or "", 40)
        if iid <= 0 or not content:
            return None, "msgmenu items need id>0 and content"
        lst.append({"id": iid, "content": content})
    if not lst:
        return None, "msgmenu items required"
    payload = {"touser": touser, "msgtype": "msgmenu",
               "msgmenu": {"head_content": _clip(head, 600),
                           "list": lst,
                           "tail_content": _clip(tail, 300)}}
    return payload, None


def build_template_payload(touser: str, tpl) -> tuple:
    """Template message — the template must be configured in the MP console first."""
    template_id = (tpl.get("template_id") or "").strip()
    if not template_id:
        return None, "template.template_id is required (configure it in the WeChat console first)"
    payload = {"touser": touser, "template_id": template_id,
               "data": {k: {"value": _clip(v, 500)} for k, v in (tpl.get("data") or {}).items()}}
    if tpl.get("url"):
        payload["url"] = tpl.get("url")
    return payload, None


def hitl_head(ap: dict) -> str:
    return (f"{BRAND} AIA · decision required\n"
            f"#{ap.get('id')} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id') or '-'}\n"
            f"{(ap.get('prompt') or '')[:600]}\n"
            f"expires: {ap.get('expires_at') or '-'}")


# ---------------------------------------------------------------------------
# Menu id registry: WeChat msgmenu item ids are plain integers, so the adapter
# keeps a persisted map id -> (approval_id, kind) and prunes it after 72h.
# ---------------------------------------------------------------------------
class MenuRegistry:
    def __init__(self, hub: "TarelgoHub") -> None:
        self.hub = hub
        self.map: dict = {}
        self.next_id = 1
        self._load()

    def _path(self):
        return self.hub.ctx.data_path("menu_map.json")

    def _load(self) -> None:
        try:
            with open(self._path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.map = {int(k): v for k, v in (data.get("map") or {}).items()}
            self.next_id = int(data.get("next_id") or 1)
        except Exception:
            self.map, self.next_id = {}, 1

    def _save(self) -> None:
        try:
            with open(self._path(), "w", encoding="utf-8") as fh:
                json.dump({"map": {str(k): v for k, v in self.map.items()},
                           "next_id": self.next_id}, fh, ensure_ascii=False)
        except Exception:
            pass

    def register(self, approval_id) -> list:
        """Allocate Approve/Reject menu ids for one approval; returns msgmenu items."""
        items = []
        for kind, label in (("approve", "✅ Approve"), ("reject", "❌ Reject")):
            iid = self.next_id
            self.next_id += 1
            self.map[iid] = {"approval_id": int(approval_id), "kind": kind, "ts": time.time()}
            items.append({"id": iid, "content": label})
        self._prune()
        self._save()
        return items

    def take(self, iid) -> dict:
        record = self.map.pop(int(iid), None)
        self._save()
        return record or {}

    def _prune(self) -> None:
        cutoff = time.time() - 72 * 3600
        self.map = {k: v for k, v in self.map.items() if v.get("ts", 0) > cutoff}


REGISTRY = MenuRegistry(TARELGO)


# ---------------------------------------------------------------------------
# Sending (custom service messages / templates)
# ---------------------------------------------------------------------------
def wx_post(path: str, payload: dict):
    """POST one 客服/template call with token handling: 40001/42001 -> one forced
    refresh + retry; quota errcodes (45009 and others) surface as explicit errors."""
    token, err = get_access_token()
    if err:
        return None, err
    res = _post_once(path, token, payload)
    data = (res.get("json") or {}) if res else {}
    errcode = int(data.get("errcode") or 0)
    if errcode in TOKEN_ERRCODES:
        token, err = get_access_token(force=True)
        if err:
            return None, err
        res = _post_once(path, token, payload)
        data = (res.get("json") or {}) if res else {}
        errcode = int(data.get("errcode") or 0)
    if errcode == 0:
        return data, None
    if errcode in QUOTA_ERRCODES:
        TARELGO.audit("quota.exceeded", errcode=errcode, errmsg=_clip(data.get("errmsg"), 120))
        return None, f"quota/limit errcode {errcode}: {data.get('errmsg')} — backoff and monitor quotas"
    TARELGO.stats["errors"] += 1
    return None, f"errcode {errcode}: {data.get('errmsg')}"


def _post_once(path: str, token: str, payload: dict) -> dict:
    url = f"{TARELGO.api_base()}{path}?access_token={token}"
    res = TARELGO.http_json("POST", url, headers={"Content-Type": "application/json"},
                            body=json.dumps(payload, ensure_ascii=False), timeout=10.0, attempts=3)
    return res


def send_payload(payload: dict, action: str = "message.send"):
    """Send via the 客服/template API. Returns (api_result, error)."""
    if not isinstance(payload, dict) or not payload.get("touser"):
        return None, "payload needs touser"
    started = time.monotonic()
    data, err = wx_post("/cgi-bin/message/custom/send", payload)
    latency_ms = int((time.monotonic() - started) * 1000)
    TARELGO.audit(action, status="ok" if data else "error", latency_ms=latency_ms,
                  error_code=0 if data else -1, msgtype=payload.get("msgtype"))
    if data:
        TARELGO.stats["sent"] += 1
        TARELGO.emit("message_sent", {"msgtype": payload.get("msgtype"), "latency_ms": latency_ms})
        return data, None
    return None, err or "send failed"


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
        touser = TARELGO.cfg("wx_hitl_openid")
        if not touser:
            if "no-hitl-target" not in TARELGO._warned:
                TARELGO._warned.add("no-hitl-target")
                TARELGO.log("warn", "pending approval waiting — set wx_hitl_openid config")
            continue
        items = REGISTRY.register(aid)
        payload, err = build_msgmenu_payload(touser, hitl_head(ap), items,
                                             tail=f"reply approve {aid} / reject {aid} as text")
        if err:
            TARELGO.log("error", f"card build failed for #{aid}: {err}")
            continue
        data, err = send_payload(payload, action="hitl.announce")
        if data:
            TARELGO.seen.add(aid)
    TARELGO.seen &= ids


def _loop() -> None:
    interval = max(2.0, float(TARELGO.cfg("poll_interval", "5") or 5))
    while not TARELGO.stop.is_set():
        try:
            _announce_pending()
        except Exception as exc:
            TARELGO.log("error", f"transport loop error: {type(exc).__name__}: {exc}")
        TARELGO.stop.wait(interval)


# ---------------------------------------------------------------------------
# Inbound webhook (kernel ingest door) — XML events
# ---------------------------------------------------------------------------
def _handle_message(msg: dict) -> None:
    openid = msg.get("FromUserName") or ""
    msg_type = (msg.get("MsgType") or "").lower()
    text = msg.get("Content") or ""
    TARELGO.inbound.append({"ts": int(msg.get("CreateTime") or time.time()),
                            "openid": openid, "type": msg_type, "text": text,
                            "msg_id": msg.get("MsgId") or ""})
    TARELGO.stats["inbound"] += 1
    TARELGO.audit("message.received", sender=openid, type=msg_type)
    if msg_type == "event":
        event = (msg.get("Event") or "").lower()
        key = (msg.get("EventKey") or "").strip()
        if event == "click" and key.isdigit():
            _dispatch_menu_click(int(key), openid)
        return
    if msg_type == "text":
        _dispatch_verdict(parse_command_text(text), openid)


def _allow(openid: str) -> bool:
    if openid in TARELGO.allowed_ids("wx_admin_openids"):
        return True
    if openid not in TARELGO._warned:
        TARELGO._warned.add(openid)
        TARELGO.log("warn", f"verdict from non-allowlisted openid {openid} refused")
    TARELGO.audit("verdict.refused", sender=openid)
    return False


def _dispatch_menu_click(iid: int, openid: str) -> None:
    if not _allow(openid):
        return
    record = REGISTRY.take(iid)
    if not record:
        TARELGO.audit("verdict.stale", menu_id=iid)
        TARELGO.log("warn", f"menu click {iid} has no registry entry (stale or foreign)")
        return
    TARELGO.apply_verdict(record["approval_id"], record["kind"] == "approve",
                          actor=f"{TARELGO.verdict_source}:{openid}")


def _dispatch_verdict(parsed, openid: str) -> None:
    if not parsed:
        return
    kind, target = parsed
    if not _allow(openid):
        return
    if kind == "custom":
        TARELGO.audit("verdict.custom", sender=openid, target=_clip(target, 120))
        TARELGO.emit("custom_reply", {"sender": openid, "target": _clip(target, 120)})
        return
    TARELGO.apply_verdict(target, kind == "approve",
                          actor=f"{TARELGO.verdict_source}:{openid}")


def on_ingest(ctx, event) -> None:
    """Kernel ingest door: one WeChat XML delivery. Raise to reject (fail-closed)."""
    query = event.get("query") or {}
    raw = event.get("raw_text") or ""
    token = TARELGO.secret("wx_token")
    signature = str(query.get("msg_signature") or query.get("signature") or "")
    if token:
        if not check_signature(token, str(query.get("timestamp") or ""),
                               str(query.get("nonce") or ""), signature):
            TARELGO.audit("webhook.rejected", reason="signature mismatch")
            TARELGO.log("warn", "webhook rejected: signature mismatch")
            raise PermissionError("wechat signature mismatch")
    elif "no-token" not in TARELGO._warned:
        TARELGO._warned.add("no-token")
        TARELGO.log("warn", "wx_token secret unset — signature check disabled (not recommended)")
    if not raw:
        return  # GET probes are answered by the bridge (echostr), not the door
    msg = parse_xml_message(raw)
    if not msg:
        TARELGO.audit("webhook.skipped", reason="unparsable xml")
        return
    try:
        _handle_message(msg)
    except Exception as exc:
        TARELGO.log("error", f"webhook handling failed: {type(exc).__name__}: {exc}")
        raise  # fail-closed: 500 -> WeChat retries


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    REGISTRY._load()  # re-read the menu map with the real fs path
    TARELGO.stop.clear()
    TARELGO.thread = threading.Thread(target=_loop, name="tarelgo-wechat-transport", daemon=True)
    TARELGO.thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — wx_send/wx_hitl/wx_chat_read active; "
                    "run `python main.py serve` for the echostr verification bridge")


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
    """Action node: wx_send — the message.send contract.
    Passive replies (<=5s) are not possible out-of-band; everything goes through
    the 客服 API (48h window) or template messages (pre-configured in console)."""
    try:
        p = dict(params or {})
        touser = _clip(str(p.get("to") or TARELGO.cfg("wx_hitl_openid")), 64)
        if not touser:
            return False, "wx_send needs params.to (openid) or the wx_hitl_openid config"
        text = _fill(p.get("text"), run_ctx)
        if p.get("template"):
            payload, err = build_template_payload(touser, p["template"])
        elif p.get("menu"):
            menu = dict(p["menu"])
            payload, err = build_msgmenu_payload(touser, menu.get("head") or "",
                                                 menu.get("items") or [], menu.get("tail") or "")
        else:
            payload, err = build_text_payload(touser, text or "")
        if err:
            return False, err
        data, err = send_payload(payload, action="message.send")
        return (True, "sent") if data else (False, err or "send failed")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_hitl(params, run_ctx):
    """Action node: wx_hitl — the hitl.request contract (standalone approvals).
    For run-pausing HITL use the kernel's wait_approval with via="wechat"."""
    try:
        p = dict(params or {})
        prompt = _clip(_fill(p.get("prompt"), run_ctx) or "", 600)
        if not prompt:
            return False, "wx_hitl needs params.prompt"
        ttl = p.get("ttl_hours", 24)
        try:
            aid = TARELGO.ctx.approval_request(prompt, ttl)
        except Exception as exc:
            return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
        touser = TARELGO.cfg("wx_hitl_openid")
        if touser:
            items = REGISTRY.register(aid)
            payload, err = build_msgmenu_payload(touser, hitl_head({"id": aid, "prompt": prompt,
                                                                    "agent_name": p.get("agent_name"),
                                                                    "expires_at": f"TTL {ttl}h"}),
                                                 items, tail=f"reply approve {aid} / reject {aid} as text")
            if not err:
                send_payload(payload, action="hitl.request")
        TARELGO.seen.add(aid)
        return True, f"approval #{aid} created and announced in WeChat"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_chat_read(params, run_ctx):
    """Action node: wx_chat_read — the chat.read contract. WeChat has no history
    endpoint, so this returns the adapter's cached inbound traffic."""
    try:
        p = dict(params or {})
        count = max(1, min(int(p.get("count") or 20), 100))
        openid = str(p.get("from") or p.get("chat") or "") or None
        items = [m for m in TARELGO.inbound if openid is None or m["openid"] == openid]
        items = items[-count:]
        if not items:
            return True, ("cache empty — inbound XML traffic appears here once the "
                          "webhook bridge is live and users message the account")
        lines = [f"[{time.strftime('%Y-%m-%d %H:%M', time.localtime(m['ts']))}] "
                 f"{m['openid']}: {_clip(m['text'] or m['type'], 200)}" for m in items]
        return True, "\n".join(lines)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Webhook bridge (sidecar) — WeChat server-config verification is a GET with
# echostr that must be echoed as-is; the kernel ingest door answers JSON only.
#
#   pip install -r requirements-bridge.txt
#   TARELGO_BRIDGE_WX_TOKEN=... TARELGO_BRIDGE_INGEST_URL=... \
#       python main.py serve --host 127.0.0.1 --port 8078
#
# Point the WeChat console 服务器配置 URL at http://<host>:8078/webhook/wechat.
# ---------------------------------------------------------------------------
def verify_echostr(query: dict, token: str):
    """Pure helper: WeChat GET verification -> (ok, echostr | error)."""
    signature = str(query.get("signature") or "")
    timestamp = str(query.get("timestamp") or "")
    nonce = str(query.get("nonce") or "")
    echostr = str(query.get("echostr") or "")
    if check_signature(token, timestamp, nonce, signature):
        return True, echostr
    return False, "signature mismatch"


def forward_to_ingest(raw_body: bytes, query: dict, headers: dict):
    """Forward one raw XML delivery (with its query) into the kernel ingest door."""
    import httpx  # lazy — only the bridge needs it
    url = os.environ.get("TARELGO_BRIDGE_INGEST_URL", "").strip()
    if not url:
        return False, "TARELGO_BRIDGE_INGEST_URL env is not set"
    sep = "&" if "?" in url else "?"
    for key in ("signature", "timestamp", "nonce", "msg_signature",
                "encrypt_type"):
        if key in query and query[key]:
            url += f"{sep}{key}={query[key]}"
            sep = "&"
    forward = {"Content-Type": headers.get("content-type") or "text/xml"}
    res = httpx.post(url, content=raw_body, headers=forward, timeout=10.0)
    return 200 <= res.status_code < 300, f"HTTP {res.status_code}"


def serve(host: str = "127.0.0.1", port: int = 8078) -> None:
    try:
        from fastapi import FastAPI, Request, Response
        import uvicorn
    except Exception:
        raise SystemExit("bridge needs fastapi + uvicorn + httpx — "
                         "pip install -r requirements-bridge.txt")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} bridge", version=PLUGIN_VERSION)

    @app.get("/webhook/wechat")
    def verify(request: Request):
        ok, value = verify_echostr(dict(request.query_params),
                                   os.environ.get("TARELGO_BRIDGE_WX_TOKEN", "").strip())
        return Response(content=value, status_code=200 if ok else 403, media_type="text/plain")

    @app.post("/webhook/wechat")
    async def receive(request: Request):
        raw = await request.body()
        ok, detail = forward_to_ingest(raw, dict(request.query_params),
                                       {k.lower(): v for k, v in request.headers.items()})
        if not ok:
            TARELGO.log("error", f"bridge forward failed: {detail}")
        return Response(content="success", status_code=200 if ok else 502, media_type="text/plain")

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(f"{BRAND} {PLUGIN_NAME} webhook bridge")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8078)
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.host, args.port)
