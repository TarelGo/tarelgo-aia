# Copyright (c) 2026 TarelGo. License: MIT.

"""diagnostics-station v2 — the Neural Network Manager core (no HTTP here).

Loaded by file path from plugin.py (plugin folders are not importable
packages), so the module stays import-clean: stdlib only at module level
(sqlite3 / json / re / time / threading), no kernel imports, no network.

One engine, four callers (all inside plugin.py):
  hook_before_llm_call   — sees the prompt: classifies it, picks a route,
                           applies the NULL1 system prompt, starts the clock
  hook_provider_select   — pins the dynamic provider spec + fallback chain
  hook_after_llm_call    — records usage: latency, tokens, estimated cost
  actions                — CRUD for models / routes / prompts / bindings,
                           A/B test, model chain, usage report, version watch

The 25-point Manager contract (README has the full mapping):
  1  auto-select        — rule classifier (code/long/short/question/ru/en)
  2  quick switch       — station_route_pin + the deck dropdown
  3  sorting            — manual / cost / reliability / speed / frequent / name
  4  token cost         — per-model USD per 1M, displayed per 1k or 1M
  5  request limits     — per-route hourly/daily caps + warn threshold (bell)
  6  response time      — real latency measured between before/after hooks
  7  availability       — station ping statuses gate every route decision
  8  context support    — model metadata context_k feeds the classifier
  9  multimodal         — model metadata flag (informational, surfaced in UI)
  10 server region       — model metadata region
  11 system prompts      — prompt library, NULL1 modes (auto/manual/first/off)
  12 answer format       — model metadata formats
  13 multi-agent chains  — station_chain: up to 5 models in sequence
  14 usage history       — station_usage buckets, frequent-first sorting
  15 markup compat       — model metadata formats (informational)
  16 endpoint monitoring — the station's economical pings (unchanged core)
  17 error logging       — ping history + usage errors + last_error
  18 notifications       — event bell + custom.station.* events on outages/limits
  19 NULL1 prompts       — identities learned from custom.temple.sigil, modes
  20 Override            — priority 150 (LAST routing word: after ways-pro),
                           default_on: true, override_mode config (always/auto/off)
  21 failover chain      — fallback specs (kernel-capped at 3) skip dead routes
  22 version pinning     — station_models.pinned_model + station_check_versions
  23 prompt library      — station_prompts bound to class / server / model
  24 A/B test            — station_ab_test: one prompt, two routes, side by side
  25 local models        — Ollama / llama.cpp: loopback http, self-hosted category

Stability rules (the owner's #1 ask): a failed dynamic provider is a trace
line for the KERNEL (the built-in OR-chain still answers); the manager never
raises inside a hook; every route decision is fail-open (availability first).
"""
import json
import re
import sqlite3
import threading
import time
from datetime import datetime

MANAGER_VERSION = "2.0.0"

KINDS = ("openai", "gemini", "anthropic")
ROUTE_MODES = ("on", "auto", "off")
OVERRIDE_MODES = ("always", "auto", "off")
PROMPT_MODES = ("manual", "auto", "first_connect", "off")
ASSIGN_MODES = ("manual", "auto_class", "round_robin")
SORTS = ("manual", "cost", "reliability", "speed", "frequent", "name")
HEALTHY = ("ok", "degraded", "unknown")   # routes are picked only from these
MAX_CHAIN_STEPS = 5
PENDING_TTL_SEC = 600                      # a decision older than this = a miss
PENDING_MAX = 8                            # bounded ring of in-flight decisions

_LOCK = threading.RLock()
_PENDING: dict = {}                        # fingerprint -> decision (in-flight)
_ROUTE_COUNTER = {"n": 0}                  # round-robin cursor

_CODE_RE = re.compile(r"```|\bdef |\bclass |\bimport |\bfunction |"
                      r"\bSELECT\b.+\bFROM\b|\bconst |\blet |\bfn |<html|<script")
_CYR_RE = re.compile(r"[а-яё]", re.I)


