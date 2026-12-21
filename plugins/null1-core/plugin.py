# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — null1-core v1.1 (Plugin API 2.0, opt-in).

The NULL1 flight deck: the entity-centric VIEWER, RETENTION MANAGER and
BUDGET KEEPER of the pack's logs. Where tarelgo-logs is the raw recorder
(the byte-stable JSONL source of truth, full payloads, FTS5 search),
null1-core is the deck around it — the per-entity index a human actually
reads:

  - it rides the kernel event bus PASSIVELY (same catalogue as the
    recorder, plus the temple identity and the security findings) and
    keeps ONE bounded SQLite deck: who (NULL1), when (ts/day), what
    (kind: llm / tool / hitl / temple / audit / plugin / agent / memory /
    rag), how loud (level), which Trail (run_id) — message capsules only,
    scrubbed by a light DLP, never the raw payloads;
  - the viewer answers per entity: null1_logs (records + the
    "entity -> day -> events" tree), null1_logs_tail, null1_logs_summary
    (errors, tool-calls, top errors, last activity), null1_logs_export
    (jsonl | md — DLP-clean by construction);
  - the cleaning crew: null1_gc applies the retention policies PER CLASS
    (CORE / PLUGIN / OTHER — the breeds of the pride live longest, the
    kernel outlives everyone, strangers expire fast), enforces the
    max_log_mb_per_sigil quotas (oldest debug/info first, error last),
    and honors never_delete_kinds — security_audit and
    compliance_evidence capsules are NEVER deleted, only archived into
    archive/<date>/<entity>.jsonl.gz. Every applied pass emits
    custom.logs.pruned (security-audit 1.2.1 journals it).

Per-source health: the deck tracks the recorder through the bus
(plugin.loaded / plugin.unloaded / plugin.failed). If tarelgo-logs goes
away the deck keeps serving its own index and reports degraded — a
viewer that dies with its source is not a viewer.

BUDGETS (v1.1, the per-NULL1 hard-limits wave): every llm/tool/hitl
movement on the bus is aggregated PER SIGIL into a bounded usage table
(tokens, cost, llm/tool/hitl counts). Limits resolve per NULL1: a
per-sigil override, else the class default (CORE/PLUGIN/OTHER), else 0
(= off). Enforcement: soft = one alert per period (custom.null1.limit_
exceeded, journal warn); hard = the kernel kv snapshot `null1:budget`
carries the deny list, and resource-limiter's hook chain BLOCKS the next
llm/tool call with `denied_by_null1_budget` (fail-closed — the budget
bites at the KERNEL, not after it). Periods roll over naturally with the
calendar day/month; a cleared deny emits custom.null1.budget_reset.
Cost: config `provider_prices` (USD per 1M tokens per provider); unset
providers cost 0 — honest zero until you fill the table.

NAMING (the NULL1 convention, same as temple / sigil-directory): inside
the code/API/DB the field is `sigil` and the value is always NULL1-...;
everything a human sees — panel text, action output, errors, reports —
says NULL1. Action names keep the stable null1_* family.

Identity: NULL1s are issued ONLY by temple (temple_sigil_issue stays the
single source of uniqueness). The deck learns sigil <-> agent_id from
custom.temple.sigil, backfills captured rows when an identity arrives
late, and never invents an identifier.

VPS-minimal: one SQLite file, bounded caps, no threads, no daemons, no
network, fail-open observer. Ships disabled.
"""
import gzip
import json
import os
import re
import sqlite3
import threading
import time

CTX = None
_DB = None
_LOCK = threading.Lock()

KERNEL_EVENTS = [
    "llm.call.started", "llm.call.finished", "llm.call.failed",
    "llm.call.blocked",
    "tool.call.started", "tool.call.finished", "tool.call.failed",
    "tool.call.blocked",
    "approval.requested", "approval.granted", "approval.denied",
    "plugin.loaded", "plugin.unloaded", "plugin.failed",
    "agent.message.received", "agent.message.sent",
    "memory.write", "memory.read",
    "rag.index.write", "rag.query",
]
IDENTITY_EVENT = "custom.temple.sigil"
PRUNED_EVENT = "custom.logs.pruned"
# kind=audit / security_audit sources (the never-delete families below)
AUDIT_EVENTS = [
    "custom.temple.store", "custom.temple.denied", "custom.temple.import",
    "custom.security.injection", "custom.dlp.finding",
    "custom.limiter.exceeded", PRUNED_EVENT,
    # the sandbox wave (kernel 1.3.3): spawn/kill/limit-breach/refusal
    "custom.sandbox.spawned", "custom.sandbox.exceeded",
    "custom.sandbox.killed", "custom.sandbox.refused",
    # the federation graceful-degradation wave: hub health transitions
    "federation.stale", "federation.unavailable", "federation.revoked",
    # this plugin's own budget signals (archived in the deck as well)
    "custom.null1.limit_exceeded", "custom.null1.budget_reset",
]

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
LEVEL_ORDER = ["debug", "info", "warn", "error"]
NULL1_RE = re.compile(r"^NULL1-[0-9A-Z]{5}(?:-[0-9A-Z]{5}){4}-[0-9A-Z]$")
MSG_CAP = 500
KIND_RE = re.compile(r"^[a-z0-9_]{1,24}$")

# The default retention policies of the TZ: per CLASS, per LEVEL.
_RETENTION_DEFAULT = {
    "CORE":   {"debug": "7d", "info": "30d", "warn": "90d", "error": "365d"},
    "PLUGIN": {"debug": "3d", "info": "14d", "warn": "30d", "error": "90d"},
    "OTHER":  {"debug": "1d", "info": "3d", "warn": "7d", "error": "14d"},
}
_QUOTA_DEFAULT = {"CORE": 512.0, "PLUGIN": 128.0, "OTHER": 32.0}
CLASSES = ("CORE", "PLUGIN", "OTHER")
NEVER_DELETE_DEFAULT = ("security_audit", "compliance_evidence")
BREEDS_CORE_DEFAULT = "PRM,HNT,ADV"     # AIA, AIKI, NEURO
BREEDS_PLUGIN_DEFAULT = "EXT,SQD,TRL"   # extensions, squads, tools

# The recorder whose absence degrades the deck (reported, never fatal)
SOURCE_RECORDER = "tarelgo-logs"

# Light DLP for the capsules (same rules as tarelgo-logs' exports): the
# deck stores scrubbed text only, so every view/export is clean by
# construction.
_DLP_RULES = [
    (re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+"), "[redacted:email]"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
                r"\.[A-Za-z0-9_\-]{10,}"), "[redacted:jwt]"),
    (re.compile(r"\bsk\-[A-Za-z0-9_\-]{16,}"), "[redacted:key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "[redacted:key]"),
    (re.compile(r"\bxox[abposr]\-[A-Za-z0-9\-]{10,}"), "[redacted:key]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted:aws]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer [redacted]"),
    (re.compile(r"@[A-Za-z0-9_]{4,32}\b"), "[redacted:tg]"),
    (re.compile(r"\+\d{7,15}\b"), "[redacted:phone]"),
    (re.compile(r"\b\d{4}[ \-]?\d{4}[ \-]?\d{4}[ \-]?\d{4}\b"),
     "[redacted:card]"),
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    day     TEXT NOT NULL,
    level   TEXT NOT NULL,
    kind    TEXT NOT NULL,
    ev      TEXT,
    sigil   TEXT DEFAULT '',
    agent_id TEXT DEFAULT '',
    rclass  TEXT DEFAULT 'OTHER',
    run_id  TEXT,
    msg     TEXT,
    bytes   INTEGER DEFAULT 0,
    protected INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ev_sigil  ON events(sigil, seq);
CREATE INDEX IF NOT EXISTS idx_ev_agent  ON events(agent_id);
CREATE INDEX IF NOT EXISTS idx_ev_day    ON events(day);
CREATE INDEX IF NOT EXISTS idx_ev_class  ON events(rclass, level);
CREATE TABLE IF NOT EXISTS sigils(
    agent_id TEXT PRIMARY KEY, sigil TEXT, class TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS kvs(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS usage(
    sigil      TEXT NOT NULL,
    day        TEXT NOT NULL,          -- YYYY-MM-DD (local calendar)
    tokens     INTEGER DEFAULT 0,      -- the kernel reports one total per call
    tokens_in  INTEGER DEFAULT 0,      -- provider detail columns (forward-ready;
    tokens_out INTEGER DEFAULT 0,      --  today both stay 0, see README)
    cost_mus   INTEGER DEFAULT 0,      -- micro-USD (integer math, no drift)
    llm        INTEGER DEFAULT 0,
    tool       INTEGER DEFAULT 0,
    hitl       INTEGER DEFAULT 0,
    PRIMARY KEY(sigil, day)
);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day);
CREATE TABLE IF NOT EXISTS usage_min(
    sigil  TEXT NOT NULL,
    minute TEXT NOT NULL,              -- YYYY-MM-DDTHH:MM (local)
    tool   INTEGER DEFAULT 0,
    PRIMARY KEY(sigil, minute)
);
"""

