# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — sigil-directory v1.0 (Plugin API 2.0, opt-in).

NULL1 Directory — the white pages of the sigil ecosystem. Temple 3.1 issues
ONE NULL1 identifier per entity (AIA -> PRM, AIKI -> HNT, NEURO -> ADV,
others -> sigil_class_default); this plugin builds the entity CATALOG around
that identity layer — passively, from the event bus, with ZERO extra calls
on the hot path:

  custom.temple.sigil    the identity event: sigil <-> agent_id <-> class
  custom.temple.store    a fragment was written: last_seen + stores counter
  custom.temple.import   a snapshot was restored: last_seen touch
  custom.temple.denied   a write was refused (cross-agent lock, foreign
                         NULL1 declaration): denials counter

The directory OBSERVES and never decides. It does not issue NULL1s (Temple
owns the sigils table and its uniqueness), does not block anything, asks no
questions. If the entry does not exist yet, a store/denial signal is counted
under agent_id when possible and backfilled when the identity event arrives.

NAMING (the NULL1 convention, same as Temple): inside the code/API/DB the
field is `sigil` and the VALUE is always NULL1-...; everything a human sees
(panel, action descriptions, errors, reports) says NULL1. Action names keep
the stable sigil_* family (sigil_dir_*); the panel and docs speak NULL1.

Storage: one SQLite file (directory.db) in the plugin's fs-jailed data dir,
bounded by max_entries (oldest quiet entries evicted first — entries with
signals outlive idle ones). Fail-open: a broken directory never breaks the
emitter or the bus.
"""
import json
import sqlite3
import threading
import time

CTX = None
_DB = None
_LOCK = threading.Lock()

_EVENTS_SUBSCRIBED = (
    "custom.temple.sigil", "custom.temple.store",
    "custom.temple.import", "custom.temple.denied",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    sigil      TEXT PRIMARY KEY,   -- 'NULL1-K7M2Q-...' (the value, always)
    agent_id   TEXT NOT NULL,
    class      TEXT DEFAULT '',
    first_seen TEXT,
    last_seen  TEXT,
    stores     INTEGER DEFAULT 0,
    denials    INTEGER DEFAULT 0,
    imports    INTEGER DEFAULT 0,
    active     INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_dir_agent ON catalog(agent_id);
CREATE INDEX IF NOT EXISTS idx_dir_seen  ON catalog(last_seen);
"""


# ------------------------------------------------------------------ helpers

def _cfg(key, default=""):
    try:
        v = CTX.config(key)
        return default if v is None or v == "" else v
    except Exception:
        return default


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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


def _max_entries():
    try:
        return max(10, min(100000, int(float(_cfg("max_entries", "5000")))))
    except (TypeError, ValueError):
        return 5000


def _evict():
    """Bound the catalog: quiet entries (no signals, active) go first,
    then the oldest by last_seen. The NULL1 uniqueness lives in Temple —
    evicting an observer row forgets nothing."""
    cap = _max_entries()
    n = _q("SELECT COUNT(*) c FROM catalog", (), "one")["c"]
    if n <= cap:
        return
    _exec("DELETE FROM catalog WHERE rowid IN "
          "(SELECT rowid FROM catalog WHERE stores=0 AND denials=0 "
          "AND imports=0 AND active=1 ORDER BY last_seen ASC LIMIT ?)",
          (n - cap,))
    n = _q("SELECT COUNT(*) c FROM catalog", (), "one")["c"]
    if n > cap:
        _exec("DELETE FROM catalog WHERE rowid IN "
              "(SELECT rowid FROM catalog WHERE active=1 "
              "ORDER BY last_seen ASC LIMIT ?)", (n - cap,))


def _row_by_sigil(sigil):
    return _q("SELECT * FROM catalog WHERE sigil=?",
              (str(sigil or "").strip().upper(),), "one")


def _row_by_agent(agent_id):
    return _q("SELECT * FROM catalog WHERE agent_id=? AND active=1 "
              "ORDER BY last_seen DESC LIMIT 1", (str(agent_id or ""),), "one")


