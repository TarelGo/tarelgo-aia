# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — webhook-hub: universal inbound webhooks (Plugin API 1.4).

The universal receiver: ANY service that can POST JSON (GitHub, Grafana,
uptime robots, home automation, your own scripts) gets a door into the
pride through the kernel's /ingest/webhook-hub endpoint. Integration logic
lives in an admin-edited `hooks_json` secret; the kernel door already did
the bearer-token auth, the body cap and the daily rate cap before this
plugin sees anything.

FAIL-CLOSED HMAC (v1.1): every hook verifies an HMAC-SHA256 signature BY
DEFAULT (`verify_hmac: required`). A `task` hook without a secret is
REFUSED — the kernel door answers its standard non-2xx for the refused
delivery and the attempt is written to the security-audit journal
(custom.webhook.rejected_no_secret / custom.webhook.rejected_bad_hmac).
Running a hook with `verify_hmac: optional` is an explicit, admin-made
decision: the plugin shouts about it in the security-audit journal at
every startup (custom.webhook.hmac_optional) and marks every unsigned
delivery it accepts.

hooks_json secret (Fernet-encrypted, edited on the Plugins page):

    {
      "ci":    {"mode": "log", "secret": "hmac-verify-secret",
                "sig_header": "x-hub-signature-256", "max_per_hour": 60},
      "deploy": {"mode": "task", "agent_id": 3,
                 "task_name": "Webhook deploy",
                 "tree": {"act": "log_event",
                          "params": {"message": "payload: {{hook_json}}"}}}
    }

Per hook:
  mode        "log" (append to the jail journal + event bell) or
              "task" (submit a REAL kernel task through ctx.tasks_submit —
              the same guards as the API 1.3 hook: tree validator, active
              agent, per-plugin daily cap);
  secret      HMAC-SHA256 secret. REQUIRED while `verify_hmac` is
              `required` (the default); with `verify_hmac: optional` the
              hook may run without one — and if a secret IS set, the
              signature is still enforced;
  verify_hmac "required" (default) | "optional" — per-hook override of the
              plugin-wide setting (config `verify_hmac`, seeded by the
              TARELGO_WEBHOOK_HMAC_REQUIRED env var, default required);
  sig_header  signature header (default x-hub-signature-256),
              "sha256=<hex>" or a bare hex string;
  allow_ips   optional comma list of IPs/CIDR networks that may call the hook;
  max_per_hour optional per-hook hourly cap (default 60);
  dedupe      on by default: an identical body within 1 hour is skipped
              (GitHub retries deliveries; a patrol tree must not double-run).

Tree templates may use {{hook_json}} (compact JSON of the payload),
{{hook_raw}} (raw body text), {{hook_ip}}, {{hook_id}} — replaced in string
values before submission, so the payload rides INSIDE the task.

Pair it with notify-hub: a "task" tree can end in notify_send and the event
lands in your Telegram. Composition in trees, not plugin-to-plugin calls.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time
from contextlib import closing
from pathlib import Path

import sqlite3

CTX = None

JOURNAL = "ingested.jsonl"
DEDUPE_H = 1                # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
JOURNAL_LINE_CAP = 3000     # per-line cap (payload excerpt included)
MAX_HOOKS = 50
RATE_LOCK = threading.Lock()
# plugin-wide HMAC policy, resolved at load:
# per-hook field > config verify_hmac > env TARELGO_WEBHOOK_HMAC_REQUIRED
# > "required". Never anything else — the default is fail-closed.
_hmac_default = "required"
_hmac_optional_warned: set[str] = set()


# ------------------------------------------------------------- tiny helpers
def _scrub(text: str) -> str:
    out = str(text)
    for h in _hooks().values():
        s = h.get("secret")
        if s:
            out = out.replace(str(s), "***")
    return out[:400]