# plugin-name -> last lifecycle state seen on the bus ("up"/"down"/"failed")
_SOURCES = {}


# ------------------------------------------------------------------ helpers
def _cfg(key, default=""):
    try:
        v = CTX.config(key)
        return default if v is None or v == "" else v
    except Exception:
        return default


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _q(sql, args=(), mode="all"):
    cur = _DB.execute(sql, args)
    if mode == "one":
        row = cur.fetchone()
        return dict(row) if row else None
    return [dict(r) for r in cur.fetchall()]


def _exec(sql, args=()):
    with _LOCK:
        _DB.execute(sql, args)
        _DB.commit()


def _ready():
    return CTX is not None and _DB is not None


def _kv_get(key, default=None):
    row = _q("SELECT v FROM kvs WHERE k=?", (key,), "one")
    return row["v"] if row else default


def _kv_set(key, value):
    _exec("INSERT INTO kvs(k, v) VALUES(?,?) "
          "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))


def _scrub(text):
    out = str(text or "")
    for rx, repl in _DLP_RULES:
        try:
            out = rx.sub(repl, out)
        except Exception:
            continue
    return out


def _sigil_short(sigil):
    s = str(sigil or "")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) >= 2:
        return f"{parts[0]}-{parts[1]}…"
    return f"{s[:14]}…"


def _sigil_norm(value):
    return str(value or "").strip().upper()[:64]


def _sigil_valid(sigil):
    return bool(NULL1_RE.match(_sigil_norm(sigil)))


def _entity_label(sigil, agent_id):
    """The human label of an entity (NULL1 first, per the convention)."""
    if sigil:
        return _sigil_short(sigil)
    if agent_id:
        return f"agent:{agent_id}"
    return "(kernel)"


def _entity_safename(sigil, agent_id):
    base = sigil or (f"agent-{agent_id}" if agent_id else "kernel")
    return re.sub(r"[^0-9A-Za-z_.\-]", "_", base)[:64]


def _parse_ttl(raw):
    s = str(raw or "").strip().lower()
    if s in ("", "never", "inf", "none", "0", "false"):
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(h|d|w)?$", s)
    if not m:
        return None
    return float(m.group(1)) * {"h": 3600.0, "d": 86400.0,
                                "w": 604800.0}[m.group(2) or "d"]


def _retention_by_class():
    """class -> {level: seconds | None}. Config `retention_by_class` is a
    JSON object over the defaults of the TZ."""
    out = {}
    for cls in CLASSES:
        out[cls] = {lv: _parse_ttl(ttl)
                    for lv, ttl in _RETENTION_DEFAULT[cls].items()}
    raw = _cfg("retention_by_class", "")
    if raw:
        try:
            conf = json.loads(raw)
            if isinstance(conf, dict):
                for cls, levels in conf.items():
                    c = str(cls).strip().upper()
                    if c in CLASSES and isinstance(levels, dict):
                        for lv, ttl in levels.items():
                            if str(lv).strip().lower() in LEVELS:
                                out[c][str(lv).strip().lower()] = \
                                    _parse_ttl(ttl)
        except (ValueError, TypeError):
            pass
    return out


def _quotas():
    """class -> MB (float). Config `max_log_mb_per_sigil` is JSON."""
    out = dict(_QUOTA_DEFAULT)
    raw = _cfg("max_log_mb_per_sigil", "")
    if raw:
        try:
            conf = json.loads(raw)
            if isinstance(conf, dict):
                for cls, mb in conf.items():
                    c = str(cls).strip().upper()
                    if c in CLASSES:
                        out[c] = max(0.001, min(100000.0, float(mb)))
        except (ValueError, TypeError):
            pass
    return out


def _never_delete_kinds():
    raw = _cfg("never_delete_kinds", ",".join(NEVER_DELETE_DEFAULT))
    return {k.strip().lower() for k in raw.split(",") if k.strip()}


def _classes_breeds():
    core = {c.strip().upper() for c in
            _cfg("classes_core", BREEDS_CORE_DEFAULT).split(",") if c.strip()}
    plugin = {c.strip().upper() for c in
              _cfg("classes_plugin", BREEDS_PLUGIN_DEFAULT).split(",")
              if c.strip()}
    return core, plugin


def _rclass(sigil, breed_cls, agent_id):
    """The retention class of one record's entity:
    CORE = the kernel itself + the breeds of the pride (PRM/HNT/ADV);
    PLUGIN = the extended family (EXT/SQD/TRL);
    OTHER = anyone the identity layer has not classified yet."""
    core, plugin = _classes_breeds()
    if sigil and breed_cls:
        if breed_cls in core:
            return "CORE"
        if breed_cls in plugin:
            return "PLUGIN"
        return "OTHER"
    if sigil:
        return "OTHER"  # identified but unclassified — strangers expire fast
    if not agent_id:
        return "CORE"   # the kernel's own record (no agent at all)
    return "OTHER"


def _kind_of(event):
    if event.startswith("llm."):
        return "llm"
    if event.startswith("tool."):
        return "tool"
    if event.startswith("approval."):
        return "hitl"
    if event.startswith("plugin."):
        return "plugin"
    if event.startswith("agent.message."):
        return "agent"
    if event.startswith("memory."):
        return "memory"
    if event.startswith("rag."):
        return "rag"
    if event.startswith("custom.temple."):
        return "temple"
    if (event.startswith("custom.sandbox.") or event.startswith("federation.")
            or event in ("custom.security.injection", "custom.dlp.finding",
                         "custom.limiter.exceeded")):
        return "security_audit"
    if event.startswith("custom."):
        return "audit"
    return "bus"


_BUS_LEVEL = {
    "llm.call.failed": "error",
    "llm.call.blocked": "warn",
    "tool.call.failed": "error",
    "tool.call.blocked": "warn",
    "plugin.failed": "error",
}


def _event_msg(event, data):
    """A short human capsule of one bus event (k=v fallback)."""
    def q(key):
        return str(data.get(key, "") or "")

    if event == "llm.call.started":
        return f"LLM call started: provider={q('provider')}"
    if event == "llm.call.finished":
        return (f"LLM call finished: provider={q('provider')} "
                f"tokens={q('tokens')} {q('ms')}ms")
    if event == "llm.call.failed":
        return f"LLM call failed: {q('error')}"
    if event == "llm.call.blocked":
        return f"LLM call blocked by '{q('by')}': {q('reason')}"
    if event == "tool.call.started":
        return f"tool call started: {q('action')}"
    if event == "tool.call.finished":
        detail = q("detail")
        return ("tool call finished: " + q("action")
                + (f" — {detail}" if detail else ""))
    if event == "tool.call.failed":
        return f"tool call FAILED: {q('action')} — {q('detail')}"
    if event == "tool.call.blocked":
        return (f"tool call blocked by '{q('by')}': {q('action')}"
                f" — {q('reason')}")
    if event == "approval.requested":
        return (f"approval #{q('approval')} requested via {q('via')}: "
                f"{q('prompt')[:120]}")
    if event in ("approval.granted", "approval.denied"):
        verdict = "granted" if event == "approval.granted" else "denied"
        return f"approval #{q('approval')} {verdict}"
    if event in ("plugin.loaded", "plugin.unloaded", "plugin.failed"):
        verb = {"plugin.loaded": "loaded", "plugin.unloaded": "unloaded",
                "plugin.failed": "FAILED"}[event]
        return f"plugin {verb}: {q('plugin')}" + \
            (f" — {q('reason')}" if verb == "FAILED" else "")
    if event in ("agent.message.received", "agent.message.sent"):
        way = "received" if event.endswith("received") else "sent"
        return f"message {way}: {q('agent_name')} ({q('role')}, " \
               f"{q('len')} chars)"
    if event.startswith("custom.temple."):
        return f"temple {event.rsplit('.', 1)[-1]}: {q('detail') or q('reason') or 'ok'}"
    if event == PRUNED_EVENT:
        return (f"logs pruned by {q('source') or 'unknown'}: "
                f"{q('records_removed')} record(s)")
    parts = []
    for key, value in list(data.items())[:6]:
        sv = str(value)
        if len(sv) > 120:
            sv = f"<{len(sv)} chars>"
        parts.append(f"{key}={sv}")
    return f"{event}: " + (" ".join(parts) or "(empty payload)")


def _max_events():
    try:
        return max(100, min(2_000_000, int(float(_cfg("max_events",
                                                      "200000")))))
    except (TypeError, ValueError):
        return 200000


def _max_events_per_sigil():
    try:
        return max(100, min(500_000, int(float(_cfg("max_events_per_sigil",
                                                    "50000")))))
    except (TypeError, ValueError):
        return 50000


