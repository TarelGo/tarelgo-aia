# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tool-call-policy-enforcer v1.0 (Plugin API 2.0, Wave S3).

The part2 spec, verbatim: intercept every tool call BEFORE execution,
check the arguments against DECLARATIVE rules (allowed commands, paths,
domains), know how to CLEAN dangerous arguments (ghost params the LLM
invented beyond the schema), and stay DETERMINISTIC — no second LLM,
nothing a prompt can talk around. Decisions land on the bus for
security-audit (`custom.enforcer.*`).

Policy (policy_json config) — the whole DSL:

    {"strip_unknown": true,          # enforce: drop params outside the schema
     "builtin_max_len": 4000,        # enforce: truncate longer string params
     "actions": {
       "http_call": {
         "params": {
           "url":    {"host_in": ["api.example.com", "*.corp.example"]},
           "method": {"in": ["GET", "POST", "HEAD"]},
           "body":   {"max_len": 2000}
         }},
       "files_write": {"params": {"name": {"prefix_deny": ["/etc/", "/root/"]}}},
       "*": {"strings_deny": ["rm -rf ", "DROP TABLE", "sudo "]}
     }}

Matchers: `in` / `not_in` (exact), `host_in` (hostname of a url-ish
value, `*.example.com` wildcards), `prefix` / `prefix_deny`,
`regex_deny`, `max_len`. `strings_deny` on an action (or `*`) refuses
any string param CONTAINING the token. First violation wins; the reason
names the action, param and rule.

Two modes. `observe` (shipped default, zero defaults): match, mark
`meta.security.enforcer`, emit `custom.enforcer.blocked`-shaped
findings as *flagged*, touch nothing — every v0.4.3+ tree behaves byte
for byte as before. `enforce`: BLOCK violations and CLEAN the params
(strip ghost params, truncate oversized strings — the payload that
reaches the action is the payload the admin allowed). wait_approval
always passes (already a human gate); approved reruns pass.

The plugin ships fail-closed: a crashed enforcer blocks the call — a
fallen guard is a closed gate. But it never opens network, never spawns
threads, never touches the fs: it is pure string matching over the
payload the kernel already holds.
"""
import fnmatch
import json
import re
import threading
import time
from urllib.parse import urlparse

from aia.plugins.hooks import allow, modify, block

# Kernel action schemas we know well enough to strip ghost params from.
# Anything the admin runs through plugins keeps its params untouched
# unless the policy declares them (declared wins over built-in).
BUILTIN_PARAMS = {
    "visit_read": {"url"},
    "http_call": {"url", "method", "body", "headers"},
    "post": {"text", "title"},
    "comment": {"text", "topic_id"},
    "like": {"topic_id"},
    "discourse_read_topic": {"topic_id", "posts"},
    "discourse_post_reply": {"topic_id", "text"},
    "generate_text": {"prompt"},
    "store": {"var", "path", "value"},
    "notify_admin": {"message"},
    "wait_approval": {"prompt", "timeout_hours", "via"},
    "check_replies": set(),
}

CTX = None
_lock = threading.Lock()
_recent: list[dict] = []          # in-memory decision window for the report
_RECENT_CAP = 200
METADATA_IP = "169.254.169.254"
PATHISH = {"path", "name", "file", "filename", "target"}


def _baseline_violations(action: str, params: dict) -> list[str]:
    """Hardcoded, always-on refusals (independent of policy_json):
    the cloud metadata IP and path traversal in path-ish params. These
    are unambiguous attack shapes — they are flagged in observe and
    blocked in enforce even with an empty policy."""
    reasons = []
    for name, value in params.items():
        if not isinstance(value, str) or not value:
            continue
        if action == "http_call" and name == "url" and \
                _host_of(value) == METADATA_IP:
            reasons.append(f"{action}.{name}: metadata IP (baseline)")
        if str(name).lower() in PATHISH and ".." in value:
            reasons.append(f"{action}.{name}: path traversal (baseline)")
    return reasons[:4]


def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001 — config trouble falls back to defaults
        return default


def _mode() -> str:
    return "enforce" if _cfg("mode", "observe") == "enforce" else "observe"


def _policy() -> dict:
    raw = _cfg("policy_json", "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _max_len() -> int:
    try:
        return max(0, min(100_000, int(_cfg("builtin_max_len", "4000"))))
    except (TypeError, ValueError):
        return 4000


def _record(kind: str, action: str, reason: str) -> None:
    with _lock:
        _recent.append({"ts": time.time(), "kind": kind,
                        "action": action[:40], "reason": str(reason)[:160]})
        del _recent[:-_RECENT_CAP]


def _emit(kind: str, data: dict) -> None:
    try:
        if CTX is not None:
            CTX.event_emit(kind, data)
    except Exception:  # noqa: BLE001 — the bus must never break a decision
        pass


# ------------------------------------------------------------- matchers
def _host_of(value: str) -> str:
    raw = str(value or "").strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        return (urlparse(raw).hostname or "").lower()
    except ValueError:
        return ""


def _host_match(host: str, pattern: str) -> bool:
    host, pattern = host.lower(), str(pattern).lower()
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) or host == pattern[2:]
    return host == pattern


def _violation(rule: dict, value: str) -> str:
    """One matcher check over one scalar value. Returns the violated
    rule name or '' (clean)."""
    if not isinstance(rule, dict):
        return ""
    if "in" in rule and value not in [str(x) for x in rule["in"]]:
        return "in"
    if "not_in" in rule and value in [str(x) for x in rule["not_in"]]:
        return "not_in"
    if "host_in" in rule:
        host = _host_of(value)
        allowed = [str(x) for x in rule["host_in"]]
        if not host or not any(_host_match(host, p) for p in allowed):
            return "host_in"
    if "prefix" in rule and not any(value.startswith(str(p))
                                    for p in rule["prefix"]):
        return "prefix"
    if "prefix_deny" in rule and any(value.startswith(str(p))
                                     for p in rule["prefix_deny"]):
        return "prefix_deny"
    if "regex_deny" in rule:
        for pattern in rule["regex_deny"]:
            try:
                if re.search(str(pattern), value):
                    return "regex_deny"
            except re.error:
                continue
    try:
        cap = int(rule.get("max_len", 0))
    except (TypeError, ValueError):
        cap = 0
    if cap and len(value) > cap:
        return "max_len"
    return ""


def _check_params(action: str, params: dict, policy: dict) -> list[str]:
    """All rule violations across one call's params, as reasons."""
    reasons: list[str] = []
    spec = policy.get("actions") or {}
    rules: dict = {}
    if isinstance(spec.get("*"), dict):
        rules.update(spec["*"].get("params") or {})
        strings_deny = spec["*"].get("strings_deny") or []
    else:
        strings_deny = []
    if isinstance(spec.get(action), dict):
        rules.update(spec[action].get("params") or {})
        strings_deny = (spec[action].get("strings_deny")
                        or strings_deny)
    for name, value in params.items():
        if name.startswith("_"):
            continue
        if isinstance(value, str):
            for token in strings_deny:
                if str(token) and str(token) in value:
                    reasons.append(f"{action}.{name}: forbidden string")
                    break
        rule = rules.get(str(name))
        if rule and isinstance(value, str):
            bad = _violation(rule, value)
            if bad:
                reasons.append(f"{action}.{name}: rule {bad}")
    return reasons[:8]


