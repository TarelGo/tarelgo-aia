# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — behavioral-anomaly-detector v1.0 (Plugin API 2.0, S3).

The part2 spec: static rules miss the slow drift — an agent formally
doing "allowed" things in unusual sequences or with unusual arguments
(goal drift, tool abuse, scope violations). This plugin is the SENSOR
for that layer: it learns a per-agent behavioral fingerprint from real
outcomes and signals the deviations.

  profile (per agent): {tools: {action: count},
                        transitions: {"prev|action": count},
                        hosts: {host: count}, events: N, updated: ts}

Anomalies (each -> meta.security.anomaly mark + custom.anomaly.detected
for security-audit):
  unfamiliar_tool  — the agent runs an action its profile has seen
                     fewer than min_seen times (after learning);
  unusual_sequence — a transition (prev|action) never recorded in a
                     profile with >= min_events events;
  new_host         — http_call to a hostname the profile never saw;
  burst            — more than burst_cap tool calls inside ONE run.

Design constraints: observation only (it NEVER blocks — enforcement
belongs to tool-call-policy-enforcer), deterministic, no LLM, no
network. State is one JSON file in the fs jail, bounded (64 agents,
64 tools each, 512 transitions each) and rewritten at most once per
second. The learning window (learn_days) is counted from the profile's
first event; after it, checks fire — and the profile KEEPS updating on
every real outcome, so legitimate drift becomes the new normal instead
of a permanent alarm.
"""
import json
import threading
import time

from aia.plugins.hooks import allow, modify

CTX = None
_lock = threading.Lock()
_state: dict = {"loaded": False, "dirty": 0.0, "profiles": {}}
_prev_in_run: dict = {}          # run_id -> last action seen (sequence)
_run_counts: dict = {}           # run_id -> tool call count (burst)
_INMEM_CAP = 512
_FILE = "profiles.json"

AGENTS_CAP = 64
TOOLS_CAP = 64
TRANSITIONS_CAP = 512


def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _int_cfg(key: str, default: int) -> int:
    try:
        return max(0, min(10_000, int(_cfg(key, str(default)))))
    except (TypeError, ValueError):
        return default


def _load() -> None:
    if _state["loaded"]:
        return
    try:
        path = CTX.data_path(_FILE)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _state["profiles"] = data.get("profiles") or {}
        _state["loaded"] = True
    except Exception:  # noqa: BLE001 — a broken profile = fresh learning
        _state["loaded"] = True


def _save() -> None:
    """At most one disk write per second; the rest is memory."""
    now = time.time()
    if now - _state["dirty"] < 1.0:
        return
    _state["dirty"] = now
    try:
        path = CTX.data_path(_FILE)
        path.write_text(json.dumps({"profiles": _state["profiles"]},
                                   ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a run
        pass


def _agent_key(meta: dict) -> str:
    agent_id = meta.get("agent_id")
    return f"a:{agent_id}" if agent_id is not None else "a:unknown"


def _profile(key: str) -> dict:
    profs = _state["profiles"]
    if key not in profs:
        if len(profs) >= AGENTS_CAP:
            # drop the stalest profile to stay bounded
            stale = min(profs, key=lambda k: profs[k].get("updated", 0))
            profs.pop(stale, None)
        profs[key] = {"tools": {}, "transitions": {}, "hosts": {},
                      "events": 0, "first": time.time(), "updated": 0.0}
    return profs[key]


def _profile_ready(prof: dict) -> bool:
    window = _int_cfg("learn_days", 3)
    if window == 0:
        return False
    age_days = (time.time() - float(prof.get("first") or 0)) / 86_400
    return age_days >= window


def _bump(prof: dict, action: str, host: str) -> None:
    tools = prof.setdefault("tools", {})
    tools[action] = tools.get(action, 0) + 1
    if len(tools) > TOOLS_CAP:
        least = min(tools, key=tools.get)
        tools.pop(least, None)
        tools[action] = tools.get(action, 1)
    if host:
        hosts = prof.setdefault("hosts", {})
        hosts[host] = hosts.get(host, 0) + 1
        if len(hosts) > TOOLS_CAP:
            least = min(hosts, key=hosts.get)
            hosts.pop(least, None)
    prof["events"] = int(prof.get("events", 0)) + 1
    prof["updated"] = time.time()


def _record_transition(prof: dict, prev: str, action: str) -> None:
    trans = prof.setdefault("transitions", {})
    pair = f"{prev}|{action}"
    trans[pair] = trans.get(pair, 0) + 1
    if len(trans) > TRANSITIONS_CAP:
        least = min(trans, key=trans.get)
        trans.pop(least, None)


def _flag(meta: dict, kind: str, detail: str, payload: dict) -> dict:
    meta = dict(meta or {})
    meta["security"] = dict(meta.get("security") or {}) | {
        "anomaly": {"kind": kind, "detail": detail[:160]}}
    _emit(kind, meta, detail)
    return modify({**payload, "meta": meta})


def _emit(kind: str, meta: dict, detail: str) -> None:
    try:
        if CTX is not None:
            CTX.event_emit("custom.anomaly.detected",
                           {"kind": kind, "detail": detail[:200],
                            "agent": meta.get("agent_name", ""),
                            "agent_id": meta.get("agent_id"),
                            "run_id": meta.get("run_id"),
                            "source": meta.get("source", "")})
    except Exception:  # noqa: BLE001
        pass


def _host_of(url_value: str) -> str:
    from urllib.parse import urlparse
    raw = str(url_value or "").strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        return (urlparse(raw).hostname or "").lower()
    except ValueError:
        return ""


# ----------------------------------------------------------------- hooks
def before_tool_call(payload: dict) -> dict:
    """Learn from the attempt (the attempt IS behavior: params, hosts,
    sequences are all visible here), then check it against the agent's
    profile. Learning always happens; checks only after the learning
    window. Observation only — never blocks, only marks and emits."""
    action = str(payload.get("action") or "")
    meta = dict(payload.get("meta") or {})
    if action == "wait_approval":
        return allow()
    _load()
    run_id = meta.get("run_id")
    key = _agent_key(meta)
    burst_cap = _int_cfg("burst_cap", 40)
    params = payload.get("params") or {}
    host = _host_of(params.get("url", "")) if action == "http_call" else ""
    prev = _prev_in_run.get(run_id, "") if run_id is not None else ""

    with _lock:
        prof = _profile(key)

        # burst watch counts every call, learning or not
        if run_id is not None:
            count = _run_counts.get(run_id, 0) + 1
            _run_counts[run_id] = count
            if len(_run_counts) > _INMEM_CAP:
                _run_counts.pop(next(iter(_run_counts)))
            if burst_cap and count > burst_cap:
                return _flag(meta, "burst",
                             f"{count} tool calls in one run", payload)

        # CHECKS first — against the profile BEFORE this call lands in it
        if _profile_ready(prof):
            min_seen = max(1, _int_cfg("min_seen", 3))
            seen = int(prof.get("tools", {}).get(action, 0))
            if seen < min_seen:
                return _flag(meta, "unfamiliar_tool",
                             f"{action} seen {seen}x (< {min_seen})",
                             payload)
            if prev and int(prof.get("events", 0)) >= \
                    _int_cfg("min_events", 30):
                pair = f"{prev}|{action}"
                if pair not in (prof.get("transitions") or {}):
                    return _flag(meta, "unusual_sequence",
                                 f"{prev} -> {action} never seen", payload)
            if action == "http_call" and host:
                if host not in (prof.get("hosts") or {}):
                    return _flag(meta, "new_host",
                                 f"http_call to {host} never seen", payload)

        # then LEARN: the attempt becomes the new normal
        _bump(prof, action, host)
        _record_transition(prof, prev, action)
        if run_id is not None:
            _prev_in_run[run_id] = action
            if len(_prev_in_run) > _INMEM_CAP:
                _prev_in_run.pop(next(iter(_prev_in_run)))
        _save()
    return allow()


# ---------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", f"behavioral-anomaly-detector loaded — learn_days="
                    f"{_int_cfg('learn_days', 3)}, burst_cap="
                    f"{_int_cfg('burst_cap', 40)}")


def on_unload(ctx) -> None:
    ctx.log("info", "behavioral-anomaly-detector unloaded")


# --------------------------------------------------------------- actions
def action_anomaly_profile(params: dict, run_ctx: dict) -> tuple[bool, str]:
    _load()
    with _lock:
        profs = {k: dict(v) for k, v in _state["profiles"].items()}
    target = str(params.get("agent") or "").strip()
    if target:
        profs = {k: v for k, v in profs.items() if k == f"a:{target}"
                 or k.endswith(f":{target}")}
    if not profs:
        return True, "no profiles yet (fresh install or empty window)"
    lines = []
    for key in sorted(profs)[:16]:
        p = profs[key]
        top_tools = sorted(p.get("tools", {}).items(),
                           key=lambda kv: -kv[1])[:6]
        lines.append(f"{key}: {p.get('events', 0)} events, tools "
                     + ", ".join(f"{t}x{n}" for t, n in top_tools)
                     + f", hosts {len(p.get('hosts', {}))}")
    facts = run_ctx.setdefault("facts", {})
    facts["anomaly_profile"] = {k: v.get("events", 0)
                                for k, v in profs.items()}
    return True, "; ".join(lines)[:280]


def action_anomaly_reset(params: dict, run_ctx: dict) -> tuple[bool, str]:
    _load()
    with _lock:
        _state["profiles"] = {}
        _prev_in_run.clear()
        _run_counts.clear()
        _state["dirty"] = 0.0
        _save()
    facts = run_ctx.setdefault("facts", {})
    facts["anomaly_reset"] = True
    return True, "behavioral profiles wiped — fresh learning window"