def _evict():
    """Bound the deck: beyond max_events the quietest oldest rows go
    first; protected kinds are exempt (the deck never silently loses
    security evidence — gc archives it instead)."""
    cap = _max_events()
    row = _q("SELECT COUNT(*) c FROM events WHERE protected=0", (), "one")
    excess = (row["c"] or 0) - cap
    if excess > 0:
        _exec("DELETE FROM events WHERE seq IN "
              "(SELECT seq FROM events WHERE protected=0 "
              "ORDER BY seq ASC LIMIT ?)", (excess,))
    per = _max_events_per_sigil()
    for row in _q("SELECT sigil, COUNT(*) c FROM events "
                  "WHERE protected=0 AND sigil<>'' GROUP BY sigil "
                  "HAVING c > ? LIMIT 64", (per,)):
        _exec("DELETE FROM events WHERE seq IN "
              "(SELECT seq FROM events WHERE protected=0 AND sigil=? "
              "ORDER BY seq ASC LIMIT ?)",
              (row["sigil"], row["c"] - per))


# ----------------------------------------------------------- budgets (v1.1)
ENFORCEMENT_MODES = ("off", "soft", "hard")
LIMIT_KEYS = ("tokens_per_day", "cost_per_month", "tool_calls_per_min")
# The enforcement contract with resource-limiter is a FILE, not an import:
# null1-core stays a zero-kernel-coupling observer, the limiter reads the
# snapshot atomically from data/plugins/null1-core/budget_snapshot.json.
_SNAPSHOT_FILE = "budget_snapshot.json"
_SNAPSHOT_SIGIL_CAP = 256


def _enforcement():
    mode = str(_cfg("enforcement", "soft")).strip().lower()
    return mode if mode in ENFORCEMENT_MODES else "soft"


def _limit_defaults():
    """class -> {limit_key: value}. Config `limit_defaults` is JSON over
    all-zero defaults (0 = the limit is OFF — the pack never blocks
    anything until the admin writes a ceiling)."""
    out = {cls: {k: 0 for k in LIMIT_KEYS} for cls in CLASSES}
    raw = _cfg("limit_defaults", "")
    if raw:
        try:
            conf = json.loads(raw)
            if isinstance(conf, dict):
                for cls, limits in conf.items():
                    c = str(cls).strip().upper()
                    if c in CLASSES and isinstance(limits, dict):
                        for k, v in limits.items():
                            if k in LIMIT_KEYS:
                                out[c][k] = max(0, float(v))
        except (ValueError, TypeError):
            pass
    return out


def _limit_overrides():
    """Admin-set per-NULL1 (or class:CORE) overrides, persisted in kv."""
    raw = _kv_get("null1:limit_overrides", "")
    try:
        conf = json.loads(raw) if raw else {}
        return conf if isinstance(conf, dict) else {}
    except ValueError:
        return {}


def _prices():
    """provider -> USD per 1M tokens. Config `provider_prices` is JSON;
    an unlisted provider costs 0 (honest zero)."""
    raw = _cfg("provider_prices", "")
    try:
        conf = json.loads(raw) if raw else {}
        return conf if isinstance(conf, dict) else {}
    except ValueError:
        return {}