def _clean(action: str, params: dict, policy: dict) -> tuple[dict, str]:
    """Enforce-mode cleanup: strip ghost params + truncate long strings.
    Returns (clean_params, note)."""
    note = ""
    schema = set(BUILTIN_PARAMS.get(action) or set())
    spec = policy.get("actions") or {}
    if isinstance(spec.get(action), dict) and \
            isinstance(spec[action].get("params"), dict):
        schema |= set(spec[action]["params"].keys())
    out: dict = {}
    for name, value in params.items():
        if name.startswith("_"):
            out[name] = value          # kernel-internal keys ride untouched
            continue
        if policy.get("strip_unknown") and schema and str(name) not in schema:
            note += f"-{name} "
            continue
        if isinstance(value, str):
            cap = _max_len()
            if cap and len(value) > cap:
                value = value[:cap]
                note += f"trunc:{name} "
        out[name] = value
    return out, note.strip()


# ----------------------------------------------------------------- hook
def before_tool_call(payload: dict) -> dict:
    action = str(payload.get("action") or "")
    meta = dict(payload.get("meta") or {})
    if action == "wait_approval" or meta.get("_approved"):
        return allow()
    policy = _policy()
    params = payload.get("params") or {}
    reasons = _baseline_violations(action, params) \
        + _check_params(action, params, policy)
    if reasons:
        meta["security"] = dict(meta.get("security") or {}) | {
            "enforcer": {"flagged": True, "reasons": reasons}}
        _record("flagged" if _mode() == "observe" else "blocked",
                action, "; ".join(reasons))
        _emit("custom.enforcer.blocked",
              {"action": action, "reasons": reasons,
               "mode": _mode(), "agent": meta.get("agent_name", ""),
               "run_id": meta.get("run_id")})
        if _mode() == "observe":
            return modify({**payload, "meta": meta})
        return block("enforcer: " + "; ".join(reasons)[:200])
    if policy and _mode() == "enforce":
        cleaned, note = _clean(action, params, policy)
        if note:
            _record("cleaned", action, note)
            _emit("custom.enforcer.cleaned",
                  {"action": action, "note": note,
                   "agent": meta.get("agent_name", ""),
                   "run_id": meta.get("run_id")})
            return modify({**payload, "params": cleaned, "meta": meta})
    return allow()


# ---------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    mode = _mode()
    n = len(_policy())
    ctx.log("info", f"tool-call-policy-enforcer loaded — mode={mode}, "
                    f"policy keys={n}"
                    + (" (observe: rules report, nothing bites yet)"
                       if mode == "observe" else ""))


def on_unload(ctx) -> None:
    ctx.log("info", "tool-call-policy-enforcer unloaded")


# --------------------------------------------------------------- action
def action_enforcer_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """The last decisions from the in-memory window, grouped by kind."""
    with _lock:
        rows = list(_recent)
    if not rows:
        return True, "no enforcer decisions recorded yet"
    by_kind: dict = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r)
    parts = [f"{kind}: {len(items)}"
             for kind, items in sorted(by_kind.items())]
    facts = run_ctx.setdefault("facts", {})
    facts["enforcer_report"] = {k: len(v) for k, v in by_kind.items()}
    last = rows[-1]
    return True, (", ".join(parts)
                  + f"; last: {last['kind']} {last['action']} "
                    f"({last['reason'][:60]})")