def _hooks() -> dict:
    raw = ""
    try:
        raw = CTX.secret("hooks_json") if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret == empty hub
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
    for hid, h in list(data.items())[:MAX_HOOKS]:
        if isinstance(h, dict) and h.get("mode") in ("log", "task"):
            out[str(hid)[:64]] = h
    return out


def _pick_hook(event: dict) -> tuple[str | None, dict | None, str]:
    hooks = _hooks()
    if not hooks:
        return None, None, "no hooks configured — fill the hooks_json secret"
    asked = ((event.get("query") or {}).get("hook")
             or (event.get("headers") or {}).get("x-hub-id") or "").strip()
    if not asked:
        if len(hooks) == 1:
            hid, h = next(iter(hooks.items()))
            return hid, h, ""
        return None, None, ("hook id required: append ?hook=<id> to the URL "
                            "or send the X-Hub-Id header")
    h = hooks.get(asked)
    if h is None:
        return None, None, f"hook '{asked[:40]}' is not defined in hooks_json"
    return asked, h, ""


def _journal(event: dict, hid: str, note: str, matched: bool) -> None:
    """One rotated-ish JSONL line per delivery (meta + short excerpt)."""
    path = Path(CTX.data_path(JOURNAL))
    payload = event.get("json")
    excerpt = json.dumps(payload, ensure_ascii=False) if payload is not None \
        else str(event.get("raw_text") or "")
    line = {
        "ts": event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "hook": hid,
        "ip": event.get("ip"),
        "matched": matched,
        "size": len(str(event.get("raw_text") or "")),
        "note": note[:200],
        "excerpt": excerpt[:800],
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


def _dedupe_seen(hid: str, body: str) -> bool:
    """True if this exact (hook, body) arrived within the last hour."""
    path = CTX.data_path("dedupe.jsonl")
    now = time.time()
    h = hashlib.sha256(f"{hid}|{body}".encode()).hexdigest()
    rows = []
    seen = False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    ts, hh = ln.strip().split("|", 1)
                except ValueError:
                    continue
                if now - float(ts) < DEDUPE_H * 3600:
                    rows.append((ts, hh))
                    if hh == h:
                        seen = True
    except FileNotFoundError:
        pass
    if not seen:
        rows.append((str(now), h))
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for ts, hh in rows[-5000:]:
            fh.write(f"{ts}|{hh}\n")
    tmp.replace(path)
    return seen


def _rate_ok(hid: str, max_per_hour: int) -> bool:
    """Per-hook hourly cap, counted in the plugin's own SQLite state file
    (no kernel imports: plugins stay decoupled from kernel internals)."""
    bucket = time.strftime("%Y%m%d%H")
    path = CTX.data_path("state.db")
    with closing(sqlite3.connect(path, timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS rate("
                    " hid TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(hid, bucket))")
        row = con.execute("SELECT count FROM rate WHERE hid=? AND bucket=?",
                          [hid, bucket]).fetchone()
        used = int(row[0]) if row else 0
        if used >= max_per_hour:
            return False
        con.execute("INSERT INTO rate(hid, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(hid, bucket) DO UPDATE SET count=count+1",
                    [hid, bucket])
    return True


def _allow_ip(event: dict, allow: str) -> bool:
    ip = str(event.get("ip") or "")
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for part in allow.replace(" ", "").split(","):
        if not part:
            continue
        try:
            if addr in ipaddress.ip_network(part, strict=False):
                return True
        except ValueError:
            continue
    return False


def _verify_sig(event: dict, secret: str, header: str) -> tuple[bool, str]:
    sig = (event.get("headers") or {}).get(header.lower(), "")
    body = str(event.get("raw_text") or "")
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    provided = sig.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    if not provided:
        return False, f"signature header '{header}' missing"
    if not hmac.compare_digest(provided.lower(), expected):
        return False, "HMAC signature mismatch"
    return True, ""


def _audit(ctx, event: str, data: dict) -> None:
    """One refusal/warning into the security-audit journal through the
    event bus (names must be declared in plugin.yaml `events`; on a
    pre-2.0 kernel the emit is skipped and the log line remains)."""
    try:
        ctx.event_emit(event, data)
    except Exception:  # noqa: BLE001 — audit must never break the door
        pass
    ctx.log("warn", f"security: {event} "
                    f"{json.dumps(data, ensure_ascii=False)[:200]}")


def _resolve_policy(hook: dict) -> str:
    """HMAC policy for one hook: the per-hook `verify_hmac` field wins,
    then the plugin-wide default resolved at load. Only two states exist:
    required (fail-closed) or optional (an explicit admin decision)."""
    per_hook = str(hook.get("verify_hmac") or "").strip().lower()
    if per_hook in ("required", "optional"):
        return per_hook
    return _hmac_default


def _inject(tree: dict, repl: dict) -> dict:
    """Placeholder injection: {{hook_json}} / {{hook_raw}} / {{hook_ip}} /
    {{hook_id}} inside string values (walked recursively)."""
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
        return node
    return walk(tree)


# ------------------------------------------------------------- hook: ingest
def on_load(ctx) -> None:
    """Resolve the plugin-wide HMAC policy (config > env > required) and
    shout into the security-audit journal for every hook that runs with
    `verify_hmac: optional` — at EVERY startup, per the fail-closed wave
    spec. Refusals at delivery time land in the same journal."""
    global CTX, _hmac_default, _hmac_optional_warned
    CTX = ctx
    _hmac_optional_warned = set()
    try:
        cfg_val = (ctx.config("verify_hmac") or "").strip().lower()
    except Exception:  # noqa: BLE001 — undeclared key on an old kernel
        cfg_val = ""
    env_val = (os.environ.get("TARELGO_WEBHOOK_HMAC_REQUIRED") or "").strip().lower()
    if cfg_val in ("required", "optional"):
        _hmac_default = cfg_val
    elif env_val in ("0", "false", "no", "optional"):
        _hmac_default = "optional"
    else:
        _hmac_default = "required"   # TARELGO_WEBHOOK_HMAC_REQUIRED=true too
    optional_hooks = [hid for hid, h in _hooks().items()
                      if _resolve_policy(h) == "optional"]
    if optional_hooks:
        _audit(ctx, "custom.webhook.hmac_optional",
               {"hooks": optional_hooks,
                "note": "HMAC verification is OFF for these hooks — "
                        "unsigned deliveries are accepted; set a secret "
                        "or delete verify_hmac: optional"})
    ctx.log("info", f"webhook-hub loaded — HMAC {_hmac_default} by default, "
                    f"{len(_hooks())} hook(s), "
                    f"{len(optional_hooks)} optional-HMAC hook(s)")


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4 inbound webhook hook. The kernel already authenticated
    the bearer key, capped the body and counted the delivery. Auth-level
    refusals here are fail-closed: no secret => no execution."""
    global CTX
    CTX = ctx
    hid, hook, err = _pick_hook(event)
    if hook is None:
        ctx.log("warn", f"webhook refused: {_scrub(err)}")
        raise ValueError(err)

    allow = str(hook.get("allow_ips") or "").strip()
    if allow and not _allow_ip(event, allow):
        ctx.log("warn", f"hook '{hid}' refused sender IP {event.get('ip')} "
                        "(not in allow_ips)")
        raise ValueError("sender IP is not allowed for this hook")

    # ---- fail-closed HMAC gate (v1.1) -----------------------------------
    # required (default): no secret => refused, bad signature => refused.
    # optional: only by explicit admin decision; a set secret is still
    # enforced. Every refusal is written to the security-audit journal.
    secret = str(hook.get("secret") or "").strip()
    policy = _resolve_policy(hook)
    if not secret and policy == "required":
        _audit(ctx, "custom.webhook.rejected_no_secret",
               {"hook": hid, "mode": hook.get("mode"),
                "ip": event.get("ip"),
                "note": "verify_hmac=required (default) but no secret "
                        "configured — delivery refused"})
        ctx.log("warn", f"hook '{hid}' refused: verify_hmac=required "
                        "but the hook has no secret")
        raise ValueError("401 refused: HMAC required but no secret "
                         "configured for this hook")
    if secret:
        header = str(hook.get("sig_header") or "x-hub-signature-256").strip()
        ok, err = _verify_sig(event, secret, header)
        if not ok:
            _audit(ctx, "custom.webhook.rejected_bad_hmac",
                   {"hook": hid, "mode": hook.get("mode"),
                    "ip": event.get("ip"), "reason": err})
            ctx.log("warn", f"hook '{hid}' signature rejected: {_scrub(err)}")
            raise ValueError(f"401 refused: {err}")
    elif policy == "optional":
        # explicit admin decision, warned about at every startup; mark the
        # journal row so unsigned deliveries are always traceable
        if hid not in _hmac_optional_warned:
            _hmac_optional_warned.add(hid)
            ctx.log("warn", f"hook '{hid}' accepts UNSIGNED deliveries "
                            "(verify_hmac=optional)")

    max_per_hour = int(hook.get("max_per_hour") or DEFAULT_MAX_PER_HOUR)
    if not _rate_ok(hid, max_per_hour):
        ctx.log("warn", f"hook '{hid}' hourly cap reached ({max_per_hour})")
        raise ValueError(f"hourly cap reached for hook '{hid}'")

    body = str(event.get("raw_text") or "")
    if hook.get("dedupe", True) and _dedupe_seen(hid, body):
        _journal(event, hid, "skipped duplicate", False)
        ctx.log("info", f"hook '{hid}': duplicate delivery skipped "
                        f"(identical body within {DEDUPE_H}h)")
        return

    mode = hook.get("mode")
    if mode == "task":
        agent_id = hook.get("agent_id")
        tree = hook.get("tree")
        name = str(hook.get("task_name") or f"Webhook '{hid}'")
        if not isinstance(tree, dict):
            _journal(event, hid, "task refused: tree missing", False)
            raise ValueError("mode task needs a 'tree' object in hooks_json")
        payload = event.get("json")
        repl = {
            "{{hook_json}}": json.dumps(payload, ensure_ascii=False)[:8000]
            if payload is not None else body[:8000],
            "{{hook_raw}}": body[:8000],
            "{{hook_ip}}": str(event.get("ip") or ""),
            "{{hook_id}}": hid,
        }
        ok, detail = CTX.tasks_submit(agent_id, name, _inject(tree, repl))
        if not ok:
            _journal(event, hid, f"task refused: {detail}", False)
            raise ValueError(f"task not submitted: {_scrub(detail)}")
        _journal(event, hid, "task submitted: " + str(detail)
                 + ("" if secret else " [unsigned, verify_hmac=optional]"),
                 True)
        ctx.log("info", f"hook '{hid}' -> task: {detail}")
        return

    # mode == "log"
    note = "logged" + ("" if secret else " [unsigned, verify_hmac=optional]")
    _journal(event, hid, note, True)
    payload = event.get("json")
    excerpt = json.dumps(payload, ensure_ascii=False)[:300] if payload is not None \
        else body[:300]
    ctx.log("info", f"hook '{hid}' <- {event.get('ip')}: {excerpt}")


# ------------------------------------------------------------- action
def action_hub_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `hub_tail`: recent ingest journal rows -> {hub.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    hid = str(params.get("hook_id") or "").strip()
    path = CTX.data_path(JOURNAL)
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    if hid:
        rows = [r for r in rows if r.get("hook") == hid]
    rows = rows[-n:]
    lines = [f"{r.get('ts')} [{r.get('hook')}] {r.get('note')} "
             f"(ip {r.get('ip')}, {r.get('size')}B)"
             for r in rows]
    text = "\n".join(lines) or "no ingested events yet"
    try:
        run_ctx.setdefault("vars", {})["hub"] = {"events": rows, "text": text}
    except Exception:  # noqa: BLE001
        pass
    return True, text
