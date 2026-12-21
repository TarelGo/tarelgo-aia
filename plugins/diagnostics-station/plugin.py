# Copyright (c) 2026 TarelGo. License: MIT.

"""diagnostics-station — Station / Radar AND the Neural Network Manager (v2).

An address book of LLM providers and persistent connections in the style of
a server-browser (CS): a permanent list, statuses, ping, sorting, categories,
smart buttons. Not just another dashboard — a working observation station.
From v2.0.0 it is ALSO the Neural Network Manager: auto model selection,
the quick switch, per-route failover with the Override word (the LAST one
in the provider_select chain — priority 150, after ways-pro), request
limits, real latency and cost accounting, the NULL1 soul distribution
(bindings learned from custom.temple.sigil), the system-prompt library
(manual / auto / first-connect modes), version pinning, A/B tests and
multi-model chains. All 25 spec points are covered — README.md has the map.

Design notes
------------
- Storage: a private SQLite DB in the plugin data dir (fs: true), tables
  station_servers + station_history + kv (v1) and station_models +
  station_routes + station_usage + station_prompts + station_bindings +
  station_identities (v2, additive; the v1 DB upgrades in place). JSON
  export/import WITHOUT secrets.
- Secrets: a record stores ONLY api_key_ref (e.g. "secret:openrouter_main");
  the value is resolved through ctx.secret() at call time and never logged.
- Ping is deliberately economical (the spec's core):
    * per-endpoint min_interval_sec (default 60) — a re-ping inside the
      window is refused with next_allowed_at;
    * per-endpoint max_per_day (default 200) — a daily fuse;
    * ping result cache TTL (default 300 s) — fresh pings come from cache;
    * 429 -> respect Retry-After + exponential next_allowed_at;
    * 401/403 -> auth_failed, no hammering;
    * STOP-CRANK station_stop / station_resume kills the queue;
    * auto-ping is NOT built in: schedule station_ping_all via patrol trees.
- Routing (v2) is fail-open by contract: hooks never raise, an unusable
  route is skipped, a failed dynamic provider is a kernel trace line and
  the built-in OR-chain still answers. Override is a CONFIG CHOICE
  (override_mode: always | auto | off), default always — the owner's ask:
  the manager ships enabled and its routing decision is the last word
  (priority 150 runs AFTER ways-pro 100, so its modify payload wins).
- The deck (ui/deck.html + station_deck.py) is an optional loopback sidecar
  in the task-composer board tradition: quick switch, sorting, costs, A/B.
"""
import importlib.util
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

CTX = None  # captured in on_load (the net-doctor pattern)

STATUSES = ("ok", "degraded", "down", "auth_failed", "rate_limited", "unknown")
CATEGORIES = ("free", "paid", "self-hosted", "ru", "cn", "global", "custom")

_CORE_PATH = Path(__file__).resolve().parent / "station_manager.py"