def _price_of(provider):
    try:
        return max(0.0, float(_prices().get(str(provider or ""), 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _rclass_of(sigil):
    return _rclass(sigil, _breed_of(sigil), "x" if sigil else "")


def _effective_limits(sigil):
    """override(sigil) -> override(class:X) -> default(class)."""
    rclass = _rclass_of(sigil) if sigil else "OTHER"
    defaults = _limit_defaults()
    overrides = _limit_overrides()
    eff = dict(defaults.get(rclass) or {})
    cls_override = overrides.get(f"class:{rclass}") or {}
    if isinstance(cls_override, dict):
        for k, v in cls_override.items():
            if k in LIMIT_KEYS:
                eff[k] = max(0.0, float(v))
    sig_override = overrides.get(sigil or "") or {}
    if isinstance(sig_override, dict):
        for k, v in sig_override.items():
            if k in LIMIT_KEYS:
                eff[k] = max(0.0, float(v))
    return eff, rclass


def _period_keys(now=None):
    now = now or time.localtime()
    return (time.strftime("%Y-%m-%d", now), time.strftime("%Y-%m", now))


def _usage_bump(sigil, tokens=0, cost_mus=0, llm=0, tool=0, hitl=0):
    day = _now()[:10]
    minute = _now()[:16]
    _exec("INSERT INTO usage(sigil, day, tokens, tokens_in, tokens_out, "
          "cost_mus, llm, tool, hitl) VALUES(?,?,?,0,0,?,?,?,?) "
          "ON CONFLICT(sigil, day) DO UPDATE SET tokens=tokens+excluded.tokens, "
          "cost_mus=cost_mus+excluded.cost_mus, llm=llm+excluded.llm, "
          "tool=tool+excluded.tool, hitl=hitl+excluded.hitl",
          (sigil, day, tokens, cost_mus, llm, tool, hitl))
    if tool:
        _exec("INSERT INTO usage_min(sigil, minute, tool) VALUES(?,?,?) "
              "ON CONFLICT(sigil, minute) DO UPDATE SET tool=tool+excluded.tool",
              (sigil, minute, tool))


def _usage_totals(sigil):
    day, month = _period_keys()
    row = _q("SELECT COALESCE(SUM(tokens),0) t, COALESCE(SUM(cost_mus),0) c "
             "FROM usage WHERE sigil=? AND day=?", (sigil, day), "one")
    mrow = _q("SELECT COALESCE(SUM(cost_mus),0) c FROM usage WHERE sigil=? "
              "AND day LIKE ?", (sigil, month + "%"), "one")
    min_row = _q("SELECT COALESCE(SUM(tool),0) t FROM usage_min WHERE sigil=? "
                 "AND minute=?", (sigil, _now()[:16]), "one")
    return {"day": day, "month": month,
            "tokens_day": int(row["t"] or 0),
            "cost_month_mus": int(mrow["c"] or 0),
            "tool_min": int(min_row["t"] or 0)}


def _over_limits(totals, limits):
    """(deny_list, breached) — the limits whose ceiling is exceeded NOW."""
    deny, breached = [], []
    checks = (("tokens_per_day", totals["tokens_day"],
               limits.get("tokens_per_day", 0)),
              ("cost_per_month", totals["cost_month_mus"] / 1_000_000.0,
               limits.get("cost_per_month", 0)),
              ("tool_calls_per_min", totals["tool_min"],
               limits.get("tool_calls_per_min", 0)))
    for name, value, cap in checks:
        cap = float(cap or 0)
        if cap <= 0:
            continue
        entry = {"limit": name, "value": round(float(value), 6), "cap": cap}
        breached.append(entry)
        if value >= cap:
            deny.append(name)
    return deny, breached


def _emit_budget_event(event, sigil, entries, mode):
    try:
        CTX.event_emit(event, {"sigil": sigil,
                               "limits": entries,
                               "enforcement": mode,
                               "source": "null1-core"})
    except Exception:
        pass


def _budget_refresh(sigil):
    """Recompute one sigil's budget state, alert (soft/hard once per
    period), maintain the kernel kv snapshot resource-limiter enforces
    (fail-closed, no plugin-to-plugin imports), and emit budget_reset when
    a period rolled over and the old deny cleared."""
    totals = _usage_totals(sigil)
    limits, _rclass = _effective_limits(sigil)
    deny, breached = _over_limits(totals, limits)
    mode = _enforcement()
    if breached and mode != "off":
        day, month = _period_keys()
        fresh = [e for e in breached
                 if _kv_get(f"null1:alerted:{sigil}:{e['limit']}"
                            f":{day if e['limit'] == 'tokens_per_day' else month}")
                 is None]
        for e in fresh:
            period = day if e["limit"] == "tokens_per_day" else month
            _kv_set(f"null1:alerted:{sigil}:{e['limit']}:{period}", _now())
            _emit_budget_event("custom.null1.limit_exceeded", sigil,
                               [e], mode)
            try:
                CTX.log("warn", f"NULL1 budget {'DENY (hard)' if deny else 'alert (soft)'}"
                                f" — {sigil} {e['limit']}: {e['value']} >= {e['cap']}")
            except Exception:
                pass
    # ---- the snapshot file (the resource-limiter enforcement point)
    snap = _snapshot_read()
    sigils = snap.get("sigils") if isinstance(snap.get("sigils"), dict) else {}
    agents = snap.get("agents") if isinstance(snap.get("agents"), dict) else {}
    prev = sigils.get(sigil) or {}
    if (prev.get("deny") and not deny and prev.get("day") == totals["day"]
            and prev.get("month") == totals["month"]):
        pass  # deny lifted within the same period — admin intervention
    elif prev.get("deny") and not deny:
        _emit_budget_event("custom.null1.budget_reset", sigil,
                           [{"limit": k} for k in prev.get("deny", [])], mode)
    sigils[sigil] = {"day": totals["day"], "month": totals["month"],
                     "tokens_day": totals["tokens_day"],
                     "cost_month_mus": totals["cost_month_mus"],
                     "tool_min": totals["tool_min"],
                     "limits": limits,
                     # ONLY hard mode puts the deny list where the limiter
                     # can act on it: soft = alert, never block.
                     "deny": deny if mode == "hard" else [],
                     "breached": [b["limit"] for b in breached],
                     "updated": _now()}
    if len(sigils) > _SNAPSHOT_SIGIL_CAP:   # keep the freshest 256
        ordered = sorted(sigils.items(),
                         key=lambda kv: kv[1].get("updated") or "",
                         reverse=True)
        sigils = dict(ordered[:_SNAPSHOT_SIGIL_CAP])
    agents = {a: s for a, s in agents.items() if sigils.get(s)}
    if sigil:
        _snapshot_write({"generated": _now(), "enforcement": mode,
                         "sigils": sigils, "agents": agents})
    return {"sigil": sigil, "totals": totals, "limits": limits,
            "deny": deny, "breached": breached, "mode": mode}


def _snapshot_read() -> dict:
    raw = ""
    try:
        raw = CTX.data_path(_SNAPSHOT_FILE).read_text(encoding="utf-8")
    except Exception:
        return {}
    try:
        snap = json.loads(raw)
        return snap if isinstance(snap, dict) else {}
    except ValueError:
        return {}


def _snapshot_write(snap: dict) -> None:
    """Atomic write: tmp + os.replace, so the limiter never reads a torn
    file mid-update."""
    try:
        path = CTX.data_path(_SNAPSHOT_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _agents_snapshot_add(agent_id, sigil):
    """Mirror agent_id -> sigil into the snapshot so resource-limiter can
    resolve the budget of the run's agent without importing this plugin."""
    if not agent_id or not sigil:
        return
    snap = _snapshot_read()
    agents = snap.get("agents") if isinstance(snap.get("agents"), dict) else {}
    agents[str(agent_id)[:64]] = sigil
    if len(agents) > _SNAPSHOT_SIGIL_CAP:
        agents = dict(list(agents.items())[-_SNAPSHOT_SIGIL_CAP:])
    snap["agents"] = agents
    snap.setdefault("sigils", {})
    _snapshot_write(snap)


def _usage_tick(envelope):
    """The budget observer: every llm/tool/hitl movement on the bus lands
    in the per-NULL1 usage tables. Unattributable traffic (no sigil) is
    never counted — a budget without identity is a guess, and this deck
    does not guess."""
    try:
        event = str(envelope.get("event") or "")
        data = envelope.get("data")
        if not isinstance(data, dict):
            return
        if event not in ("llm.call.finished", "tool.call.started",
                         "approval.requested"):
            return
        agent = str(data.get("agent_name") or data.get("agent") or "").strip()[:64]
        sigil = _sigil_norm(data.get("sigil") or data.get("agent_sigil")) \
            or _sigil_for_agent(agent)
        if not sigil or not _sigil_valid(sigil):
            return
        if event == "llm.call.finished":
            tokens = max(0, int(float(data.get("tokens") or 0)))
            price = _price_of(str(data.get("provider") or ""))
            _usage_bump(sigil, tokens=tokens,
                        cost_mus=int(round(tokens * price)), llm=1)
        elif event == "tool.call.started":
            _usage_bump(sigil, tool=1)
        else:
            _usage_bump(sigil, hitl=1)
        _budget_refresh(sigil)
    except Exception:
        pass  # the budget observer stays fail-open like the deck itself


# ----------------------------------------------------------- event handling
def _learn_identity(data):
    """custom.temple.sigil: learn the identity and BACKFILL the rows that
    were captured before it arrived — the deck heals itself."""
    sigil = _sigil_norm(data.get("sigil") or data.get("agent_sigil"))
    agent = str(data.get("agent_id") or data.get("agent") or "").strip()[:64]
    if not sigil or not agent:
        return
    breed = str(data.get("class") or "").strip().upper()[:8]
    try:
        _exec("INSERT INTO sigils(agent_id, sigil, class, updated) "
              "VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
              "sigil=excluded.sigil, class=excluded.class, "
              "updated=excluded.updated",
              (agent, sigil, breed, _now()))
        _exec("UPDATE events SET sigil=?, rclass=? WHERE agent_id=? "
              "AND sigil=''",
              (sigil, _rclass(sigil, breed, agent), agent))
        _agents_snapshot_add(agent, sigil)
        _evict()
    except Exception:
        pass


def _track_source(event, data):
    name = str(data.get("plugin") or "").strip()
    if not name:
        return
    state = {"plugin.loaded": "up", "plugin.unloaded": "down",
             "plugin.failed": "failed"}[event]
    _SOURCES[name] = state


def _capsule(envelope):
    """One bus event -> one deck row. Scrubbed capsule only; a failure
    here must never reach the emitter (fail-open observer)."""
    try:
        if not _ready():
            return
        event = str(envelope.get("event") or "")
        if not event or event == IDENTITY_EVENT:
            return
        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {"value": data}
        if event in ("plugin.loaded", "plugin.unloaded", "plugin.failed"):
            _track_source(event, data)
        kind = _kind_of(event)
        level = _BUS_LEVEL.get(event, "info")
        agent = str(data.get("agent_name") or data.get("agent")
                    or "").strip()[:64]
        sigil = _sigil_norm(data.get("sigil") or data.get("agent_sigil")) \
            or _sigil_for_agent(agent)
        breed = _breed_of(sigil)
        run_id = data.get("run_id", data.get("run"))
        run_id = str(run_id) if run_id is not None else None
        msg = _scrub(_event_msg(event, data))[:MSG_CAP]
        protected = 1 if kind in _never_delete_kinds() else 0
        rclass = _rclass(sigil, breed, agent)
        capsule = {"ts": _now(), "day": _now()[:10], "level": level,
                   "kind": kind, "ev": event, "sigil": sigil,
                   "agent_id": agent, "rclass": rclass, "run_id": run_id,
                   "msg": msg}
        size = len(json.dumps(capsule, ensure_ascii=False)) + 64
        with _LOCK:
            _DB.execute(
                "INSERT INTO events(ts, day, level, kind, ev, sigil, "
                "agent_id, rclass, run_id, msg, bytes, protected) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (capsule["ts"], capsule["day"], level, kind, event, sigil,
                 agent, rclass, run_id, msg, size, protected))
            _DB.commit()
        _evict()
    except Exception:
        pass  # the observer stays invisible to the bus


def _breed_of(sigil):
    row = _q("SELECT class FROM sigils WHERE sigil=?",
             (_sigil_norm(sigil),), "one") if sigil else None
    return (row["class"] or "") if row else ""


def _sigil_for_agent(agent):
    row = _q("SELECT sigil FROM sigils WHERE agent_id=?",
             (str(agent or "").strip()[:64],), "one")
    return (row["sigil"] or "") if row else ""


def _observe(envelope):
    """The one bus handler: observe, capsule, count, never raise, never
    decide (the budget decisions belong to the limiter's hook chain)."""
    try:
        if not _ready() or not isinstance(envelope, dict):
            return
        event = str(envelope.get("event") or "")
        data = envelope.get("data")
        if event == IDENTITY_EVENT and isinstance(data, dict):
            _learn_identity(data)
            return
        if event == "custom.temple.sigil":
            return
        _capsule(envelope)
        _usage_tick(envelope)
    except Exception:
        pass


# ---------------------------------------------------------------- actions
def _entity_filter(p):
    """Resolve the target entity of a viewer action: sigil (NULL1) first,
    agent_id second. Returns (sigil, agent_id, error)."""
    sigil = _sigil_norm(p.get("sigil"))
    if sigil:
        if not _sigil_valid(sigil):
            return "", "", ("invalid NULL1 format: check the format "
                            "NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C "
                            "(%s…)" % sigil[:14])
        return sigil, "", ""
    agent = str(p.get("agent_id") or p.get("agent") or "").strip()[:64]
    if agent:
        return _sigil_for_agent(agent), agent, ""
    return "", "", ""


def _period_hours(p):
    raw = p.get("period") or p.get("hours")
    if raw in (None, ""):
        return 0.0  # unlimited
    s = str(raw).strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(h|d|w)?$", s)
    if not m:
        try:
            return max(0.0, min(87600.0, float(s)))
        except (TypeError, ValueError):
            return -1.0
    value = float(m.group(1))
    return value * {"h": 1.0, "d": 24.0, "w": 168.0}[m.group(2) or "h"]


def _window_clause(hours, since, until):
    where, args = [], []
    if hours and hours > 0:
        where.append("ts >= ?")
        args.append(time.strftime("%Y-%m-%dT%H:%M:%S",
                                  time.localtime(time.time() - hours * 3600)))
    if since:
        where.append("ts >= ?")
        args.append(str(since))
    if until:
        where.append("ts <= ?")
        args.append(str(until))
    return where, args


def action_null1_logs(params, run_ctx):
    """null1_logs: the logs of a specific entity (NULL1) with filters —
    level, kind, period, text search, correlation; limit/offset
    pagination. Without sigil — the overview: who is in the deck at
    all (the "entity → day → events" tree starts at entity level)."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil, agent_id, err = _entity_filter(p)
        if err:
            return False, err
        hours = _period_hours(p)
        if hours < 0:
            return False, ("bad period: %r — formats '24h', '7d', "
                           "'30d', '2w' or hours as a number"
                           % str(p.get("period")))
        limit = max(1, min(1000, int(float(p.get("limit") or 100))))
        offset = max(0, min(1_000_000, int(float(p.get("offset") or 0))))
        if not sigil and not agent_id:
            return _entity_overview(p, hours)
        where = ["sigil=?"] if sigil else ["agent_id=?"]
        args = [sigil or agent_id]
        if p.get("level"):
            lv = str(p["level"]).strip().lower()
            if lv not in LEVELS:
                return False, ("unknown level %r — one of: %s"
                               % (lv, ", ".join(LEVEL_ORDER)))
            where.append("level IN (?,?,?,?)")
            args += [x for x in LEVEL_ORDER if LEVELS[x] >= LEVELS[lv]] \
                or ["error"]
        kind = str(p.get("kind") or "").strip().lower()
        if kind:
            if not KIND_RE.match(kind):
                return False, "bad kind %r — a-z 0-9 _" % kind[:24]
            where.append("kind=?")
            args.append(kind)
        needle = str(p.get("q") or "").strip().lower()
        if needle:
            where.append("LOWER(msg) LIKE ?")
            args.append(f"%{needle}%")
        corr = str(p.get("correlation") or p.get("run_id") or "").strip()
        if corr:
            where.append("run_id=?")
            args.append(corr)
        w_where, w_args = _window_clause(hours, p.get("since"), p.get("until"))
        where += w_where
        args += w_args
        cond = " WHERE " + " AND ".join(where)
        total = _q("SELECT COUNT(*) c, COALESCE(SUM(bytes),0) b FROM events"
                   + cond, tuple(args), "one")
        rows = _q("SELECT * FROM events" + cond +
                  " ORDER BY seq DESC LIMIT ? OFFSET ?",
                  tuple(args) + (limit, offset))
        day_rows = _q("SELECT day, kind, COUNT(*) c FROM events" + cond +
                      " GROUP BY day, kind ORDER BY day DESC LIMIT 120",
                      tuple(args))
        tree: dict[str, dict] = {}
        for r in day_rows:
            bucket = tree.setdefault(r["day"], {"count": 0, "kinds": {}})
            bucket["count"] += r["c"]
            bucket["kinds"][r["kind"] or "?"] = \
                bucket["kinds"].get(r["kind"] or "?", 0) + r["c"]
        days = [{"day": d, "count": v["count"], "kinds": v["kinds"]}
                for d, v in sorted(tree.items(), reverse=True)[:60]]
        rendered = [_render_row(r) for r in reversed(rows)]
        out = {
            "sigil": sigil, "agent_id": agent_id if not sigil else "",
            "label": _entity_label(sigil, agent_id),
            "total": total["c"], "bytes": total["b"],
            "count": len(rows), "offset": offset, "limit": limit,
            "days": days, "records": rows, "text": "\n".join(rendered),
            "health": _health_summary(),
        }
        return True, json.dumps(out, ensure_ascii=False)
    except Exception as e:
        return False, "null1_logs failed: %s" % e


def _render_row(r):
    bits = [str(r.get("ts") or "?"),
            f"{str(r.get('level') or '?').upper():5}",
            f"{{{r.get('kind') or '?'}}}",
            _entity_label(r.get("sigil"), r.get("agent_id"))]
    if r.get("ev"):
        bits.append(f"[{r['ev']}]")
    if r.get("run_id"):
        bits.append(f"run={r['run_id']}")
    bits.append(str(r.get("msg") or ""))
    return " ".join(bits)


def _entity_overview(p, hours):
    """No entity named: the top of the "entity → day → events" tree —
    who is in the deck, how loud, when last seen."""
    where, args = [], []
    if hours and hours > 0:
        where.append("ts >= ?")
        args.append(time.strftime("%Y-%m-%dT%H:%M:%S",
                                  time.localtime(time.time() - hours * 3600)))
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    rows = _q("SELECT sigil, agent_id, rclass, COUNT(*) c, "
              "COALESCE(SUM(bytes),0) b, SUM(level='error') errs, "
              "MAX(ts) last FROM events" + cond +
              " GROUP BY sigil, agent_id, rclass ORDER BY last DESC "
              "LIMIT 100", tuple(args))
    entities = [{"entity": _entity_label(r["sigil"], r["agent_id"]),
                 "sigil": r["sigil"], "agent_id": r["agent_id"],
                 "rclass": r["rclass"], "records": r["c"], "bytes": r["b"],
                 "errors": r["errs"], "last_seen": r["last"]}
                for r in rows]
    return True, json.dumps({
        "mode": "overview",
        "entities": entities,
        "hint": "pass a sigil (the full NULL1) or an agent_id to expand "
                "the \"entity → day → events\" tree of that entity",
        "health": _health_summary(),
    }, ensure_ascii=False)


def _health_summary():
    """Per-source health: the recorder down => degraded, the deck lives."""
    state = _SOURCES.get(SOURCE_RECORDER, "unknown")
    return {"sources": {SOURCE_RECORDER: state},
            "degraded": state in ("down", "failed")}


def action_null1_logs_tail(params, run_ctx):
    """null1_logs_tail: the last N records of an entity (NULL1 or
    agent_id) — a compact feed for a quick look."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil, agent_id, err = _entity_filter(p)
        if err:
            return False, err
        if not sigil and not agent_id:
            return False, ("provide a sigil (NULL1) or an agent_id — "
                           "whose tail to show")
        n = max(1, min(500, int(float(p.get("n") or 50))))
        where = ["sigil=?"] if sigil else ["agent_id=?"]
        args = [sigil or agent_id]
        if p.get("level"):
            lv = str(p["level"]).strip().lower()
            if lv not in LEVELS:
                return False, "unknown level %r" % lv
            where.append("level IN (?,?,?,?)")
            args += [x for x in LEVEL_ORDER if LEVELS[x] >= LEVELS[lv]] \
                or ["error"]
        rows = _q("SELECT * FROM events WHERE " + " AND ".join(where) +
                  " ORDER BY seq DESC LIMIT ?", tuple(args) + (n,))
        rendered = [_render_row(r) for r in reversed(rows)]
        return True, json.dumps({
            "sigil": sigil, "label": _entity_label(sigil, agent_id),
            "count": len(rows), "records": rows,
            "text": "\n".join(rendered),
            "health": _health_summary(),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_logs_tail failed: %s" % e


def action_null1_logs_summary(params, run_ctx):
    """null1_logs_summary: the per-entity aggregate over a period — how
    many errors, how many tool-calls, the top errors, the last
    activity, the warn/error share."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil, agent_id, err = _entity_filter(p)
        if err:
            return False, err
        if not sigil and not agent_id:
            return False, ("provide a sigil (NULL1) or an agent_id — "
                           "whose summary to build")
        hours = _period_hours(p) or 24.0
        if hours < 0:
            return False, "bad period: %r" % str(p.get("period"))
        since = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.localtime(time.time() - hours * 3600))
        base = "sigil=?" if sigil else "agent_id=?"
        args = [sigil or agent_id]
        by_level = {r["level"]: r["c"] for r in
                    _q("SELECT level, COUNT(*) c FROM events WHERE " + base +
                       " AND ts>=? GROUP BY level", tuple(args + [since]))}
        by_kind = {r["kind"]: r["c"] for r in
                   _q("SELECT kind, COUNT(*) c FROM events WHERE " + base +
                      " AND ts>=? GROUP BY kind", tuple(args + [since]))}
        top_errors = _q("SELECT msg, COUNT(*) c, MAX(ts) last FROM events "
                        "WHERE " + base + " AND ts>=? AND level='error' "
                        "GROUP BY msg ORDER BY c DESC LIMIT 5",
                        tuple(args + [since]))
        per_day = [{"day": r["day"], "count": r["c"],
                    "errors": r["e"]} for r in
                   _q("SELECT day, COUNT(*) c, SUM(level='error') e FROM "
                      "events WHERE " + base + " AND ts>=? "
                      "GROUP BY day ORDER BY day DESC LIMIT 30",
                      tuple(args + [since]))]
        last = _q("SELECT MAX(ts) m FROM events WHERE " + base,
                  tuple(args), "one")
        total = sum(by_level.values())
        bad = by_level.get("warn", 0) + by_level.get("error", 0)
        summary = {
            "sigil": sigil, "label": _entity_label(sigil, agent_id),
            "hours": hours,
            "total": total,
            "errors": by_level.get("error", 0),
            "warns": by_level.get("warn", 0),
            "tool_calls": by_kind.get("tool", 0),
            "llm_calls": by_kind.get("llm", 0),
            "hitl": by_kind.get("hitl", 0),
            "temple_events": by_kind.get("temple", 0),
            "audit_records": by_kind.get("audit", 0)
                             + by_kind.get("security_audit", 0),
            "warn_error_share": round(bad / total, 3) if total else 0.0,
            "top_errors": [{"msg": r["msg"][:160], "count": r["c"],
                            "last": r["last"]} for r in top_errors],
            "by_day": per_day,
            "last_activity": last["m"] if last else "",
            "health": _health_summary(),
        }
        return True, json.dumps(summary, ensure_ascii=False)
    except Exception as e:
        return False, "null1_logs_summary failed: %s" % e


def action_null1_logs_export(params, run_ctx):
    """null1_logs_export: export an entity's logs (jsonl|md) into the
    fs-jailed exports/. The deck stores already-scrubbed capsules —
    the export is clean by construction (no secrets, DLP)."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil, agent_id, err = _entity_filter(p)
        if err:
            return False, err
        if not sigil and not agent_id:
            return False, ("provide a sigil (NULL1) or an agent_id — "
                           "what to export")
        fmt = str(p.get("format") or "jsonl").strip().lower()
        if fmt not in ("jsonl", "md"):
            return False, "bad format %r — jsonl | md" % fmt[:16]
        hours = _period_hours(p)
        where = ["sigil=?"] if sigil else ["agent_id=?"]
        args = [sigil or agent_id]
        if hours and hours > 0:
            where.append("ts >= ?")
            args.append(time.strftime(
                "%Y-%m-%dT%H:%M:%S",
                time.localtime(time.time() - hours * 3600)))
        rows = _q("SELECT * FROM events WHERE " + " AND ".join(where) +
                  " ORDER BY seq ASC LIMIT 50000", tuple(args))
        stamp = _now().replace(":", "").replace("-", "")
        name = f"exports/null1-{_entity_safename(sigil, agent_id)}-{stamp}.{fmt}"
        path = CTX.data_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "jsonl":
            with open(path, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        else:
            by_day: dict[str, list] = {}
            for r in rows:
                by_day.setdefault(r["day"], []).append(r)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"# NULL1 logs — {_entity_label(sigil, agent_id)}"
                         f" — {len(rows)} record(s) — "
                         f"{_now()}\n\n")
                for day in sorted(by_day):
                    fh.write(f"## {day}\n\n")
                    for r in by_day[day]:
                        fh.write("- " + _render_row(r) + "\n")
                    fh.write("\n")
        size = path.stat().st_size
        return True, ("exported %d record(s) %s → %s (%d bytes)"
                      % (len(rows), _entity_label(sigil, agent_id), name,
                         size))
    except Exception as e:
        return False, "null1_logs_export failed: %s" % e


# ------------------------------------------------------------- gc & status
def _expired_rows(now):
    """(rows, plan) for the TTL pass: per class/level expired rows; the
    protected kinds are archived, never silently deleted."""
    retention = _retention_by_class()
    plan = {}
    rows_out = []
    for cls in CLASSES:
        for lv, limit in retention[cls].items():
            if limit is None:
                continue
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%S",
                                   time.localtime(now - limit))
            rows = _q("SELECT seq, sigil, agent_id, kind, level, bytes "
                      "FROM events WHERE rclass=? AND level=? AND ts<?",
                      (cls, lv, cutoff))
            if rows:
                plan.setdefault(cls, {})[lv] = len(rows)
                rows_out += rows
    return rows_out, plan


def _quota_offenders():
    """Per-sigil usage vs the class quota: who is over."""
    quotas = _quotas()
    offenders = []
    for r in _q("SELECT sigil, rclass, COUNT(*) c, COALESCE(SUM(bytes),0) b,"
                " SUM(CASE WHEN level IN ('debug','info') THEN bytes ELSE 0"
                " END) light_b FROM events WHERE sigil<>'' "
                "GROUP BY sigil, rclass"):
        quota_mb = quotas.get(r["rclass"], _QUOTA_DEFAULT["OTHER"])
        over = r["b"] - quota_mb * 1024 * 1024
        if over > 0:
            offenders.append({"sigil": r["sigil"], "rclass": r["rclass"],
                              "bytes": r["b"], "quota_mb": quota_mb,
                              "over_bytes": int(over),
                              "light_bytes": r["light_b"] or 0})
    offenders.sort(key=lambda x: -x["over_bytes"])
    return offenders


def _archive_protected(rows):
    """Move protected rows into archive/<date>/<entity>.jsonl.gz — the
    never-delete contract: they leave the deck but live in the archive."""
    by_entity: dict[tuple, list] = {}
    for r in rows:
        by_entity.setdefault((r["sigil"] or "", r["agent_id"] or ""),
                             []).append(r)
    day = _now()[:10]
    files = []
    for (sigil, agent_id), ent_rows in by_entity.items():
        safe = _entity_safename(sigil, agent_id)
        rel = f"archive/{day}/{safe}.jsonl.gz"
        path = CTX.data_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        full = _q("SELECT * FROM events WHERE seq IN (%s)"
                  % ",".join("?" * len(ent_rows)),
                  tuple(r["seq"] for r in ent_rows))
        with gzip.open(path, "at", encoding="utf-8") as fh:
            for row in full:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        files.append({"file": rel, "rows": len(full)})
    return files


def action_null1_gc(params, run_ctx):
    """null1_gc: deck cleanup per the policies. dry_run by default — a
    plan without deletion; apply requires EXPLICIT apply=true AND
    dry_run=false (and it politely refuses to touch never_delete_kinds
    by force). Every applied pass → a logs_pruned entry on the bus
    (custom.logs.pruned — security-audit journals it) + a capsule in
    the deck."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        apply = str(p.get("apply") or "").strip().lower() \
            in ("1", "true", "yes")
        dry_explicit = "dry_run" in p
        dry_run = (str(p.get("dry_run")).strip().lower()
                   not in ("0", "false", "no")) if dry_explicit else \
            _cfg("gc_default_dry_run", "1") != "0"
        if apply and dry_run:
            return False, ("null1_gc: apply requires EXPLICIT apply=true "
                           "AND dry_run=false — a cleanup that says 'yes' "
                           "to an accidental call erases evidence")
        force_protected = str(p.get("force_protected") or "").strip().lower() \
            in ("1", "true", "yes")
        if force_protected:
            # the refusal is a security-relevant decision: leave a capsule
            # in the deck (kind=audit), then refuse loudly
            try:
                with _LOCK:
                    _DB.execute(
                        "INSERT INTO events(ts, day, level, kind, ev, sigil, "
                        "agent_id, rclass, run_id, msg, bytes, protected) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                        (_now(), _now()[:10], "warn", "audit",
                         "null1.gc.refused", "", "", "CORE", None,
                         "null1_gc REFUSED: force_protected attempt — "
                         "never_delete_kinds (%s) are archived, never "
                         "deleted" % ", ".join(
                             sorted(_never_delete_kinds())), 0))
                    _DB.commit()
                CTX.log("warn", "null1-core: null1_gc refused a "
                                "force_protected attempt (never-delete "
                                "kinds)")
            except Exception:
                pass
            return False, ("REFUSED: never_delete_kinds "
                           "(%s) are untouchable — they are archived, "
                           "never deleted. This refusal IS the audit."
                           % ", ".join(sorted(_never_delete_kinds())))
        now = time.time()
        expired_rows, expired_plan = _expired_rows(now)
        protected_rows = [r for r in expired_rows
                          if str(r["kind"]).lower() in _never_delete_kinds()]
        plain_rows = [r for r in expired_rows
                      if str(r["kind"]).lower()
                      not in _never_delete_kinds()]
        offenders = _quota_offenders()
        plan = {
            "dry_run": dry_run,
            "expired": expired_plan,
            "expired_rows": len(expired_rows),
            "expired_bytes": sum(r["bytes"] or 0 for r in expired_rows),
            "protected_rows": len(protected_rows),
            "protected_note": "archived into .gz, never deleted",
            "quota_offenders": offenders[:20],
            "quota_prune_note": "oldest debug/info first (FIFO), "
                                "error last",
            "archive_keep_days": float(_cfg("archive_keep_days", "0") or 0),
        }
        if not dry_run:
            archived = _archive_protected(protected_rows) \
                if protected_rows else []
            if protected_rows:
                _exec("DELETE FROM events WHERE seq IN (%s)"
                      % ",".join("?" * len(protected_rows)),
                      tuple(r["seq"] for r in protected_rows))
            if plain_rows:
                _exec("DELETE FROM events WHERE seq IN (%s)"
                      % ",".join("?" * len(plain_rows)),
                      tuple(r["seq"] for r in plain_rows))
            quota_pruned = 0
            for offender in offenders:
                over = offender["over_bytes"]
                # the quota pass eats the OLDEST debug/info first (FIFO),
                # then warn, error last — protected rows are exempt
                for levels in (("debug", "info"), ("warn",), ("error",)):
                    if over <= 0:
                        break
                    marks = ",".join("?" * len(levels))
                    rows = _q(
                        "SELECT seq, bytes FROM events WHERE sigil=? AND "
                        "level IN (%s) AND protected=0 ORDER BY seq ASC "
                        "LIMIT 5000" % marks,
                        tuple([offender["sigil"], *levels]))
                    if not rows:
                        continue
                    seqs, freed = [], 0
                    for r in rows:
                        seqs.append(r["seq"])
                        freed += r["bytes"] or 0
                        if freed >= over:
                            break
                    if seqs:
                        _exec("DELETE FROM events WHERE seq IN (%s)"
                              % ",".join("?" * len(seqs)), tuple(seqs))
                        over -= freed
                        quota_pruned += len(seqs)
            summary = {"records_removed": len(expired_rows),
                       "by_level": expired_plan,
                       "quota_pruned": quota_pruned,
                       "protected_archived": len(protected_rows),
                       "archived_files": archived,
                       "entities": sorted({r["sigil"] or
                                           ("agent:" + r["agent_id"]
                                            if r["agent_id"] else "kernel")
                                           for r in expired_rows})[:50],
                       "source": "null1-core"}
            _kv_set("last_gc", json.dumps(summary, ensure_ascii=False))
            try:
                CTX.event_emit(PRUNED_EVENT, dict(summary))
            except Exception:
                pass
            plan["applied"] = summary
        merged = dict((run_ctx.get("vars") or {}).get("null1") or {})
        merged["gc"] = plan
        try:
            run_ctx.setdefault("vars", {})["null1"] = merged
        except Exception:
            pass
        verb = "PLAN (nothing deleted)" if dry_run else "DONE"
        return True, ("null1_gc %s — %d expired record(s) (%s), "
                      "%d protected (→ archive), %d quota offender(s) "
                      "→ {null1.gc}"
                      % (verb, plan["expired_rows"],
                         json.dumps(plan["expired"], ensure_ascii=False),
                         plan["protected_rows"], len(offenders)))
    except Exception as e:
        return False, "null1_gc failed: %s" % e


def _archive_stats():
    total = 0
    files = 0
    base = CTX.data_path("archive")
    if base.exists():
        for day_dir in sorted(base.iterdir()):
            if day_dir.is_dir():
                for p in day_dir.iterdir():
                    if p.is_file() and p.suffix == ".gz":
                        try:
                            total += p.stat().st_size
                            files += 1
                        except OSError:
                            continue
    return {"files": files, "bytes": total}


def action_null1_gc_status(params, run_ctx):
    """null1_gc_status: how much space the deck takes, what is expired,
    who breaks the quotas, what is in the archive, when the last
    cleanup ran and whether the source (tarelgo-logs) is alive."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        row = _q("SELECT COUNT(*) c, COALESCE(SUM(bytes),0) b, MIN(ts) o, "
                 "MAX(ts) n FROM events", (), "one")
        by_class = {r["rclass"]: r["c"] for r in
                    _q("SELECT rclass, COUNT(*) c FROM events "
                       "GROUP BY rclass")}
        by_kind = {r["kind"]: r["c"] for r in
                   _q("SELECT kind, COUNT(*) c FROM events "
                      "GROUP BY kind")}
        db_bytes = 0
        try:
            db_path = CTX.data_path("deck.db")
            for suffix in ("", "-wal", "-shm"):
                p = db_path.with_name(db_path.name + suffix)
                if p.exists():
                    db_bytes += p.stat().st_size
        except Exception:
            pass
        now = time.time()
        expired_rows, expired_plan = _expired_rows(now)
        status = {
            "deck": {"rows": row["c"], "bytes": row["b"],
                     "db_bytes": db_bytes,
                     "oldest": row["o"], "newest": row["n"],
                     "by_class": by_class, "by_kind": by_kind,
                     "max_events": _max_events(),
                     "max_events_per_sigil": _max_events_per_sigil()},
            "expired": expired_plan,
            "expired_rows": len(expired_rows),
            "quotas": _quotas(),
            "quota_offenders": _quota_offenders()[:20],
            "retention": _retention_by_class(),
            "archive": _archive_stats(),
            "last_gc": json.loads(_kv_get("last_gc", "null") or "null"),
            "health": _health_summary(),
        }
        head = ("null1-core: %d capsule(s) (%d bytes, db %d bytes), "
                "%d expired, source %s"
                % (row["c"], row["b"], db_bytes, len(expired_rows),
                   _health_summary()["sources"][SOURCE_RECORDER]))
        if _health_summary()["degraded"]:
            head += " — DEGRADED (tarelgo-logs unavailable, the deck keeps serving)"
        status["text"] = head
        merged = dict((run_ctx.get("vars") or {}).get("null1") or {})
        merged["status"] = status
        try:
            run_ctx.setdefault("vars", {})["null1"] = merged
        except Exception:
            pass
        return True, json.dumps(status, ensure_ascii=False)
    except Exception as e:
        return False, "null1_gc_status failed: %s" % e


# ---------------------------------------------------- budgets actions (1.1)
def _budget_target(p):
    """Resolve the target of a limit action: sigil | class. Returns
    (sigil, class_key, error)."""
    sigil = _sigil_norm(p.get("sigil"))
    if sigil:
        if not _sigil_valid(sigil):
            return "", "", ("invalid NULL1 format: %s…" % sigil[:14])
        return sigil, "", ""
    cls = str(p.get("class") or "").strip().upper()
    if cls:
        if cls not in CLASSES:
            return "", "", ("class must be one of: %s"
                            % ", ".join(CLASSES))
        return "", f"class:{cls}", ""
    return "", "", "provide a sigil (the full NULL1) or class=CORE|PLUGIN|OTHER"


def action_null1_limit_set(params, run_ctx):
    """null1_limit_set: set a limit for one entity (sigil) or a whole
    class (class=CORE|PLUGIN|OTHER) — tokens_per_day, cost_per_month
    (USD per month), tool_calls_per_min. 0 = the limit is off.
    Persisted in kv, effective immediately (the next call is already
    under it)."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil, cls_key, err = _budget_target(p)
        if err:
            return False, err
        overrides = _limit_overrides()
        target = sigil or cls_key
        slot = overrides.setdefault(target, {})
        applied = {}
        for key, value in ((k, p.get(k)) for k in LIMIT_KEYS):
            if value is None or value == "":
                continue
            try:
                num = max(0.0, float(value))
            except (TypeError, ValueError):
                return False, ("bad value %s=%r — a number >= 0"
                               % (key, value))
            slot[key] = num
            applied[key] = num
        if not applied:
            return False, ("nothing to change: pass at least one of "
                           + ", ".join(LIMIT_KEYS))
        _kv_set("null1:limit_overrides", json.dumps(overrides,
                                                    ensure_ascii=False))
        eff, rclass = (_effective_limits(sigil) if sigil
                       else (overrides.get(cls_key) or {}, cls_key.split(":")[-1]))
        try:
            CTX.log("info", f"limit set for {target}: {json.dumps(applied)} "
                            f"(effective {json.dumps(eff)}, "
                            f"enforcement {_enforcement()})")
        except Exception:
            pass
        return True, json.dumps({
            "target": target, "rclass": rclass,
            "applied": applied, "effective": eff,
            "enforcement": _enforcement(),
            "text": "limits of %s updated: %s (mode %s)"
                    % (target, json.dumps(applied), _enforcement()),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_limit_set failed: %s" % e


def action_null1_limit_get(params, run_ctx):
    """null1_limit_get: the effective limits (override → class →
    default), the current usage and the enforcement mode. Without
    sigil — the whole table: class defaults + the override list."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil = _sigil_norm(p.get("sigil"))
        if sigil:
            if not _sigil_valid(sigil):
                return False, "invalid NULL1 format: %s…" % sigil[:14]
            eff, rclass = _effective_limits(sigil)
            totals = _usage_totals(sigil)
            deny, _breached = _over_limits(totals, eff)
            return True, json.dumps({
                "sigil": sigil, "rclass": rclass, "limits": eff,
                "usage": totals, "deny": deny,
                "enforcement": _enforcement(),
                "overrides": _limit_overrides().get(sigil) or {},
            }, ensure_ascii=False)
        snap = _snapshot_read()
        return True, json.dumps({
            "defaults_by_class": _limit_defaults(),
            "overrides": _limit_overrides(),
            "enforcement": _enforcement(),
            "tracked_sigils": sorted((snap.get("sigils") or {}).keys()),
            "prices": _prices(),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_limit_get failed: %s" % e


def action_null1_limit_check(params, run_ctx):
    """null1_limit_check: "if the call happened right now — would it
    pass?" — current usage vs the limits, headroom, the deny list."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        sigil = _sigil_norm(p.get("sigil"))
        if not sigil or not _sigil_valid(sigil):
            return False, "provide a sigil (the full NULL1)"
        eff, rclass = _effective_limits(sigil)
        totals = _usage_totals(sigil)
        deny, breached = _over_limits(totals, eff)
        headroom = {}
        for key in LIMIT_KEYS:
            cap = float(eff.get(key) or 0)
            if cap <= 0:
                headroom[key] = None   # limit off
            elif key == "tokens_per_day":
                headroom[key] = max(0, cap - totals["tokens_day"])
            elif key == "cost_per_month":
                headroom[key] = max(0.0, cap - totals["cost_month_mus"] / 1e6)
            else:
                headroom[key] = max(0, cap - totals["tool_min"])
        return True, json.dumps({
            "sigil": sigil, "rclass": rclass, "limits": eff,
            "usage": totals, "headroom": headroom,
            "would_deny": deny, "breached": breached,
            "enforcement": _enforcement(),
            "verdict": ("BLOCKED (hard)" if deny and _enforcement() == "hard"
                        else "alerted (soft)" if breached
                        else "ok"),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_limit_check failed: %s" % e


def _usage_rows(sigil, period, hours):
    """(where, args) for the usage queries of the chosen period."""
    where, args = [], []
    day, month = _period_keys()
    if sigil:
        where.append("sigil=?")
        args.append(sigil)
    if period == "day":
        where.append("day=?")
        args.append(day)
    elif period == "month":
        where.append("day LIKE ?")
        args.append(month + "%")
    elif period == "week":
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        where.append("day>=?")
        args.append(cutoff)
    elif hours and hours > 0:
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(time.time() - hours * 86400))
        where.append("day>=?")
        args.append(cutoff)
    return where, args


def action_null1_usage(params, run_ctx):
    """null1_usage: the spend of an entity (sigil) or the classes over
    a period (period=day|week|month) — tokens, cost_usd,
    llm/tool/hitl counters."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        period = str(p.get("period") or "day").strip().lower()
        if period not in ("day", "week", "month"):
            return False, "period is day|week|month, not %r" % period[:16]
        sigil = _sigil_norm(p.get("sigil"))
        if sigil and not _sigil_valid(sigil):
            return False, "invalid NULL1 format: %s…" % sigil[:14]
        where, args = _usage_rows(sigil, period, 0)
        cond = (" WHERE " + " AND ".join(where)) if where else ""
        row = _q("SELECT COALESCE(SUM(tokens),0) t, COALESCE(SUM(cost_mus),0) c,"
                 " COALESCE(SUM(llm),0) l, COALESCE(SUM(tool),0) tl,"
                 " COALESCE(SUM(hitl),0) h FROM usage" + cond,
                 tuple(args), "one")
        out = {
            "sigil": sigil or None, "period": period,
            "tokens": int(row["t"] or 0),
            "cost_usd": round(int(row["c"] or 0) / 1e6, 6),
            "llm_calls": int(row["l"] or 0),
            "tool_calls": int(row["tl"] or 0),
            "hitl_calls": int(row["h"] or 0),
            "prices_note": "cost per the provider_prices config (USD per "
                           "1M tokens); unpriced providers cost 0",
        }
        if not sigil:
            by_class = {}
            for r in _q("SELECT sigil FROM usage" + cond + " GROUP BY sigil",
                        tuple(args)):
                cls = _rclass_of(r["sigil"])
                bucket = by_class.setdefault(cls, {"tokens": 0, "cost_mus": 0,
                                                   "llm": 0, "tool": 0,
                                                   "hitl": 0, "entities": 0})
                ur, _ = _usage_rows(r["sigil"], period, 0)
                ucond = (" WHERE " + " AND ".join(ur)) if ur else ""
                urow = _q("SELECT COALESCE(SUM(tokens),0) t,"
                          " COALESCE(SUM(cost_mus),0) c, COALESCE(SUM(llm),0) l,"
                          " COALESCE(SUM(tool),0) tl, COALESCE(SUM(hitl),0) h"
                          " FROM usage" + ucond, tuple(ur), "one")
                bucket["tokens"] += int(urow["t"] or 0)
                bucket["cost_mus"] += int(urow["c"] or 0)
                bucket["llm"] += int(urow["l"] or 0)
                bucket["tool"] += int(urow["tl"] or 0)
                bucket["hitl"] += int(urow["h"] or 0)
                bucket["entities"] += 1
            for b in by_class.values():
                b["cost_usd"] = round(b.pop("cost_mus") / 1e6, 6)
            out["by_class"] = by_class
        return True, json.dumps(out, ensure_ascii=False)
    except Exception as e:
        return False, "null1_usage failed: %s" % e


def action_null1_report(params, run_ctx):
    """null1_report: the budget summary over a period — who spent how
    much, whose limits are breached, whose call is blocked (hard)."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        period = str(p.get("period") or "day").strip().lower()
        if period not in ("day", "week", "month"):
            return False, "period is day|week|month, not %r" % period[:16]
        snap = _snapshot_read()
        sigils_state = snap.get("sigils") if isinstance(snap.get("sigils"), dict) else {}
        entities = []
        for sigil, state in sorted(sigils_state.items(),
                                   key=lambda kv: -int(kv[1].get("tokens_day") or 0)):
            eff, rclass = _effective_limits(sigil)
            deny, breached = _over_limits(state, eff)
            entities.append({
                "sigil": sigil, "rclass": rclass,
                "tokens_day": state.get("tokens_day", 0),
                "cost_month_usd": round(int(state.get("cost_month_mus") or 0) / 1e6, 6),
                "tool_min": state.get("tool_min", 0),
                "limits": eff, "deny": deny,
                "breached": [b["limit"] for b in breached],
                "verdict": ("BLOCKED (hard)" if deny and _enforcement() == "hard"
                            else "alerted (soft)" if breached else "ok"),
            })
        blocked = [e for e in entities if e["deny"]
                   and _enforcement() == "hard"]
        return True, json.dumps({
            "period": period, "enforcement": _enforcement(),
            "tracked": len(entities),
            "entities": entities[:50],
            "blocked_now": [{"sigil": e["sigil"], "deny": e["deny"]}
                            for e in blocked],
            "text": ("NULL1 budgets: %d tracked, enforcement=%s, blocked=%d"
                     % (len(entities), _enforcement(), len(blocked))),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_report failed: %s" % e


def action_null1_top(params, run_ctx):
    """null1_top: the top consumers over a period by metric (tokens|cost|tool|hitl)."""
    try:
        if not _ready():
            return False, "null1-core is not loaded (on_load did not run)"
        p = params or {}
        period = str(p.get("period") or "day").strip().lower()
        if period not in ("day", "week", "month"):
            return False, "period is day|week|month, not %r" % period[:16]
        metric = str(p.get("metric") or "tokens").strip().lower()
        col = {"tokens": "SUM(tokens)", "cost": "SUM(cost_mus)",
               "tool": "SUM(tool)", "tool_calls": "SUM(tool)",
               "hitl": "SUM(hitl)", "llm": "SUM(llm)"}.get(metric)
        if not col:
            return False, ("metric is tokens|cost|tool|hitl|llm, not %r"
                           % metric[:24])
        try:
            n = max(1, min(50, int(float(p.get("n") or 10))))
        except (TypeError, ValueError):
            n = 10
        where, args = _usage_rows(None, period, 0)
        cond = (" WHERE " + " AND ".join(where)) if where else ""
        rows = _q("SELECT sigil, %s v FROM usage%s GROUP BY sigil "
                  "ORDER BY v DESC LIMIT ?" % (col, cond),
                  tuple(args) + (n,))
        out = []
        for r in rows:
            entry = {"sigil": r["sigil"], "rclass": _rclass_of(r["sigil"]),
                     "value": int(r["v"] or 0)}
            if metric == "cost":
                entry["value_usd"] = round(entry["value"] / 1e6, 6)
                entry["value"] = entry["value_usd"]
            out.append(entry)
        return True, json.dumps({
            "metric": metric, "period": period, "top": out,
            "text": "top %s: %s" % (metric, "; ".join(
                "%s=%s" % (e["sigil"][:16] + "…", e["value"]) for e in out[:5])),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "null1_top failed: %s" % e


# -------------------------------------------------------------- lifecycle
def on_load(ctx):
    global CTX, _DB, _SOURCES
    CTX = ctx
    _SOURCES = {}
    try:
        _DB = sqlite3.connect(ctx.data_path("deck.db"),
                              check_same_thread=False, timeout=10)
        _DB.row_factory = sqlite3.Row
        _DB.executescript(_SCHEMA)
        _DB.execute("PRAGMA journal_mode=WAL")
        _DB.commit()
    except Exception as e:
        _DB = None
        ctx.log("error", "null1-core cannot open deck.db: %s" % e)
        return
    subscribed = 0
    for name in KERNEL_EVENTS + AUDIT_EVENTS + [IDENTITY_EVENT]:
        try:
            if ctx.on_event(name, _observe):
                subscribed += 1
        except Exception:
            pass
    ctx.log("info", "NULL1 Core active — the entity-centric flight deck "
                    "(%d bus events, cap %d rows, fail-open observer, "
                    "retention CORE/PLUGIN/OTHER)"
                    % (subscribed, _max_events()))


def on_unload(ctx):
    global CTX, _DB
    if CTX is not None:
        ctx.log("info", "null1-core unloaded — the deck file stays")
    if _DB is not None:
        try:
            _DB.close()
        except Exception:
            pass
    _DB = None
    CTX = None