# ------------------------------------------------------------------ schema
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS station_models(
  server_id TEXT NOT NULL,
  model TEXT NOT NULL,
  context_k INTEGER DEFAULT 0,
  multimodal INTEGER DEFAULT 0,
  region TEXT DEFAULT '',
  formats TEXT DEFAULT '',
  system_support INTEGER DEFAULT 1,
  cost_in_per_m REAL DEFAULT 0,
  cost_out_per_m REAL DEFAULT 0,
  pinned_model TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1,
  note TEXT DEFAULT '',
  PRIMARY KEY (server_id, model)
);
CREATE TABLE IF NOT EXISTS station_routes(
  id TEXT PRIMARY KEY,
  server_id TEXT NOT NULL,
  model TEXT NOT NULL,
  pos INTEGER DEFAULT 100,
  mode TEXT DEFAULT 'on',
  max_per_hour INTEGER DEFAULT 0,
  max_per_day INTEGER DEFAULT 0,
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS station_usage(
  route_id TEXT NOT NULL,
  bucket TEXT NOT NULL,
  calls INTEGER DEFAULT 0,
  ok INTEGER DEFAULT 0,
  errors INTEGER DEFAULT 0,
  latency_ms INTEGER DEFAULT 0,
  tokens INTEGER DEFAULT 0,
  cost_mus INTEGER DEFAULT 0,
  PRIMARY KEY (route_id, bucket)
);
CREATE TABLE IF NOT EXISTS station_prompts(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  bind_class TEXT DEFAULT '',
  bind_server TEXT DEFAULT '',
  bind_model TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1,
  created_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS station_bindings(
  scope_type TEXT NOT NULL,
  scope_value TEXT NOT NULL,
  route_id TEXT NOT NULL,
  assigned_at TEXT DEFAULT '',
  by TEXT DEFAULT 'manual',
  PRIMARY KEY (scope_type, scope_value)
);
CREATE TABLE IF NOT EXISTS station_identities(
  agent_id TEXT PRIMARY KEY,
  sigil TEXT DEFAULT '',
  class TEXT DEFAULT '',
  updated_at TEXT DEFAULT ''
);
"""


class ManagerError(ValueError):
    """A data-level refusal (unknown route, bad mode, ...) — never a crash."""


def ensure_schema(con) -> list:
    """Create the v2 tables and add the additive `kind` column to the v1
    server table. Idempotent; returns the list of migrations applied."""
    applied = []
    cols = {r[1] for r in con.execute("PRAGMA table_info(station_servers)")}
    if "kind" not in cols:
        con.execute("ALTER TABLE station_servers ADD COLUMN kind TEXT DEFAULT 'openai'")
        applied.append("station_servers.kind")
    con.executescript(_SCHEMA_V2)
    con.commit()
    return applied


def fingerprint(meta) -> str:
    """A stable in-flight key for one LLM call (chat has no run_id)."""
    m = meta if isinstance(meta, dict) else {}
    return "|".join(str(m.get(k) or "") for k in
                    ("run_id", "task_id", "agent_id", "source"))


# ------------------------------------------------------------------ config
def cfg(ctx, key, default=""):
    try:
        v = ctx.config(key)
    except Exception:  # noqa: BLE001 — an undeclared key must not crash a hook
        v = None
    return v if v not in (None, "") else default


def cfg_num(ctx, key, default, lo=0, hi=10 ** 9):
    try:
        return max(lo, min(hi, int(float(cfg(ctx, key, default)))))
    except (TypeError, ValueError):
        return default


def rules(ctx) -> list:
    """The auto-selection rule table (admin-editable, validated defensively)."""
    raw = cfg(ctx, "auto_rules_json", "")
    if not str(raw).strip():
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        out = []
        for r in data[:20]:
            if isinstance(r, dict) and r.get("match") and r.get("route"):
                out.append({"match": str(r["match"])[:20],
                            "route": str(r["route"])[:64]})
        return out
    except ValueError:
        return []


# ------------------------------------------------------------------ routes
def routes_list(db) -> list:
    rows = db.q("SELECT r.*, s.base_url, s.api_key_ref, s.enabled AS srv_enabled, "
                "s.last_status, s.last_latency_ms, s.kind, s.timeout_sec, s.category "
                "FROM station_routes r LEFT JOIN station_servers s "
                "ON s.id = r.server_id ORDER BY r.pos, r.id")
    for r in rows:
        r["model_row"] = db.one(
            "SELECT * FROM station_models WHERE server_id=? AND model=?",
            [r["server_id"], r["model"]])
    return rows


def usable(routes: list, db) -> list:
    """Routes that may serve a call right now: mode != off, server enabled,
    health ok, the model row (when present) enabled, limits not burned."""
    out = []
    for r in routes:
        if r["mode"] == "off" or not r["base_url"] or not r["srv_enabled"]:
            continue
        if r["last_status"] not in HEALTHY:
            continue
        mr = r["model_row"]
        if mr is not None and not mr["enabled"]:
            continue
        if over_limits(db, r["id"], r["max_per_hour"], r["max_per_day"]):
            continue
        out.append(r)
    return out


def buckets(now=None) -> tuple:
    now = now or datetime.now()
    return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%dT%H")


def bump(db, route_id: str, **fields) -> None:
    day, hour = buckets()
    sets = ", ".join(f"{k}={k}+{int(v)}" for k, v in fields.items())
    for bucket in (day, hour):
        db.ex("INSERT INTO station_usage(route_id,bucket) VALUES(?,?) "
              "ON CONFLICT(route_id,bucket) DO NOTHING", [route_id, bucket])
        db.ex(f"UPDATE station_usage SET {sets} WHERE route_id=? AND bucket=?",
              [route_id, bucket])


def usage_of(db, route_id: str, bucket: str) -> dict:
    row = db.one("SELECT * FROM station_usage WHERE route_id=? AND bucket=?",
                 [route_id, bucket])
    return row or {"calls": 0, "ok": 0, "errors": 0, "latency_ms": 0,
                   "tokens": 0, "cost_mus": 0}


def over_limits(db, route_id: str, per_hour: int, per_day: int) -> bool:
    day, hour = buckets()
    if per_hour and usage_of(db, route_id, hour)["calls"] >= per_hour:
        return True
    if per_day and usage_of(db, route_id, day)["calls"] >= per_day:
        return True
    return False


def warn_threshold_hit(ctx, db, route_id: str, per_hour: int, per_day: int) -> bool:
    """True once per window when the warn percentage is crossed (one bell
    entry per route per window — never a siren)."""
    pct = cfg_num(ctx, "limit_warn_pct", 80, 1, 100)
    day, hour = buckets()
    hit = False
    for span, cap in (("hour", per_hour), ("day", per_day)):
        if not cap:
            continue
        bucket = hour if span == "hour" else day
        used = usage_of(db, route_id, bucket)["calls"]
        if used and used >= cap * pct // 100:
            key = f"limit_warned_{route_id}_{bucket}"
            if not db.kv(key):
                db.kv_set(key, "1")
                hit = True
    return hit


# ----------------------------------------------------------------- identity
def learn_identity(db, data) -> None:
    """custom.temple.sigil: learn sigil <-> agent_id (the null1-core pattern:
    never invent an identifier, only record what temple issued)."""
    data = data if isinstance(data, dict) else {}
    sigil = str(data.get("sigil") or data.get("agent_sigil") or "").strip()[:64]
    agent = str(data.get("agent_id") or data.get("agent") or "").strip()[:64]
    if not sigil or not agent:
        return
    cls = str(data.get("class") or "").strip().upper()[:8]
    db.ex("INSERT INTO station_identities(agent_id,sigil,class,updated_at) "
          "VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET sigil=excluded.sigil, "
          "class=excluded.class, updated_at=excluded.updated_at",
          [agent, sigil, cls, datetime.now().strftime("%Y-%m-%dT%H:%M:%S")])


def identity_of(db, agent_id: str) -> dict:
    if not agent_id:
        return {}
    return db.one("SELECT * FROM station_identities WHERE agent_id=?",
                  [agent_id]) or {}


def binding_for(db, agent_id: str, sigil: str, cls: str):
    """The most specific binding wins: agent > sigil > class."""
    for t, v in (("agent", agent_id), ("sigil", sigil), ("class", cls)):
        if not v:
            continue
        row = db.one("SELECT * FROM station_bindings WHERE scope_type=? AND scope_value=?",
                     [t, str(v).lower() if t == "class" else str(v)])
        if row:
            return row
    return None


def auto_assign(db, ctx, agent_id: str, sigil: str, cls: str, usable_routes: list):
    """The owner's ask: the plugin itself decides which NULL1 gets which
    route. Modes: manual (never auto-assign), auto_class (the class default
    route, config class_route_<cls>), round_robin (the next usable route)."""
    mode = cfg(ctx, "null1_assign_mode", "manual")
    if mode not in ("auto_class", "round_robin") or not (agent_id or sigil):
        return None
    scope_value = sigil or agent_id
    if mode == "auto_class":
        target = cfg(ctx, f"class_route_{(cls or 'other').lower()}", "")
        row = next((r for r in usable_routes if r["id"] == target), None)
        if row is None:
            return None
    else:
        with _LOCK:
            _ROUTE_COUNTER["n"] += 1
            row = usable_routes[_ROUTE_COUNTER["n"] % max(1, len(usable_routes))] \
                if usable_routes else None
        if row is None:
            return None
    db.ex("INSERT INTO station_bindings(scope_type,scope_value,route_id,assigned_at,by) "
          "VALUES('sigil',?,?,?,?) ON CONFLICT(scope_type,scope_value) DO UPDATE "
          "SET route_id=excluded.route_id, assigned_at=excluded.assigned_at, "
          "by=excluded.by",
          [scope_value, row["id"],
           datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "auto:" + mode])
    return row["id"]


# ------------------------------------------------------------------ prompts
def prompt_for(db, route: dict, cls: str) -> dict:
    """The most specific prompt wins: model (server+model) > server > class."""
    for cond, args in (
            ("bind_server=? AND bind_model=?", [route["server_id"], route["model"]]),
            ("bind_server=? AND bind_model=''", [route["server_id"]]),
            ("bind_class=? AND bind_server='' AND bind_model=''", [cls or ""])):
        row = db.one(f"SELECT * FROM station_prompts WHERE enabled=1 AND {cond} "
                     "ORDER BY id LIMIT 1", args)
        if row:
            return row
    return {}


def apply_prompt(ctx, db, route: dict, cls: str, system: str) -> tuple:
    """NULL1 system-prompt modes. Returns (new_system, prompt_id)."""
    mode = cfg(ctx, "null1_prompt_mode", "manual")
    if mode not in PROMPT_MODES or mode == "off":
        return system, ""
    chosen = {}
    if mode == "manual":
        pid = db.kv("current_prompt_id", "")
        chosen = db.one("SELECT * FROM station_prompts WHERE id=? AND enabled=1",
                        [pid]) or {}
    else:
        chosen = prompt_for(db, route, cls)
    if not chosen or not str(chosen["body"]).strip():
        return system, ""
    if mode == "first_connect":
        key = f"first_prompt_{route['id']}"
        if db.kv(key):
            return system, ""
        db.kv_set(key, datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    body = str(chosen["body"]).strip()[:8000]
    base = (system or "").strip()
    return (body + ("\n\n" + base if base else "")), chosen["id"]


# --------------------------------------------------------------- classifier
def classify(prompt: str) -> set:
    """Cheap, explainable tags: code / long / short / question / ru / en."""
    p = prompt or ""
    tags = set()
    if _CODE_RE.search(p):
        tags.add("code")
    if len(p) > 1800:
        tags.add("long")
    if len(p) <= 400:
        tags.add("short")
    if p.rstrip().endswith(("?", "?")):
        tags.add("question")
    cyr = len(_CYR_RE.findall(p))
    if cyr > max(3, len(p) // 12):
        tags.add("ru")
    elif p and cyr <= 2:
        tags.add("en")
    return tags


# -------------------------------------------------------------- the decision
def decide(ctx, db, meta, prompt: str):
    """Pick the route for one call. Returns the decision dict or None
    (None = stay out of the way, the built-in OR-chain answers)."""
    usable_routes = usable(routes_list(db), db)
    if not usable_routes:
        return None
    meta = meta if isinstance(meta, dict) else {}
    agent_id = str(meta.get("agent_id") or "")
    ident = identity_of(db, agent_id)
    cls = ident.get("class", "")
    chosen, why = None, ""
    override = cfg(ctx, "override_mode", "always")
    pinned = db.kv("pinned_route", "")

    # 1) the pinned route wins when Override is always/auto (the quick-switch)
    if override in ("always", "auto") and pinned:
        row = next((r for r in usable_routes if r["id"] == pinned), None)
        if row:
            chosen, why = row, "pinned"

    # 2) the NULL1 binding (agent > sigil > class) — the souls distribution
    if chosen is None:
        b = binding_for(db, agent_id, ident.get("sigil", ""), cls)
        if b:
            row = next((r for r in usable_routes if r["id"] == b["route_id"]), None)
            if row:
                chosen, why = row, f"bound:{b['scope_type']}:{b['scope_value']}"

    # 3) the auto rules (the classifier); in auto-Override a rule replaces
    #    a BINDING but never the admin's pinned route; auto_select=off
    #    disables the classifier entirely (pin/bindings/order only)
    if (chosen is None or (override == "auto" and why.startswith("bound:"))) \
            and cfg(ctx, "auto_select", "on") == "on":
        tags = classify(prompt)
        for rule in rules(ctx):
            if rule["match"] in tags or rule["match"] == "*":
                row = next((r for r in usable_routes if r["id"] == rule["route"]),
                           None)
                if row:
                    chosen, why = row, f"rule:{rule['match']}"
                    break

    # 4) the first usable route in the manual order
    if chosen is None:
        chosen, why = usable_routes[0], "order"
    if chosen is None:
        return None

    # the souls distribution: auto-assign a missing sigil -> route binding
    if not binding_for(db, agent_id, ident.get("sigil", ""), cls):
        auto_assign(db, ctx, agent_id, ident.get("sigil", ""), cls, usable_routes)

    return {"route_id": chosen["id"], "server_id": chosen["server_id"],
            "model": chosen["model"], "kind": chosen["kind"] or "openai",
            "base_url": chosen["base_url"], "key_ref": chosen["api_key_ref"] or "",
            "timeout": cfg_num(ctx, "route_timeout_sec", 45, 5, 120),
            "why": why, "sigil": ident.get("sigil", ""), "class": cls,
            "prompt_id": "", "t0": time.time(), "fp": fingerprint(meta)}


def build_spec(ctx, db, decision):
    """The dynamic provider spec + the fallback chain (kernel-capped at 3).
    Secrets are resolved by reference; a missing secret makes the route a
    keyless one (some self-hosted servers need none)."""
    if not decision:
        return None
    key = _resolve_key(ctx, decision.get("key_ref"))
    fb_count = cfg_num(ctx, "max_fallbacks", 3, 0, 3)
    fbs = []
    if fb_count:
        others = [r for r in usable(routes_list(db), db)
                  if r["id"] != decision["route_id"]]
        for r in others[:fb_count]:
            fbs.append({"name": f"station:{r['id']}"[:60],
                        "kind": r["kind"] or "openai",
                        "base_url": r["base_url"],
                        "model": r["model"],
                        "key": _resolve_key(ctx, r["api_key_ref"]),
                        "timeout": decision["timeout"]})
    return {"provider": {"name": f"station:{decision['route_id']}"[:60],
                         "kind": decision["kind"],
                         "base_url": decision["base_url"],
                         "model": decision["model"],
                         "key": key[:2000],
                         "timeout": decision["timeout"],
                         "params": {}},
            "fallbacks": fbs}


def _resolve_key(ctx, ref) -> str:
    ref = ref or ""
    if not ref.startswith("secret:"):
        return ""
    try:
        return ctx.secret(ref.split(":", 1)[1]) or ""
    except Exception:  # noqa: BLE001 — an absent secret is a data condition
        return ""


# ------------------------------------------------------------------ pending
def remember(decision: dict) -> None:
    """Store the in-flight decision (bounded ring + TTL)."""
    with _LOCK:
        _PENDING[decision["fp"]] = decision
        now = time.time()
        for fp in [k for k, v in _PENDING.items()
                   if now - v["t0"] > PENDING_TTL_SEC]:
            _PENDING.pop(fp, None)
        while len(_PENDING) > PENDING_MAX:
            _PENDING.pop(next(iter(_PENDING)))


def recall(fp: str):
    with _LOCK:
        d = _PENDING.pop(fp, None) or _PENDING.pop(_last_fp(), None)
    return d


def peek(fp: str):
    with _LOCK:
        return _PENDING.get(fp) or _PENDING.get(_last_fp())


def _last_fp() -> str:
    return next(iter(_PENDING)) if _PENDING else ""


def sweep_misses(db) -> int:
    """Decisions that never saw an after_llm_call count as errors (bounded
    honesty: the kernel does not report failed calls to plugins)."""
    n = 0
    with _LOCK:
        now = time.time()
        for fp in [k for k, v in _PENDING.items()
                   if now - v["t0"] > PENDING_TTL_SEC]:
            bump(db, _PENDING[fp]["route_id"], errors=1)
            _PENDING.pop(fp, None)
            n += 1
    return n


# -------------------------------------------------------------------- usage
def record_routed(db, decision: dict) -> None:
    bump(db, decision["route_id"], calls=1)


def record_success(db, decision: dict, latency_ms: int, tokens: int,
                   cost_mus: int) -> None:
    bump(db, decision["route_id"], ok=1,
         latency_ms=int(max(0, latency_ms)), tokens=int(max(0, tokens)),
         cost_mus=int(max(0, cost_mus)))


def estimate_cost(model_row, tokens_in: int, tokens_out: int) -> int:
    """Micro-USD: (USD per 1M) x tokens = tokens x price, in micro-dollars."""
    if not model_row:
        return 0
    ci = float(model_row["cost_in_per_m"] or 0)
    co = float(model_row["cost_out_per_m"] or 0)
    return int(round(tokens_in * ci + tokens_out * co))


# ---------------------------------------------------------------- LLM calls
def _safe_json(raw):
    try:
        return json.loads(raw or "{}")
    except ValueError:
        return {}


def _extract_openai(data) -> str:
    ch = (data.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    return str(msg.get("content") or "")


def _extract_gemini(data) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))


def _extract_anthropic(data) -> str:
    blocks = data.get("content") or []
    return "".join(str(b.get("text") or "") for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text")


def llm_call(ctx, server: dict, model: str, kind: str, system: str,
             prompt: str, timeout: int = 45) -> dict:
    """One real call through ctx.http (the network allowlist governs).
    Returns {ok, text, ms, status, error, tokens}."""
    base = (server.get("base_url") or "").rstrip("/")
    if not base:
        return {"ok": False, "text": "", "ms": 0, "status": 0,
                "error": "no base_url", "tokens": 0}
    key = _resolve_key(ctx, server.get("api_key_ref"))
    kind = kind if kind in KINDS else "openai"
    timeout = max(5, min(120, int(timeout or 45)))
    t0 = time.monotonic()
    try:
        if kind == "gemini":
            url = f"{base}/v1beta/models/{model}:generateContent?key={key}"
            body = {"contents": [{"parts": [{"text": prompt}], "role": "user"}]}
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            res = ctx.http("POST", url,
                           headers={"content-type": "application/json"},
                           body=json.dumps(body), timeout=timeout)
            text = _extract_gemini(_safe_json(res.get("text")))
        elif kind == "anthropic":
            body = {"model": model, "max_tokens": 1024,
                    "messages": [{"role": "user", "content": prompt}]}
            if system:
                body["system"] = system
            res = ctx.http("POST", f"{base}/v1/messages", headers={
                "x-api-key": key, "anthropic-version": "2023-06-01",
                "content-type": "application/json"},
                body=json.dumps(body), timeout=timeout)
            text = _extract_anthropic(_safe_json(res.get("text")))
        else:
            messages = ([{"role": "system", "content": system}]
                        if system else []) \
                + [{"role": "user", "content": prompt}]
            res = ctx.http("POST", f"{base}/chat/completions", headers={
                "authorization": f"Bearer {key}",
                "content-type": "application/json"},
                body=json.dumps({"model": model, "messages": messages}),
                timeout=timeout)
            text = _extract_openai(_safe_json(res.get("text")))
    except Exception as exc:  # noqa: BLE001 — a call is a result, not a crash
        return {"ok": False, "text": "", "ms": 0, "status": 0,
                "error": f"{type(exc).__name__}: {exc}"[:200], "tokens": 0}
    ms = int((time.monotonic() - t0) * 1000)
    ok = bool(res.get("ok")) and bool(text)
    err = "" if ok else (res.get("error")
                         or f"HTTP {res.get('status')}: {str(res.get('text'))[:120]}")
    return {"ok": ok, "text": text, "ms": ms, "status": res.get("status") or 0,
            "error": err[:200], "tokens": len(text) // 4 if text else 0}


# --------------------------------------------------------------- deck state
def deck_state(db) -> dict:
    """Everything the deck UI needs — never a secret value, only refs."""
    day, hour = buckets()
    servers = db.q("SELECT id,label,provider,base_url,model,category,kind,enabled,"
                   "last_status,last_http,last_latency_ms,last_error,last_pinged_at,"
                   "api_key_ref FROM station_servers ORDER BY label COLLATE NOCASE")
    for s in servers:
        s["key_ref_set"] = bool(s.get("api_key_ref") or "")
        s.pop("api_key_ref", None)
    models = db.q("SELECT server_id,model,context_k,multimodal,region,formats,"
                  "system_support,cost_in_per_m,cost_out_per_m,pinned_model,enabled "
                  "FROM station_models ORDER BY server_id, model")
    out_routes = []
    for r in routes_list(db):
        u_day = usage_of(db, r["id"], day)
        calls, ok = u_day["calls"], u_day["ok"]
        out_routes.append({
            "id": r["id"], "server_id": r["server_id"], "model": r["model"],
            "pos": r["pos"], "mode": r["mode"],
            "max_per_hour": r["max_per_hour"], "max_per_day": r["max_per_day"],
            "status": r["last_status"], "latency_ms": r["last_latency_ms"],
            "cost_day_usd": round(u_day["cost_mus"] / 1e6, 4),
            "calls_day": calls, "ok_day": ok, "errors_day": u_day["errors"],
            "avg_ms_day": int(u_day["latency_ms"] / ok) if ok else 0,
            "reliability": round(ok / calls, 3) if calls else None,
        })
    prompts = db.q("SELECT id,title,bind_class,bind_server,bind_model,enabled "
                   "FROM station_prompts ORDER BY id")
    bindings = db.q("SELECT scope_type,scope_value,route_id,assigned_at,by "
                    "FROM station_bindings ORDER BY scope_type, scope_value")
    identities = db.q("SELECT agent_id,sigil,class,updated_at FROM station_identities "
                      "ORDER BY updated_at DESC LIMIT 50")
    return {"version": MANAGER_VERSION, "servers": servers, "models": models,
            "routes": out_routes, "prompts": prompts, "bindings": bindings,
            "identities": identities, "pinned": db.kv("pinned_route", ""),
            "current_prompt": db.kv("current_prompt_id", ""),
            "buckets": {"day": day, "hour": hour}}
