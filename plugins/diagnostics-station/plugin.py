# Copyright (c) 2026 TarelGo. License: MIT.

"""diagnostics-station — Station / Radar (v1.0.0, Plugin API >= 1.2).

An address book of LLM providers and persistent connections in the style of
a server-browser (CS): a permanent list, statuses, ping, sorting, categories,
smart buttons. Not just another dashboard — a working observation station.

Extends net-doctor (llm_ping / net_probe ideas) and tarelgo-logs without
touching diagnostics-dashboard.

Design notes
------------
- Storage: a private SQLite DB in the plugin data dir (fs: true), tables
  station_servers + station_history + kv. JSON export/import WITHOUT secrets.
- Secrets: a record stores ONLY api_key_ref (e.g. "secret:openrouter_main");
  the value is resolved through ctx.secret() at ping time and never logged.
- Ping is deliberately economical (the spec's core):
    * per-endpoint min_interval_sec (default 60) — a re-ping inside the
      window is refused with next_allowed_at;
    * per-endpoint max_per_day (default 200) — a daily fuse;
    * ping result cache TTL (default 300 s) — fresh pings come from cache;
    * 429 -> respect Retry-After + exponential next_allowed_at;
    * 401/403 -> auth_failed, no hammering;
    * STOP-CRANK station_stop / station_resume kills the queue;
    * auto-ping is NOT built in: schedule station_ping_all via patrol trees.
- ping_all / ping_selected move in batches (default 3 servers per call)
  so a single action never approaches the kernel action watchdog; the
  result says how many servers remain.
"""
import json
import sqlite3
import time
from datetime import datetime

CTX = None  # captured in on_load (the net-doctor pattern)

STATUSES = ("ok", "degraded", "down", "auth_failed", "rate_limited", "unknown")
CATEGORIES = ("free", "paid", "self-hosted", "ru", "cn", "global", "custom")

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


def on_load(ctx):
    global CTX
    CTX = ctx
    db = _DB(ctx)
    n = db.one("SELECT COUNT(*) c FROM station_servers")["c"]
    ctx.log("info", f"[diagnostics-station] loaded — address book holds {n} server(s), "
                    "stop-crank " + ("ENGAGED" if db.kv("stopped") == "1" else "released"))


def on_unload(ctx):
    ctx.log("info", "[diagnostics-station] unloaded — the address book keeps its state")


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
    return {"ok": True, "id": row["id"], "status": status, "http_code": code,
            "latency_ms": latency_ms, "error": err or None, "pinged_at": ts,
            "cached": False, "next_allowed_at": next_allowed}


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
    cols = ("id,label,provider,base_url,model,category,tags,api_key_ref,enabled,"
            "min_interval_sec,max_per_day,timeout_sec")
    db.ex(f"INSERT INTO station_servers({cols}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
          [rec["id"], label, rec.get("provider", ""), rec["base_url"],
           rec.get("model", ""), rec.get("category", "custom"),
           rec.get("tags", "[]"), rec.get("api_key_ref", ""),
           rec.get("enabled", 1), rec.get("min_interval_sec", 0),
           rec.get("max_per_day", 0), rec.get("timeout_sec", 0)])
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
    return True, f"removed {sid}"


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
            "base_url": r["base_url"], "model": r["model"],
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
        if db.one("SELECT 1 FROM station_servers WHERE id=?", [sid]):
            db.ex("UPDATE station_servers SET label=?,provider=?,base_url=?,model=?,"
                  "category=?,tags=?,api_key_ref=?,enabled=?,min_interval_sec=?,"
                  "max_per_day=?,timeout_sec=? WHERE id=?",
                  [s.get("label") or sid, s.get("provider", ""), s["base_url"],
                   s.get("model", ""), s.get("category", "custom"),
                   json.dumps(s.get("tags", [])), s.get("api_key_ref", ""),
                   1 if s.get("enabled", True) else 0, _num(pol.get("min_interval_sec"), 60),
                   _num(pol.get("max_per_day"), 200), _num(pol.get("timeout_sec"), 10), sid])
            updated += 1
        else:
            db.ex("INSERT INTO station_servers(id,label,provider,base_url,model,category,"
                  "tags,api_key_ref,enabled,min_interval_sec,max_per_day,timeout_sec) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  [sid, s.get("label") or sid, s.get("provider", ""), s["base_url"],
                   s.get("model", ""), s.get("category", "custom"),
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