def _bump(sigil, column, reason=""):
    """Count one signal for a sigil row; an unknown sigil is NOT invented —
    the catalog only records entities Temple already identified."""
    if not sigil:
        return
    try:
        _exec("UPDATE catalog SET %s=%s+1, last_seen=? WHERE sigil=?"
              % (column, column), (_now(), str(sigil).strip().upper()))
    except Exception:
        pass
    if reason and column == "denials":
        try:
            CTX.log("warn", "NULL1 directory: denial counted for %s (%s)"
                    % (str(sigil).strip().upper(), str(reason)[:120]))
        except Exception:
            pass


# ----------------------------------------------------------- event handling

def _handle_sigil(data):
    """custom.temple.sigil — the identity event (issue is idempotent in
    Temple, so this upsert is idempotent too)."""
    sigil = str(data.get("sigil") or "").strip().upper()
    agent_id = str(data.get("agent_id") or "").strip()
    if not sigil or not agent_id:
        return
    cls = str(data.get("class") or "").strip().upper()
    known = _row_by_sigil(sigil)
    if known:
        _exec("UPDATE catalog SET agent_id=?, class=?, active=1 WHERE sigil=?",
              (agent_id, cls or known["class"], sigil))
        return
    _exec("INSERT OR IGNORE INTO catalog (sigil, agent_id, class, first_seen,"
          " last_seen, active) VALUES (?,?,?,?,?,1)",
          (sigil, agent_id, cls, _now(), _now()))
    _evict()


def _handle_store(data):
    _bump(data.get("sigil"), "stores")


def _handle_import(data):
    sigil = str(data.get("sigil") or "").strip().upper()
    if sigil:
        _bump(sigil, "imports")


def _handle_denied(data):
    sigil = data.get("sigil")
    reason = str(data.get("reason") or data.get("error") or "denied")
    if sigil:
        _bump(sigil, "denials", reason)
        return
    # pre-sigil denial (cross-agent lock before any identity): count on the
    # agent's row when the catalog already knows it
    row = _row_by_agent(data.get("agent_id"))
    if row:
        _bump(row["sigil"], "denials", reason)


_HANDLERS = {
    "custom.temple.sigil": _handle_sigil,
    "custom.temple.store": _handle_store,
    "custom.temple.import": _handle_import,
    "custom.temple.denied": _handle_denied,
}


def _observe(envelope):
    """The one bus handler: observe, count, never raise, never decide."""
    if not _ready():
        return
    try:
        event = str(envelope.get("event") or "")
        fn = _HANDLERS.get(event)
        if fn:
            fn(envelope.get("data") or {})
    except Exception:
        pass  # the observer stays silent — the bus and emitter must not notice it


# ---------------------------------------------------------------- actions

def action_sigil_dir_list(params, run_ctx):
    """sigil_dir_list: list the NULL1 catalog entries — class/q filters,
    sorted by last activity. Humans read NULL1."""
    try:
        if not _ready():
            return False, "sigil-directory is not loaded (on_load did not run)"
        p = params or {}
        sql = "SELECT * FROM catalog WHERE active=1"
        args = []
        cls = str(p.get("class") or "").strip().upper()
        if cls:
            sql += " AND class=?"
            args.append(cls)
        needle = str(p.get("q") or "").strip()
        if needle:
            sql += " AND (agent_id LIKE ? OR sigil LIKE ?)"
            args.extend(["%%%s%%" % needle, "%%%s%%" % needle])
        try:
            limit = max(1, min(500, int(float(p.get("limit") or 50))))
        except (TypeError, ValueError):
            limit = 50
        sql += " ORDER BY last_seen DESC LIMIT ?"
        args.append(limit)
        rows = _q(sql, tuple(args), "all") or []
        return True, json.dumps({
            "count": len(rows), "entries": rows,
            "note": "sigil = the NULL1 value; issued by temple, cataloged here",
        }, ensure_ascii=False)
    except Exception as e:
        return False, "sigil_dir_list failed: %s" % e


def action_sigil_dir_show(params, run_ctx):
    """sigil_dir_show: one catalog entry — by NULL1 or by agent_id."""
    try:
        if not _ready():
            return False, "sigil-directory is not loaded (on_load did not run)"
        p = params or {}
        sigil = str(p.get("sigil") or "").strip()
        row = _row_by_sigil(sigil) if sigil else None
        if row is None and p.get("agent_id"):
            row = _row_by_agent(p.get("agent_id"))
        if row is None:
            return False, ("unknown NULL1: %s — this node's catalog has "
                           "never seen that entry (the catalog is passive: "
                           "an entity gets here via temple events)"
                           % (sigil or str(p.get("agent_id") or ""),))
        return True, json.dumps(row, ensure_ascii=False)
    except Exception as e:
        return False, "sigil_dir_show failed: %s" % e