def _core():
    """Load station_manager.py by path (plugin folders are not importable
    packages). Cached on the module; a changed file re-loads on restart."""
    global _station_core  # noqa: PLW0603
    try:
        return _station_core
    except NameError:
        pass
    spec = importlib.util.spec_from_file_location("station_manager_core", _CORE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _station_core = module
    return _station_core


VERSION = "2.0.0"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS station_servers(
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  provider TEXT DEFAULT '',
  base_url TEXT NOT NULL,
  model TEXT DEFAULT '',
  category TEXT DEFAULT 'custom',
  tags TEXT DEFAULT '[]',
  api_key_ref TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1,
  min_interval_sec INTEGER DEFAULT 0,
  max_per_day INTEGER DEFAULT 0,
  timeout_sec INTEGER DEFAULT 0,
  last_status TEXT DEFAULT 'unknown',
  last_http INTEGER DEFAULT 0,
  last_latency_ms INTEGER DEFAULT 0,
  last_error TEXT DEFAULT '',
  last_pinged_at TEXT DEFAULT '',
  next_allowed_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS station_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  server_id TEXT NOT NULL,
  ts TEXT DEFAULT (datetime('now','localtime')),
  status TEXT NOT NULL,
  http_code INTEGER DEFAULT 0,
  latency_ms INTEGER DEFAULT 0,
  error TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_station_history ON station_history(server_id, id);
CREATE TABLE IF NOT EXISTS station_kv(
  key TEXT PRIMARY KEY, value TEXT);
"""


class _DB:
    def __init__(self, ctx):
        self.path = ctx.data_path("station_db")
        self.con = sqlite3.connect(str(self.path), timeout=10)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(_SCHEMA)
        self.con.commit()
        _core().ensure_schema(self.con)   # v2 additive migration, idempotent

    def q(self, sql, args=()):
        return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def ex(self, sql, args=()):
        cur = self.con.execute(sql, args)
        self.con.commit()
        return cur.lastrowid or 0

    def kv(self, key, default=""):
        row = self.one("SELECT value FROM station_kv WHERE key=?", [key])
        return row["value"] if row else default

    def kv_set(self, key, value):
        self.ex("INSERT INTO station_kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", [key, value])


def _emit(name, data):
    """The plugin's own bus events (declared in the manifest); never raises."""
    try:
        CTX.event_emit(name, data)
    except Exception:  # noqa: BLE001 — the bus is optional sugar
        pass


def on_load(ctx):
    global CTX
    CTX = ctx
    core = _core()
    db = _DB(ctx)
    n = db.one("SELECT COUNT(*) c FROM station_servers")["c"]
    r = db.one("SELECT COUNT(*) c FROM station_routes")["c"]
    subscribed = 0
    try:
        if "custom.temple.sigil" in (ctx.declared_events or []):
            subscribed = 1 if ctx.on_event("custom.temple.sigil", _on_sigil) else 0
    except Exception:  # noqa: BLE001 — the bus is optional
        pass
    ctx.log("info", f"[diagnostics-station] v{VERSION} loaded — the Station and the "
                    f"Neural Network Manager: {n} server(s), {r} route(s), override="
                    f"{core.cfg(ctx, 'override_mode', 'always')}, prompts="
                    f"{core.cfg(ctx, 'null1_prompt_mode', 'manual')}"
                    + (", NULL1 identities: ON" if subscribed else ""))
    _emit("custom.station.route", {"event": "loaded", "version": VERSION})


def on_unload(ctx):
    ctx.log("info", "[diagnostics-station] unloaded — the address book keeps its state")


def _on_sigil(data):
    """custom.temple.sigil: learn the agent -> NULL1 identity (the manager
    never invents identifiers; temple is the single issuer)."""
    try:
        core = _core()
        db = _DB(CTX)
        core.learn_identity(db, data)
        sigil = str((data or {}).get("sigil") or "")[:24]
        agent = str((data or {}).get("agent_id") or "")[:40]
        CTX.log("info", f"[diagnostics-station] NULL1 identity learned: agent "
                        f"{agent} -> {sigil[:12]}...")
    except Exception as exc:  # noqa: BLE001 — a broken event must not crash
        try:
            CTX.log("warn", f"[diagnostics-station] sigil event failed: {exc}")
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ helpers
def _cfg(ctx, key, default):
    try:
        v = ctx.config(key)
    except Exception:
        v = None
    return v if v not in (None, "") else default


def _num(v, default):
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return default


def _policy(ctx, row):
    return {
        "min_interval_sec": row["min_interval_sec"] or _num(_cfg(ctx, "default_min_interval_sec", 60), 60),
        "max_per_day": row["max_per_day"] or _num(_cfg(ctx, "default_max_per_day", 200), 200),
        "timeout_sec": row["timeout_sec"] or _num(_cfg(ctx, "default_timeout_sec", 10), 10),
    }


def _ctx():
    if CTX is None:
        raise RuntimeError("diagnostics-station not loaded — plugin ctx missing")
    return CTX


def _store(run_ctx: dict, var_name: str, value) -> None:
    """Actions return (bool, str); rich data lands in run_ctx["vars"] so
    action trees can interpolate {station_results} etc. (net-doctor style)."""
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _parse_record(form, partial=False):
    """Build the editable column set from params; unknown categories fail."""
    out = {}
    text_fields = {"id": 64, "label": 120, "provider": 40, "base_url": 300,
                   "model": 120, "api_key_ref": 80}
    for k, cap in text_fields.items():
        if k in form:
            out[k] = str(form[k] or "").strip()[:cap]
    if "kind" in form:
        k = str(form["kind"] or "").strip().lower()[:20]
        if k not in _core().KINDS:
            raise ValueError(f"unknown kind '{k}' (allowed: {', '.join(_core().KINDS)})")
        out["kind"] = k
    if "category" in form:
        c = str(form["category"] or "").strip().lower()[:20]
        if c not in CATEGORIES:
            raise ValueError(f"unknown category '{c}' (allowed: {', '.join(CATEGORIES)})")
        out["category"] = c
    if "tags" in form:
        tags = form["tags"] if isinstance(form["tags"], list) else str(form["tags"] or "").split(",")
        out["tags"] = json.dumps([t.strip()[:30] for t in tags if str(t).strip()][:12])
    if "enabled" in form:
        out["enabled"] = 1 if str(form["enabled"]).lower() in ("1", "true", "on", "yes") else 0
    for k in ("min_interval_sec", "max_per_day", "timeout_sec"):
        if k in form:
            out[k] = _num(form[k], 0)
    if "base_url" in out and not out["base_url"].startswith(("http://", "https://")):
        raise ValueError("base_url must start with http:// or https://")
    return out


def _today_count(db, server_id):
    row = db.one("SELECT COUNT(*) c FROM station_history WHERE server_id=? "
                 "AND date(ts)=date('now','localtime')", [server_id])
    return row["c"] if row else 0


def _serve_from_cache(row, ttl):
    if not row["last_pinged_at"]:
        return None
    try:
        age = time.time() - datetime.fromisoformat(row["last_pinged_at"]).timestamp()
    except ValueError:
        return None
    if age > ttl:
        return None
    return {"ok": True, "cached": True, "id": row["id"], "status": row["last_status"],
            "http_code": row["last_http"], "latency_ms": row["last_latency_ms"],
            "error": row["last_error"], "pinged_at": row["last_pinged_at"],
            "cache_age_sec": int(age)}


def _do_ping(ctx, db, row):
    """One real ping with all fuses. Returns the result dict (also stored)."""
    pol = _policy(ctx, row)
    now = time.time()
    # stop-crank (no new pings until resume; explicit single pings refuse too)
    if db.kv("stopped") == "1":
        return {"ok": False, "stopped": True, "id": row["id"],
                "error": "stop-crank engaged — station_resume releases it"}
    # TTL cache first (spec: a repeat ping comes from cache or is refused
    # with next_allowed_at — the cache is the cheapest correct answer)
    ttl = _num(_cfg(ctx, "cache_ttl_sec", 300), 300)
    cached = _serve_from_cache(row, ttl)
    if cached:
        return cached
    # min interval: a stale-cache re-ping inside the window is refused
    if row["next_allowed_at"] and now < row["next_allowed_at"]:
        return {"ok": False, "id": row["id"], "rate_limited_local": True,
                "next_allowed_at": row["next_allowed_at"],
                "error": f"min_interval: next ping allowed in "
                         f"{int(row['next_allowed_at'] - now)}s"}
    # daily fuse (real pings only; cached answers never burn it)
    if _today_count(db, row["id"]) >= pol["max_per_day"]:
        return {"ok": False, "id": row["id"], "daily_fuse": True,
                "error": f"daily fuse burned: {pol['max_per_day']} pings today"}
    # resolve the secret (reference only — never logged)
    key = ""
    ref = row["api_key_ref"] or ""
    if ref.startswith("secret:"):
        try:
            key = ctx.secret(ref.split(":", 1)[1]) or ""
        except Exception as exc:
            key = ""
            ctx.log("warn", f"[diagnostics-station] secret {ref} unavailable: {exc}")
    url = row["base_url"].rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    t0 = time.monotonic()
    res = ctx.http("GET", url, headers=headers, timeout=pol["timeout_sec"])
    latency_ms = int((time.monotonic() - t0) * 1000)
    status, code, err = "down", 0, (res.get("error") or "")[:300]
    if res.get("ok"):
        code = res.get("status") or 0
        if code in (401, 403):
            status = "auth_failed"
        elif code == 429:
            status = "rate_limited"
        elif 200 <= code < 300:
            degraded_ms = _num(_cfg(ctx, "degraded_ms", 2000), 2000)
            status = "degraded" if latency_ms > degraded_ms else "ok"
        elif code >= 500:
            status = "down"
        else:
            status = "down"
            err = err or f"HTTP {code}"
    elif code in (401, 403):
        status = "auth_failed"
    elif code == 429:
        status = "rate_limited"
    ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    # backoff bookkeeping (spec: 429 -> respect Retry-After + exponential)
    next_allowed = 0
    if status == "rate_limited":
        retry_after = _num(res.get("retry_after"), 0) or 30
        fails = db.kv(f"backoff_{row['id']}", "0")
        fails_n = min(5, _num(fails, 0) + 1)
        db.kv_set(f"backoff_{row['id']}", str(fails_n))
        next_allowed = int(now + retry_after + (2 ** fails_n) * 30)
    else:
        db.kv_set(f"backoff_{row['id']}", "0")
        next_allowed = int(now + pol["min_interval_sec"])
    db.ex("UPDATE station_servers SET last_status=?, last_http=?, last_latency_ms=?, "
          "last_error=?, last_pinged_at=?, next_allowed_at=? WHERE id=?",
          [status, code, latency_ms, err, ts, next_allowed, row["id"]])
    db.ex("INSERT INTO station_history(server_id,status,http_code,latency_ms,error) "
          "VALUES(?,?,?,?,?)", [row["id"], status, code, latency_ms, err])
    # keep history bounded: last 200 rows per server
    db.ex("DELETE FROM station_history WHERE server_id=? AND id NOT IN "
          "(SELECT id FROM station_history WHERE server_id=? ORDER BY id DESC LIMIT 200)",
          [row["id"], row["id"]])
    _outage_watch(ctx, db, row["id"], status)
    return {"ok": True, "id": row["id"], "status": status, "http_code": code,
            "latency_ms": latency_ms, "error": err or None, "pinged_at": ts,
            "cached": False, "next_allowed_at": next_allowed}


def _outage_watch(ctx, db, server_id: str, status: str) -> None:
    """Spec point 18: one notification per outage window when an important
    API stays down longer than outage_alert_after_min (never a siren)."""
    if status in ("ok", "degraded", "unknown"):
        db.kv_set(f"outage_since_{server_id}", "")
        db.kv_set(f"outage_alerted_{server_id}", "")
        return
    after_min = _num(_cfg(ctx, "outage_alert_after_min", 10), 10)
    since = db.kv(f"outage_since_{server_id}", "")
    if not since:
        db.kv_set(f"outage_since_{server_id}",
                  datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
        return
    try:
        mins = (datetime.now() - datetime.fromisoformat(since)).total_seconds() / 60
    except ValueError:
        return
    if mins >= after_min and not db.kv(f"outage_alerted_{server_id}"):
        db.kv_set(f"outage_alerted_{server_id}", "1")
        ctx.log("error", f"[diagnostics-station] OUTAGE: {server_id} is {status} "
                         f"for {int(mins)} min — routes skip it until it recovers")
        _emit("custom.station.outage", {"server_id": server_id, "status": status,
                                        "minutes": int(mins)})


# ------------------------------------------------------------------ actions
def action_station_list(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    where, args = [], []
    if params.get("category"):
        where.append("category=?"); args.append(params["category"])
    if params.get("status"):
        where.append("last_status=?"); args.append(params["status"])
    if params.get("enabled") is not None:
        where.append("enabled=?"); args.append(1 if str(params["enabled"]).lower() in ("1", "true", "yes", "on") else 0)
    if params.get("tag"):
        where.append("tags LIKE ?"); args.append(f'%"{params["tag"]}"%')
    order = {"latency": "last_latency_ms", "status": "last_status",
             "last_ping": "last_pinged_at", "label": "label COLLATE NOCASE"}.get(
        params.get("sort"), "label COLLATE NOCASE")
    sql = "SELECT * FROM station_servers"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order} LIMIT 500"
    rows = db.q(sql, args)
    for r in rows:
        r["tags"] = json.loads(r["tags"] or "[]")
    _store(run_ctx, str(params.get("var_name") or "station"), {"servers": rows})
    return True, f"{len(rows)} server(s)" if rows else "address book is empty"


def action_station_add(params, run_ctx):
    ctx = _ctx()
    try:
        rec = _parse_record(params)
    except ValueError as exc:
        return False, str(exc)
    if not rec.get("id") or not rec.get("base_url"):
        return False, "id and base_url are required"
    db = _DB(ctx)
    if db.one("SELECT 1 FROM station_servers WHERE id=?", [rec["id"]]):
        return False, f"server '{rec['id']}' already exists — use station_edit"
    label = rec.get("label") or rec["id"]
    cols = ("id,label,provider,base_url,model,category,kind,tags,api_key_ref,enabled,"
            "min_interval_sec,max_per_day,timeout_sec")
    db.ex(f"INSERT INTO station_servers({cols}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
          [rec["id"], label, rec.get("provider", ""), rec["base_url"],
           rec.get("model", ""), rec.get("category", "custom"),
           rec.get("kind", "openai"), rec.get("tags", "[]"),
           rec.get("api_key_ref", ""), rec.get("enabled", 1),
           rec.get("min_interval_sec", 0), rec.get("max_per_day", 0),
           rec.get("timeout_sec", 0)])
    ctx.log("info", f"[diagnostics-station] added {rec['id']} ({rec['base_url']})")
    return True, f"added {rec['id']}"


def action_station_edit(params, run_ctx):
    ctx = _ctx()
    sid = str(params.get("id") or "").strip()
    if not sid:
        return False, "id required"
    db = _DB(ctx)
    row = db.one("SELECT * FROM station_servers WHERE id=?", [sid])
    if not row:
        return False, f"unknown server '{sid}'"
    rec = _parse_record(params, partial=True)
    rec.pop("id", None)
    if rec.get("label") == "":
        rec.pop("label")
    if not rec:
        return False, "nothing to edit"
    sets = ", ".join(f"{k}=?" for k in rec)
    db.ex(f"UPDATE station_servers SET {sets} WHERE id=?", [*rec.values(), sid])
    return True, f"updated {sid} ({', '.join(rec)})"


def action_station_remove(params, run_ctx):
    ctx = _ctx()
    sid = str(params.get("id") or "").strip()
    db = _DB(ctx)
    if not db.one("SELECT 1 FROM station_servers WHERE id=?", [sid]):
        return False, f"unknown server '{sid}'"
    db.ex("DELETE FROM station_servers WHERE id=?", [sid])
    db.ex("DELETE FROM station_history WHERE server_id=?", [sid])
    db.ex("DELETE FROM station_models WHERE server_id=?", [sid])
    db.ex("DELETE FROM station_routes WHERE server_id=?", [sid])
    return True, f"removed {sid} (with its models and routes)"


def action_station_ping(params, run_ctx):
    ctx = _ctx()
    sid = str(params.get("id") or "").strip()
    if not sid:
        return False, "id required"
    db = _DB(ctx)
    row = db.one("SELECT * FROM station_servers WHERE id=?", [sid])
    if not row:
        return False, f"unknown server '{sid}'"
    if not row["enabled"] and not params.get("force"):
        return False, f"{sid} is disabled (force=1 overrides)"
    res = _do_ping(ctx, db, row)
    line = (f"{sid}: {res.get('status', 'refused')} "
            f"({res.get('latency_ms', '-')} ms, http {res.get('http_code', '-')})"
            + (" [cached]" if res.get("cached") else ""))
    if res.get("error"):
        line += f" — {res['error']}"
    _store(run_ctx, "station_ping", res)
    return bool(res.get("ok")), line


def _ping_batch(ctx, db, rows):
    results, remaining = [], 0
    for i, row in enumerate(rows):
        res = _do_ping(ctx, db, row)
        results.append(res)
        if not res.get("ok") and res.get("stopped"):
            remaining = max(0, len(rows) - i - 1)
            break
    return results, remaining


def action_station_ping_selected(params, run_ctx):
    ctx = _ctx()
    ids = params.get("ids") or []
    if isinstance(ids, str):
        ids = [x.strip() for x in ids.split(",") if x.strip()]
    if not ids:
        return False, "ids required (list or comma string)"
    db = _DB(ctx)
    rows = [r for r in (db.one("SELECT * FROM station_servers WHERE id=?", [i])
                        for i in ids) if r and r["enabled"]]
    batch = min(len(rows), _num(params.get("batch"), 3) or 3)
    results, remaining = _ping_batch(ctx, db, rows[:batch])
    ok_n = sum(1 for r in results if r.get("ok"))
    _store(run_ctx, "station_results", {"results": results})
    return True, (f"pinged {len(results)}/{batch} ({ok_n} fresh/cache), "
                  f"{max(0, len(rows) - batch) + remaining} left — call again")


def action_station_ping_all(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    if db.kv("stopped") == "1":
        return False, "stop-crank ENGAGED — station_resume releases it"
    rows = db.q("SELECT * FROM station_servers WHERE enabled=1 ORDER BY "
                "CASE last_status WHEN 'down' THEN 0 WHEN 'rate_limited' THEN 1 "
                "WHEN 'auth_failed' THEN 2 ELSE 3 END, last_pinged_at")
    if not rows:
        return True, "no enabled servers to ping"
    batch = min(len(rows), _num(params.get("batch"), 3) or 3)
    results, remaining = _ping_batch(ctx, db, rows[:batch])
    ok_n = sum(1 for r in results if r.get("ok"))
    _store(run_ctx, "station_results", {"results": results})
    return True, (f"pinged {len(results)}/{batch} ({ok_n} ok/cache), "
                  f"{max(0, len(rows) - batch) + remaining} remaining — "
                  "call station_ping_all again")


def action_station_stop(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    db.kv_set("stopped", "1")
    ctx.log("warn", "[diagnostics-station] STOP-CRANK engaged — ping queue cleared, "
                    "no new pings until station_resume")
    return True, "stop-crank engaged — no pings until station_resume"


def action_station_resume(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    db.kv_set("stopped", "0")
    return True, "stop-crank released — pings allowed again"


def action_station_status(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    counts = {s: 0 for s in STATUSES}
    for r in db.q("SELECT last_status, COUNT(*) c FROM station_servers GROUP BY last_status"):
        counts[r["last_status"]] = r["c"]
    stopped = db.kv("stopped") == "1"
    total = sum(counts.values())
    line = (f"{total} server(s): "
            + " ".join(f"{k}={v}" for k, v in counts.items() if v)
            + (" — STOP-CRANK ENGAGED" if stopped else ""))
    _store(run_ctx, "station_status", {"counts": counts, "total": total, "stopped": stopped})
    return True, line


def action_station_export(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    rows = db.q("SELECT * FROM station_servers ORDER BY id")
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "label": r["label"], "provider": r["provider"],
            "base_url": r["base_url"], "model": r["model"], "kind": r["kind"] or "openai",
            "category": r["category"], "tags": json.loads(r["tags"] or "[]"),
            "api_key_ref": r["api_key_ref"],  # reference only, never the value
            "enabled": bool(r["enabled"]),
            "ping_policy": {"min_interval_sec": r["min_interval_sec"] or 60,
                            "max_per_day": r["max_per_day"] or 200,
                            "timeout_sec": r["timeout_sec"] or 10},
            "last": {"status": r["last_status"], "http_code": r["last_http"],
                     "latency_ms": r["last_latency_ms"], "error": r["last_error"] or None,
                     "pinged_at": r["last_pinged_at"] or None},
        })
    path = ctx.data_path("station-export.json")
    path.write_text(json.dumps({"exported_at": datetime.now().isoformat(timespec="seconds"),
                                "servers": out}, indent=2, ensure_ascii=False))
    _store(run_ctx, "station_export", {"servers": out})
    return True, f"exported {len(out)} server(s) (secrets excluded) -> {path.name}"


def action_station_import(params, run_ctx):
    ctx = _ctx()
    raw = params.get("json") or ""
    if not raw and params.get("file"):
        p = ctx.data_path(str(params["file"]))
        raw = p.read_text() if p.exists() else ""
    try:
        data = json.loads(raw)
    except ValueError:
        return False, "import: 'json' must be a station export (or set 'file')"
    servers = data.get("servers") if isinstance(data, dict) else data
    if not isinstance(servers, list):
        return False, "no servers[] in the import"
    db = _DB(ctx)
    added = updated = skipped = 0
    for s in servers:
        sid = str(s.get("id") or "").strip()
        if not sid or not s.get("base_url"):
            skipped += 1
            continue
        pol = s.get("ping_policy") or {}
        kind = str(s.get("kind") or "openai").lower()
        if kind not in _core().KINDS:
            kind = "openai"
        if db.one("SELECT 1 FROM station_servers WHERE id=?", [sid]):
            db.ex("UPDATE station_servers SET label=?,provider=?,base_url=?,model=?,"
                  "category=?,kind=?,tags=?,api_key_ref=?,enabled=?,min_interval_sec=?,"
                  "max_per_day=?,timeout_sec=? WHERE id=?",
                  [s.get("label") or sid, s.get("provider", ""), s["base_url"],
                   s.get("model", ""), s.get("category", "custom"), kind,
                   json.dumps(s.get("tags", [])), s.get("api_key_ref", ""),
                   1 if s.get("enabled", True) else 0, _num(pol.get("min_interval_sec"), 60),
                   _num(pol.get("max_per_day"), 200), _num(pol.get("timeout_sec"), 10), sid])
            updated += 1
        else:
            db.ex("INSERT INTO station_servers(id,label,provider,base_url,model,category,"
                  "kind,tags,api_key_ref,enabled,min_interval_sec,max_per_day,timeout_sec) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  [sid, s.get("label") or sid, s.get("provider", ""), s["base_url"],
                   s.get("model", ""), s.get("category", "custom"), kind,
                   json.dumps(s.get("tags", [])), s.get("api_key_ref", ""),
                   1 if s.get("enabled", True) else 0, _num(pol.get("min_interval_sec"), 60),
                   _num(pol.get("max_per_day"), 200), _num(pol.get("timeout_sec"), 10)])
            added += 1
    return True, (f"import: {added} added, {updated} updated, {skipped} skipped "
                  "(secrets are never imported — set them on the Plugins page)")


def action_station_history(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    limit = min(200, _num(params.get("limit"), 50) or 50)
    if params.get("id"):
        rows = db.q("SELECT * FROM station_history WHERE server_id=? ORDER BY id DESC LIMIT ?",
                    [params["id"], limit])
    else:
        rows = db.q("SELECT * FROM station_history ORDER BY id DESC LIMIT ?", [limit])
    _store(run_ctx, "station_history", {"rows": rows})
    return True, f"{len(rows)} history row(s)"


_BADGE = {"ok": "#1d7a46", "degraded": "#8a6d1b", "down": "#b3261e",
          "auth_failed": "#b3261e", "rate_limited": "#7a4b1d", "unknown": "#3a4150"}


def action_station_report(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    rows = db.q("SELECT * FROM station_servers ORDER BY label COLLATE NOCASE")
    hist = {}
    for r in rows:
        hist[r["id"]] = db.q("SELECT status, latency_ms FROM station_history "
                             "WHERE server_id=? ORDER BY id DESC LIMIT 30", [r["id"]])
    counts = {s: 0 for s in STATUSES}
    for r in rows:
        counts[r["last_status"]] += 1
    parts = [f"<h2>Station report — {datetime.now():%Y-%m-%d %H:%M}</h2>",
             "<p>" + " · ".join(f"<b style='color:{_BADGE[k]}'>{k}: {v}</b>"
                                for k, v in counts.items()) + "</p>",
             "<table border=1 cellpadding=6 style='border-collapse:collapse'>",
             "<tr><th>Label</th><th>Category</th><th>Status</th><th>Latency</th>"
             "<th>Last ping</th><th>Model</th><th>History</th></tr>"]
    for r in rows:
        spark = " ".join(f"<span title='{h['status']} {h['latency_ms']}ms'>"
                         f"<b style='color:{_BADGE.get(h['status'], '#888')}'>|</b></span>"
                         for h in reversed(hist[r["id"]]))
        parts.append(
            f"<tr><td>{r['label']}</td><td>{r['category']}</td>"
            f"<td><span style='background:{_BADGE.get(r['last_status'], '#888')};"
            f"color:#fff;padding:1px 8px;border-radius:9px'>{r['last_status']}</span></td>"
            f"<td>{r['last_latency_ms']} ms</td><td>{r['last_pinged_at'] or '—'}</td>"
            f"<td>{r['model']}</td><td>{spark or '—'}</td></tr>")
    parts.append("</table>")
    html = ("<html><head><meta charset='utf-8'><title>TarelGo Station</title></head>"
            "<body style='font-family:sans-serif;background:#10131a;color:#e8ecf3'>"
            + "".join(parts) + "</body></html>")
    path = ctx.data_path("station-report.html")
    path.write_text(html, encoding="utf-8")
    _store(run_ctx, "station_report", {"path": str(path)})
    return True, f"report written -> {path} ({len(rows)} server(s))"


# ------------------------------------------------------------------- hooks
def hook_before_llm_call(payload):
    """Plugin API 2.0 decision point. The ONLY hook that sees the prompt:
    classify it, pick the route, apply the NULL1 system prompt, start the
    clock. Never raises; returns None (allow) or a modify verdict."""
    try:
        return _hook_before(payload)
    except Exception:  # noqa: BLE001 — a manager bug must never block a call
        return None


def _hook_before(payload):
    if not isinstance(payload, dict) or CTX is None:
        return None
    core = _core()
    ctx = CTX
    if core.cfg(ctx, "override_mode", "always") not in ("always", "auto"):
        return None   # Override off: the manager stays out of the LLM path
    prompt = str(payload.get("prompt") or "")
    system = str(payload.get("system") or "")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    db = _DB(ctx)
    core.sweep_misses(db)
    decision = core.decide(ctx, db, meta, prompt)
    if not decision:
        return None
    core.record_routed(db, decision)
    # spec point 5: the warn threshold fires once per route per window
    route_row = db.one("SELECT * FROM station_routes WHERE id=?", [decision["route_id"]]) or {}
    if core.warn_threshold_hit(ctx, db, decision["route_id"],
                               route_row.get("max_per_hour", 0),
                               route_row.get("max_per_day", 0)):
        ctx.log("warn", f"[diagnostics-station] route '{decision['route_id']}' "
                        f"is nearing its request limit — failover may kick in")
        _emit("custom.station.limit", {"route_id": decision["route_id"],
                                       "max_per_hour": route_row.get("max_per_hour", 0),
                                       "max_per_day": route_row.get("max_per_day", 0)})
    # spec point 19: the NULL1 system prompt (manual/auto/first_connect)
    new_system, pid = core.apply_prompt(ctx, db,
                                        {"id": decision["route_id"],
                                         "server_id": decision["server_id"],
                                         "model": decision["model"]},
                                        decision["class"], system)
    if pid:
        decision["prompt_id"] = pid
    core.remember(decision)
    if new_system != system:
        out = dict(payload)
        out["system"] = new_system
        return {"verdict": "modify", "payload": out}
    return None


def hook_provider_select(payload):
    """Plugin API 2.1 decision point: pin the chosen dynamic provider spec
    plus the failover chain (kernel-capped at 3). Priority 150 = the LAST
    routing word (after ways-pro 100), so Override really overrides."""
    try:
        return _hook_select(payload)
    except Exception:  # noqa: BLE001
        return None


def _hook_select(payload):
    if CTX is None:
        return None
    core = _core()
    meta = payload.get("meta") if isinstance(payload, dict) and \
        isinstance(payload.get("meta"), dict) else {}
    decision = core.peek(core.fingerprint(meta))
    if not decision:
        return None
    db = _DB(CTX)
    spec = core.build_spec(CTX, db, decision)
    if not spec:
        return None
    _emit("custom.station.route", {"route_id": decision["route_id"],
                                   "model": decision["model"],
                                   "why": decision["why"],
                                   "sigil": decision.get("sigil", "")})
    return {"verdict": "modify", "payload": spec}


def hook_after_llm_call(payload):
    """Plugin API 2.0 decision point: record the SUCCESS usage — real
    latency (before->after), token estimate, estimated cost."""
    try:
        return _hook_after(payload)
    except Exception:  # noqa: BLE001
        return None


def _hook_after(payload):
    if not isinstance(payload, dict) or CTX is None:
        return None
    core = _core()
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    decision = core.recall(core.fingerprint(meta))
    if not decision:
        return None
    db = _DB(CTX)
    text = str(payload.get("text") or "")
    prompt = str(payload.get("prompt") or "")
    latency_ms = int((time.time() - decision.get("t0", time.time())) * 1000)
    tokens = max(1, (len(prompt) + len(text)) // 4)
    model_row = db.one("SELECT * FROM station_models WHERE server_id=? AND model=?",
                       [decision["server_id"], decision["model"]])
    cost_mus = core.estimate_cost(model_row,
                                  len(prompt) // 4, len(text) // 4)
    core.record_success(db, decision, latency_ms, tokens, cost_mus)
    return None


# ------------------------------------------------------- v2: manager actions
def _truthy(v):
    return str(v).lower() in ("1", "true", "on", "yes")


def _opt_int(params, key, default=0):
    v = params.get(key, default)
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _opt_float(params, key, default=0.0):
    try:
        return float(params.get(key, default))
    except (TypeError, ValueError):
        return default


def action_station_manager_status(params, run_ctx):
    """The Manager card: override mode, pinned route, counts, today's usage."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    day, hour = core.buckets()
    routes = core.routes_list(db)
    usable = core.usable(routes, db)
    today = {r["id"]: core.usage_of(db, r["id"], day) for r in routes}
    calls = sum(u["calls"] for u in today.values())
    ok = sum(u["ok"] for u in today.values())
    cost_mus = sum(u["cost_mus"] for u in today.values())
    out = {
        "version": VERSION, "override_mode": core.cfg(ctx, "override_mode", "always"),
        "null1_prompt_mode": core.cfg(ctx, "null1_prompt_mode", "manual"),
        "null1_assign_mode": core.cfg(ctx, "null1_assign_mode", "manual"),
        "pinned_route": db.kv("pinned_route", ""),
        "routes": len(routes), "usable_now": len(usable),
        "servers": db.one("SELECT COUNT(*) c FROM station_servers")["c"],
        "models": db.one("SELECT COUNT(*) c FROM station_models")["c"],
        "prompts": db.one("SELECT COUNT(*) c FROM station_prompts WHERE enabled=1")["c"],
        "bindings": db.one("SELECT COUNT(*) c FROM station_bindings")["c"],
        "identities": db.one("SELECT COUNT(*) c FROM station_identities")["c"],
        "today_calls": calls, "today_ok": ok,
        "today_cost_usd": round(cost_mus / 1e6, 4),
        "stopped": db.kv("stopped") == "1",
    }
    line = (f"Manager v{VERSION}: override={out['override_mode']}, pinned="
            f"{out['pinned_route'] or '—'}, routes {out['usable_now']}/{out['routes']} "
            f"usable, today {ok}/{calls} calls, ~${out['today_cost_usd']}")
    _store(run_ctx, "manager_status", out)
    return True, line


def action_station_model_set(params, run_ctx):
    """Upsert one model's metadata (cost per 1M, context, region, formats,
    multimodal, pinned version). The Manager's price sheet."""
    ctx = _ctx()
    db = _DB(ctx)
    server_id = str(params.get("server_id") or "").strip()
    model = str(params.get("model") or "").strip()
    if not server_id or not model:
        return False, "server_id and model are required"
    if not db.one("SELECT 1 FROM station_servers WHERE id=?", [server_id]):
        return False, f"unknown server '{server_id}' — station_add first"
    db.ex("INSERT INTO station_models(server_id,model,context_k,multimodal,region,"
          "formats,system_support,cost_in_per_m,cost_out_per_m,pinned_model,enabled,"
          "note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
          "ON CONFLICT(server_id,model) DO UPDATE SET context_k=excluded.context_k, "
          "multimodal=excluded.multimodal, region=excluded.region, "
          "formats=excluded.formats, system_support=excluded.system_support, "
          "cost_in_per_m=excluded.cost_in_per_m, cost_out_per_m=excluded.cost_out_per_m, "
          "pinned_model=excluded.pinned_model, enabled=excluded.enabled, "
          "note=excluded.note",
          [server_id, model[:120], _opt_int(params, "context_k"),
           1 if _truthy(params.get("multimodal")) else 0,
           str(params.get("region") or "")[:40],
           str(params.get("formats") or "")[:120],
           0 if params.get("system_support") is not None
           and not _truthy(params.get("system_support")) else 1,
           _opt_float(params, "cost_in_per_m"), _opt_float(params, "cost_out_per_m"),
           str(params.get("pinned_model") or "")[:120],
           0 if params.get("enabled") is not None and not _truthy(params.get("enabled")) else 1,
           str(params.get("note") or "")[:200]])
    return True, f"model metadata saved: {server_id} / {model}"


def action_station_model_list(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    if params.get("server_id"):
        rows = db.q("SELECT * FROM station_models WHERE server_id=? ORDER BY model",
                    [str(params["server_id"])])
    else:
        rows = db.q("SELECT * FROM station_models ORDER BY server_id, model")
    # spec point 4: the price per THOUSAND tokens next to the per-1M sheet
    for r in rows:
        r["cost_in_per_k"] = round(float(r["cost_in_per_m"] or 0) / 1000.0, 6)
        r["cost_out_per_k"] = round(float(r["cost_out_per_m"] or 0) / 1000.0, 6)
    _store(run_ctx, "station_models", {"models": rows})
    return True, f"{len(rows)} model row(s)"


def action_station_model_remove(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    server_id = str(params.get("server_id") or "").strip()
    model = str(params.get("model") or "").strip()
    if not server_id or not model:
        return False, "server_id and model are required"
    if not db.one("SELECT 1 FROM station_models WHERE server_id=? AND model=?",
                  [server_id, model]):
        return False, "no such model row"
    db.ex("DELETE FROM station_models WHERE server_id=? AND model=?",
          [server_id, model])
    return True, f"model row removed: {server_id} / {model}"


def action_station_route_set(params, run_ctx):
    """Upsert a route (id, server_id, model, pos, mode, limits). The failover
    order IS the pos sequence; limits are the manager's own counters."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    rid = str(params.get("id") or "").strip()
    server_id = str(params.get("server_id") or "").strip()
    model = str(params.get("model") or "").strip()
    if not rid or not server_id or not model:
        return False, "id, server_id and model are required"
    if not db.one("SELECT 1 FROM station_servers WHERE id=?", [server_id]):
        return False, f"unknown server '{server_id}' — station_add first"
    mode = str(params.get("mode") or "on").strip().lower()
    if mode not in core.ROUTE_MODES:
        return False, f"mode must be one of {core.ROUTE_MODES}"
    db.ex("INSERT INTO station_routes(id,server_id,model,pos,mode,max_per_hour,"
          "max_per_day,note) VALUES(?,?,?,?,?,?,?,?) "
          "ON CONFLICT(id) DO UPDATE SET server_id=excluded.server_id, "
          "model=excluded.model, pos=excluded.pos, mode=excluded.mode, "
          "max_per_hour=excluded.max_per_hour, max_per_day=excluded.max_per_day, "
          "note=excluded.note",
          [rid[:64], server_id, model[:120], _opt_int(params, "pos", 100), mode,
           _opt_int(params, "max_per_hour"), _opt_int(params, "max_per_day"),
           str(params.get("note") or "")[:200]])
    ctx.log("info", f"[diagnostics-station] route '{rid}' saved: {server_id} / "
                    f"{model} (pos {_opt_int(params, 'pos', 100)}, mode {mode})")
    return True, f"route '{rid}' saved: {server_id} / {model} ({mode})"


def _routes_sorted(core, db, sort):
    """Spec point 3 + 14: manual (pos), cost, reliability, speed, frequent, name."""
    day, _ = core.buckets()
    rows = []
    for r in core.routes_list(db):
        u = core.usage_of(db, r["id"], day)
        mr = r["model_row"] or {}
        rows.append({
            "id": r["id"], "server_id": r["server_id"], "model": r["model"],
            "pos": r["pos"], "mode": r["mode"], "note": r["note"],
            "max_per_hour": r["max_per_hour"], "max_per_day": r["max_per_day"],
            "status": r["last_status"], "latency_ms": r["last_latency_ms"],
            "kind": r["kind"], "category": r["category"],
            "calls_day": u["calls"], "ok_day": u["ok"], "errors_day": u["errors"],
            "avg_ms_day": int(u["latency_ms"] / u["ok"]) if u["ok"] else 0,
            "tokens_day": u["tokens"],
            "cost_day_usd": round(u["cost_mus"] / 1e6, 4),
            "cost_in_per_m": mr.get("cost_in_per_m", 0) or 0,
            "cost_out_per_m": mr.get("cost_out_per_m", 0) or 0,
            "reliability": round(u["ok"] / u["calls"], 3) if u["calls"] else None,
        })
    keys = {
        "manual": lambda x: (x["pos"], x["id"]),
        "name": lambda x: x["id"],
        "cost": lambda x: (x["cost_in_per_m"] + x["cost_out_per_m"], x["id"]),
        "speed": lambda x: (x["avg_ms_day"] or x["latency_ms"] or 10 ** 9, x["id"]),
        "reliability": lambda x: (-(x["reliability"] if x["reliability"] is not None
                                  else -1), x["id"]),
        "frequent": lambda x: (-x["calls_day"], x["id"]),
    }
    rows.sort(key=keys.get(sort, keys["manual"]))
    return rows


def action_station_routes_list(params, run_ctx):
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    sort = str(params.get("sort") or "manual").strip().lower()
    if sort not in core.SORTS:
        return False, f"sort must be one of {core.SORTS}"
    rows = _routes_sorted(core, db, sort)
    _store(run_ctx, "station_routes", {"routes": rows, "sort": sort,
                                       "pinned": db.kv("pinned_route", "")})
    return True, f"{len(rows)} route(s), sort={sort}, pinned={db.kv('pinned_route', '') or '—'}"


def action_station_route_pin(params, run_ctx):
    """Spec point 2: the quick switch — one call, every next LLM call goes
    through this route until station_route_unpin."""
    ctx = _ctx()
    db = _DB(ctx)
    rid = str(params.get("id") or params.get("route_id") or "").strip()
    if not rid:
        return False, "id (route id) required"
    row = db.one("SELECT * FROM station_routes WHERE id=?", [rid])
    if not row:
        return False, f"unknown route '{rid}'"
    db.kv_set("pinned_route", rid)
    ctx.log("info", f"[diagnostics-station] QUICK SWITCH: route '{rid}' pinned "
                    f"({row['server_id']} / {row['model']})")
    _emit("custom.station.route", {"event": "pinned", "route_id": rid})
    return True, f"pinned '{rid}' — {row['server_id']} / {row['model']} takes the next call"


def action_station_route_unpin(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    if not db.kv("pinned_route", ""):
        return True, "nothing pinned"
    db.kv_set("pinned_route", "")
    return True, "unpinned — bindings/rules/order decide again"


def action_station_prompt_set(params, run_ctx):
    """Upsert a system prompt (spec points 11 + 23). Bind it to a model
    (server+model), a server, or a NULL1 class — most specific wins."""
    ctx = _ctx()
    db = _DB(ctx)
    pid = str(params.get("id") or "").strip()
    body = str(params.get("body") or "").strip()
    title = str(params.get("title") or "").strip()
    if not pid or not body or not title:
        return False, "id, title and body are required"
    db.ex("INSERT INTO station_prompts(id,title,body,bind_class,bind_server,"
          "bind_model,enabled,created_at) VALUES(?,?,?,?,?,?,?,?) "
          "ON CONFLICT(id) DO UPDATE SET title=excluded.title, body=excluded.body, "
          "bind_class=excluded.bind_class, bind_server=excluded.bind_server, "
          "bind_model=excluded.bind_model, enabled=excluded.enabled",
          [pid[:64], title[:120], body[:8000],
           str(params.get("bind_class") or "").upper()[:8],
           str(params.get("bind_server") or "")[:64],
           str(params.get("bind_model") or "")[:120],
           0 if params.get("enabled") is not None
           and not _truthy(params.get("enabled")) else 1,
           datetime.now().strftime("%Y-%m-%dT%H:%M:%S")])
    return True, f"prompt '{pid}' saved ({len(body)} chars)"


def action_station_prompt_list(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    rows = db.q("SELECT id,title,bind_class,bind_server,bind_model,enabled,created_at "
                "FROM station_prompts ORDER BY id")
    _store(run_ctx, "station_prompts", {"prompts": rows,
                                        "mode": _cfg(ctx, "null1_prompt_mode", "manual")})
    return True, (f"{len(rows)} prompt(s), mode="
                  f"{_cfg(ctx, 'null1_prompt_mode', 'manual')}")


def action_station_prompt_remove(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    pid = str(params.get("id") or "").strip()
    if not pid:
        return False, "id required"
    if not db.one("SELECT 1 FROM station_prompts WHERE id=?", [pid]):
        return False, f"unknown prompt '{pid}'"
    db.ex("DELETE FROM station_prompts WHERE id=?", [pid])
    if db.kv("current_prompt_id", "") == pid:
        db.kv_set("current_prompt_id", "")
    return True, f"prompt '{pid}' removed"


def action_station_prompt_current(params, run_ctx):
    """Manual mode: which prompt rides EVERY call (empty = none)."""
    ctx = _ctx()
    db = _DB(ctx)
    pid = str(params.get("id") or "").strip()
    if pid and not db.one("SELECT 1 FROM station_prompts WHERE id=? AND enabled=1",
                          [pid]):
        return False, f"unknown or disabled prompt '{pid}'"
    db.kv_set("current_prompt_id", pid)
    return True, f"current prompt: {pid or '(none)'} (mode={_cfg(ctx, 'null1_prompt_mode', 'manual')})"


def action_station_bind_set(params, run_ctx):
    """The souls distribution (the owner's ask): bind an agent / a sigil
    (NULL1) / a class to a route. agent > sigil > class specificity."""
    ctx = _ctx()
    db = _DB(ctx)
    st = str(params.get("scope_type") or "").strip().lower()
    sv = str(params.get("scope_value") or "").strip()
    rid = str(params.get("route_id") or "").strip()
    if st not in ("agent", "sigil", "class"):
        return False, "scope_type must be agent | sigil | class"
    if not sv or not rid:
        return False, "scope_value and route_id are required"
    if not db.one("SELECT 1 FROM station_routes WHERE id=?", [rid]):
        return False, f"unknown route '{rid}'"
    if st == "class":
        sv = sv.lower()
    db.ex("INSERT INTO station_bindings(scope_type,scope_value,route_id,assigned_at,by) "
          "VALUES(?,?,?,?,?) ON CONFLICT(scope_type,scope_value) DO UPDATE SET "
          "route_id=excluded.route_id, assigned_at=excluded.assigned_at, by=excluded.by",
          [st, sv[:64], rid, datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "manual"])
    ctx.log("info", f"[diagnostics-station] binding: {st} '{sv}' -> route '{rid}'")
    return True, f"bound {st} '{sv}' -> route '{rid}'"


def action_station_bind_remove(params, run_ctx):
    ctx = _ctx()
    db = _DB(ctx)
    st = str(params.get("scope_type") or "").strip().lower()
    sv = str(params.get("scope_value") or "").strip()
    if st not in ("agent", "sigil", "class") or not sv:
        return False, "scope_type (agent|sigil|class) and scope_value are required"
    if st == "class":
        sv = sv.lower()
    if not db.one("SELECT 1 FROM station_bindings WHERE scope_type=? AND scope_value=?",
                  [st, sv]):
        return False, "no such binding"
    db.ex("DELETE FROM station_bindings WHERE scope_type=? AND scope_value=?", [st, sv])
    return True, f"binding removed: {st} '{sv}'"


def action_station_null1_map(params, run_ctx):
    """The souls map: identities learned from temple + bindings + the auto
    assign mode. The Manager never issues NULL1s — temple does."""
    ctx = _ctx()
    db = _DB(ctx)
    identities = db.q("SELECT * FROM station_identities ORDER BY updated_at DESC LIMIT 100")
    bindings = db.q("SELECT * FROM station_bindings ORDER BY scope_type, scope_value")
    out = {"assign_mode": _cfg(ctx, "null1_assign_mode", "manual"),
           "identities": identities, "bindings": bindings}
    _store(run_ctx, "null1_map", out)
    return True, (f"{len(identities)} identity(ies), {len(bindings)} binding(s), "
                  f"assign mode {_cfg(ctx, 'null1_assign_mode', 'manual')}")


def _resolve_target(ctx, db, ref):
    """'route_id' | 'server_id|model' | 'server_id' -> (server, model, kind, route_id)."""
    ref = str(ref or "").strip()
    if not ref:
        return None
    row = db.one("SELECT * FROM station_routes WHERE id=?", [ref])
    if row:
        server = db.one("SELECT * FROM station_servers WHERE id=?", [row["server_id"]])
        if server:
            return server, row["model"], server["kind"] or "openai", row["id"]
    if "|" in ref:
        sid, model = ref.split("|", 1)
        server = db.one("SELECT * FROM station_servers WHERE id=?", [sid.strip()])
        if server and model.strip():
            return server, model.strip(), server["kind"] or "openai", None
    server = db.one("SELECT * FROM station_servers WHERE id=?", [ref])
    if server and server["model"]:
        return server, server["model"], server["kind"] or "openai", None
    return None


def action_station_ab_test(params, run_ctx):
    """Spec point 24: one prompt into TWO routes, both answers side by side
    with latency and the estimated cost."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        return False, "prompt required"
    a = _resolve_target(ctx, db, params.get("a"))
    b = _resolve_target(ctx, db, params.get("b"))
    if not a or not b:
        return False, ("a and b are targets: route_id, 'server_id|model' "
                       "or server_id (its default model)")
    system = str(params.get("system") or "")
    timeout = _opt_int(params, "timeout", 45) or 45
    results = {}
    for label, target in (("a", a), ("b", b)):
        server, model, kind, route_id = target
        res = core.llm_call(ctx, server, model, kind, system, prompt, timeout)
        results[label] = {"target": f"{server['id']}|{model}", "ok": res["ok"],
                          "ms": res["ms"], "status": res["status"],
                          "error": res["error"] or None,
                          "tokens_est": res["tokens"],
                          "text": res["text"][:4000]}
        if route_id:
            mr = db.one("SELECT * FROM station_models WHERE server_id=? AND model=?",
                        [server["id"], model])
            cost = core.estimate_cost(mr, len(prompt) // 4, len(res["text"]) // 4)
            if res["ok"]:
                core.record_success(db, {"route_id": route_id}, res["ms"],
                                    res["tokens"], cost)
            else:
                core.bump(db, route_id, errors=1)
    _emit("custom.station.ab", {"a": results["a"]["target"],
                                "b": results["b"]["target"],
                                "a_ok": results["a"]["ok"],
                                "b_ok": results["b"]["ok"]})
    verdict = ("both answered" if results["a"]["ok"] and results["b"]["ok"]
               else ("only A answered" if results["a"]["ok"]
                     else ("only B answered" if results["b"]["ok"]
                           else "both failed")))
    _store(run_ctx, "station_ab", results)
    return True, (f"A/B done — {verdict}; A {results['a']['ms']} ms, "
                  f"B {results['b']['ms']} ms (answers in vars.station_ab)")


def action_station_chain(params, run_ctx):
    """Spec point 13: a multi-model chain — up to 5 models in sequence, each
    step sees the previous answer via {prev} in its prompt."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    steps = params.get("steps")
    if not isinstance(steps, list) or not steps:
        return False, "steps required (a list of {server_id, model, prompt})"
    steps = steps[:core.MAX_CHAIN_STEPS]
    outputs, prev = [], ""
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            return False, f"step {i} must be an object"
        target = _resolve_target(ctx, db,
                                 f"{step.get('server_id')}|{step.get('model')}"
                                 if step.get("model") else step.get("server_id"))
        if not target:
            return False, f"step {i}: unknown target (server_id|model)"
        server, model, kind, route_id = target
        prompt = str(step.get("prompt") or "").replace("{prev}", prev[:4000])
        if not prompt:
            return False, f"step {i}: prompt required ({'{prev}'} may embed the previous answer)"
        res = core.llm_call(ctx, server, model, kind,
                            str(step.get("system") or ""), prompt,
                            _opt_int(step, "timeout", 45) or 45)
        if route_id:
            if res["ok"]:
                core.record_routed(db, {"route_id": route_id})
                core.record_success(db, {"route_id": route_id}, res["ms"],
                                    res["tokens"],
                                    core.estimate_cost(db.one(
                                        "SELECT * FROM station_models WHERE "
                                        "server_id=? AND model=?",
                                        [server["id"], model]),
                                        len(prompt) // 4, len(res["text"]) // 4))
            else:
                core.bump(db, route_id, errors=1)
        outputs.append({"step": i, "target": f"{server['id']}|{model}",
                        "ok": res["ok"], "ms": res["ms"],
                        "error": res["error"] or None,
                        "text": res["text"][:4000]})
        prev = res["text"] if res["ok"] else prev
        if not res["ok"] and not params.get("continue_on_error"):
            break
    done = sum(1 for o in outputs if o["ok"])
    _store(run_ctx, "station_chain", {"steps": outputs})
    return True, f"chain: {done}/{len(outputs)} step(s) answered (details in vars.station_chain)"


def action_station_usage_report(params, run_ctx):
    """Spec points 4 + 6 + 14: calls, real latency, tokens and the estimated
    cost per route (today / this hour / the last 7 days)."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    span = str(params.get("span") or "day").strip().lower()
    if span not in ("day", "hour", "week"):
        return False, "span must be day | hour | week"
    day, hour = core.buckets()
    if span == "hour":
        pattern, label = hour, "this hour"
    elif span == "week":
        pattern, label = None, "last 7 days"
    else:
        pattern, label = day, "today"
    out = []
    for r in core.routes_list(db):
        if pattern:
            rows = [core.usage_of(db, r["id"], pattern)]
        else:
            rows = db.q("SELECT * FROM station_usage WHERE route_id=? AND "
                        "length(bucket)=10 AND bucket>=date('now','localtime','-6 days')",
                        [r["id"]])
        agg = {k: sum(x[k] for x in rows) for k in
               ("calls", "ok", "errors", "latency_ms", "tokens", "cost_mus")}
        out.append({"route_id": r["id"], "server_id": r["server_id"],
                    "model": r["model"], "span": label, **agg,
                    "avg_ms": int(agg["latency_ms"] / agg["ok"]) if agg["ok"] else 0,
                    "cost_usd": round(agg["cost_mus"] / 1e6, 4)})
    out.sort(key=lambda x: -x["calls"])
    _store(run_ctx, "station_usage", {"routes": out, "span": label})
    total = sum(x["calls"] for x in out)
    cost = round(sum(x["cost_mus"] for x in out) / 1e6, 4)
    return True, f"usage {label}: {total} routed call(s), ~${cost} — details in vars.station_usage"


def action_station_check_versions(params, run_ctx):
    """Spec point 22: list each server's live models and compare with the
    pinned version / the routes. A renamed model is the classic silent break."""
    ctx = _ctx()
    core = _core()
    db = _DB(ctx)
    findings = []
    for s in db.q("SELECT * FROM station_servers WHERE enabled=1"):
        key = ""
        ref = s["api_key_ref"] or ""
        if ref.startswith("secret:"):
            try:
                key = ctx.secret(ref.split(":", 1)[1]) or ""
            except Exception:  # noqa: BLE001
                key = ""
        t0 = time.monotonic()
        res = ctx.http("GET", s["base_url"].rstrip("/") + "/models",
                       headers={"Authorization": f"Bearer {key}"} if key else {},
                       timeout=_num(_cfg(ctx, "default_timeout_sec", 10), 10))
        ms = int((time.monotonic() - t0) * 1000)
        if not res.get("ok"):
            findings.append({"server_id": s["id"], "level": "warn",
                             "msg": f"/models unreachable ({res.get('error') or res.get('status')}) in {ms} ms"})
            continue
        try:
            data = json.loads(res.get("text") or "{}")
            ids = {str(m.get("id") or "") for m in
                   (data.get("data") or data.get("models") or []) if isinstance(m, dict)}
        except ValueError:
            ids = set()
        for route in db.q("SELECT * FROM station_routes WHERE server_id=?", [s["id"]]):
            if ids and route["model"] not in ids:
                findings.append({"server_id": s["id"], "level": "error",
                                 "msg": f"route '{route['id']}': model "
                                        f"'{route['model']}' is NOT in the live /models list"})
        for mr in db.q("SELECT * FROM station_models WHERE server_id=? AND "
                       "pinned_model<>''", [s["id"]]):
            if ids and mr["pinned_model"] not in ids:
                findings.append({"server_id": s["id"], "level": "error",
                                 "msg": f"model '{mr['model']}': pinned version "
                                        f"'{mr['pinned_model']}' disappeared — it was renamed upstream"})
    for f in findings:
        if f["level"] == "error":
            ctx.log("warn", f"[diagnostics-station] VERSION WATCH: {f['msg']}")
    _emit("custom.station.route", {"event": "version_check", "findings": len(findings)})
    _store(run_ctx, "station_versions", {"findings": findings})
    return True, (f"version check done: {len(findings)} finding(s) "
                  "(details in vars.station_versions)" if findings
                  else "version check done: everything pinned is live")


def action_station_soul_next(params, run_ctx):
    """The NEXT button: what happens when a NEW NULL1 soul is issued. The
    Manager never invents identifiers — temple is the single issuer."""
    ctx = _ctx()
    db = _DB(ctx)
    identities = db.one("SELECT COUNT(*) c FROM station_identities")["c"]
    mode = _cfg(ctx, "null1_assign_mode", "manual")
    out = {
        "issuer": "temple (temple_sigil_issue) — the single NULL1 issuer",
        "next_step": ("call temple_sigil_issue (Action Tree / panel); "
                      "custom.temple.sigil arrives, the Manager learns the "
                      "identity and, with null1_assign_mode != manual, "
                      "binds the new soul to a route automatically"
                      if mode != "manual" else
                      "call temple_sigil_issue, then station_bind_set to "
                      "attach the new soul to a route (assign mode is manual)"),
        "identities_known": identities,
        "assign_mode": mode,
        "unbound": max(0, identities - db.one(
            "SELECT COUNT(*) c FROM station_bindings WHERE scope_type='sigil'")["c"]),
    }
    _store(run_ctx, "soul_next", out)
    return True, (f"NEXT soul: issue it with temple_sigil_issue; the Manager "
                  f"learns it from custom.temple.sigil ({identities} known, "
                  f"assign mode: {mode})")


def action_station_deck_info(params, run_ctx):
    """How to raise the deck (the loopback sidecar with the quick-switch UI)."""
    ctx = _ctx()
    data_dir = str(ctx.data_path())
    out = {
        "command": (f"python3 {Path(__file__).resolve().parent / 'station_deck.py'} "
                    f"serve --data-dir {data_dir} --port 8761 --token <secret>"),
        "url": "http://127.0.0.1:8761/",
        "security": "binds 127.0.0.1 only; set --token (or TARELGO_DECK_TOKEN) "
                    "to require the bearer header; secrets never leave the DB",
    }
    _store(run_ctx, "deck_info", out)
    return True, ("deck sidecar: " + out["command"])