def action_sigil_dir_stats(params, run_ctx):
    """sigil_dir_stats: catalog health — how many NULL1s, by class,
    store/denial signals, cap bounds."""
    try:
        if not _ready():
            return False, "sigil-directory is not loaded (on_load did not run)"
        total = _q("SELECT COUNT(*) c FROM catalog WHERE active=1",
                   (), "one")["c"]
        hidden = _q("SELECT COUNT(*) c FROM catalog WHERE active=0",
                    (), "one")["c"]
        by_class = {}
        for r in _q("SELECT class, COUNT(*) c FROM catalog WHERE active=1"
                    " GROUP BY class", (), "all") or []:
            by_class[r["class"] or "?"] = r["c"]
        sums = _q("SELECT COALESCE(SUM(stores),0) s, COALESCE(SUM(denials),0) d,"
                  " COALESCE(SUM(imports),0) i FROM catalog", (), "one")
        return True, json.dumps({
            "entities": total, "hidden": hidden, "by_class": by_class,
            "stores": sums["s"], "denials": sums["d"], "imports": sums["i"],
            "max_entries": _max_entries(),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "sigil_dir_stats failed: %s" % e


def action_sigil_dir_forget(params, run_ctx):
    """sigil_dir_forget: hide a catalog entry (double confirmation).
    Temple issues the NULL1 and stays the source of uniqueness — here
    the entry merely stops appearing in the list."""
    try:
        if not _ready():
            return False, "sigil-directory is not loaded (on_load did not run)"
        p = params or {}
        if str(p.get("confirm") or "").strip().upper() != "FORGET":
            return False, ("double confirmation required: confirm='FORGET' "
                           "— without it the catalog hides nothing")
        sigil = str(p.get("sigil") or "").strip().upper()
        if not _row_by_sigil(sigil):
            return False, "unknown NULL1: %s" % (sigil or "(empty)")
        _exec("UPDATE catalog SET active=0 WHERE sigil=?", (sigil,))
        return True, ("NULL1 %s hidden from the catalog (status hidden; "
                      "temple events may return it to the list)" % sigil)
    except Exception as e:
        return False, "sigil_dir_forget failed: %s" % e


def action_sigil_dir_export(params, run_ctx):
    """sigil_dir_export: JSON snapshot of the catalog (key sigil, value
    NULL1-...; hidden entries are not exported) — file in fs-jailed
    exports/."""
    try:
        if not _ready():
            return False, "sigil-directory is not loaded (on_load did not run)"
        rows = _q("SELECT * FROM catalog WHERE active=1 ORDER BY last_seen DESC",
                  (), "all") or []
        stamp = _now().replace(":", "").replace("-", "")
        fname = "exports/catalog-%s.json" % stamp
        path = CTX.data_path(fname)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "version": 1, "exported_at": _now(), "count": len(rows),
            "entries": rows,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        return True, "exported NULL1 entries: %d → %s" % (len(rows), fname)
    except Exception as e:
        return False, "sigil_dir_export failed: %s" % e


# -------------------------------------------------------------- lifecycle

def on_load(ctx):
    global CTX, _DB
    CTX = ctx
    try:
        _DB = sqlite3.connect(ctx.data_path("directory.db"),
                              check_same_thread=False, timeout=10)
        _DB.row_factory = sqlite3.Row
        _DB.executescript(_SCHEMA)
    except Exception as e:
        _DB = None
        ctx.log("error", "sigil-directory cannot open directory.db: %s" % e)
        return
    subscribed = 0
    for name in _EVENTS_SUBSCRIBED:
        try:
            if ctx.on_event(name, _observe):
                subscribed += 1
        except Exception:
            pass
    ctx.log("info", "NULL1 Directory active — passive catalog of NULL1 "
                    "entities (%d temple events, cap %d entries, "
                    "fail-open observer)" % (subscribed, _max_entries()))


def on_unload(ctx):
    global CTX, _DB
    CTX = None
    _DB = None
    ctx.log("info", "sigil-directory unloaded — the catalog file stays")
