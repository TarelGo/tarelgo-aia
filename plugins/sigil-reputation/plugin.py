# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — sigil-reputation v1.0 (Plugin API 2.0, opt-in).

NULL1 Reputation — the trust ledger of the sigil ecosystem. Temple 3.1
stamps every memory movement with the writer's NULL1 and refuses a foreign
declaration (anti-spoofing); this plugin turns those bus events into a
per-NULL1 reputation ledger — passively, with ZERO extra calls:

  GOOD signals (+good):  custom.temple.store, custom.temple.export
  BAD signals (+bad):    custom.temple.quarantine, custom.temple.leak,
                         custom.temple.denied (foreign NULL1 declaration,
                         cross-agent refusals)
  IDENTITY:              custom.temple.sigil (upsert, verdict reset to the
                         computed value)

Verdicts (recomputed after every signal, thresholds in config):
  clean    — the default: signals exist but nothing alarming
  watch    — bad >= watch_after_bad (default 1): something was refused
  flagged  — bad >= flag_after_bad (default 3): a repeat offender — the
             panel and patrol trees surface it, nothing is blocked here
  trusted  — bad == 0 AND good >= trust_after_good (default 100): a long
             clean record

The plugin OBSERVES and never decides: it does not block calls, does not
mute agents, does not issue or revoke NULL1s (Temple owns the sigils table).
It gives the human (and patrol trees) ONE honest answer: which NULL1s behave,
which are worth a look. Decay (sigil_rep_decay) halves the counters for
patrol runs so an old sin fades but never vanishes silently.

NAMING (the NULL1 convention, same as Temple): the code/API/DB field is
`sigil`, the VALUE is always NULL1-..., everything human-visible says NULL1;
action names stay in the stable sigil_* family (sigil_rep_*).

Storage: one SQLite file (reputation.db) in the fs-jailed data dir, bounded
by max_entries. Fail-open: a broken ledger never breaks the emitter or the
bus.
"""
import json
import sqlite3
import threading
import time

CTX = None
_DB = None
_LOCK = threading.Lock()

_EVENTS_SUBSCRIBED = (
    "custom.temple.sigil", "custom.temple.store", "custom.temple.export",
    "custom.temple.quarantine", "custom.temple.leak", "custom.temple.denied",
)

_GOOD_EVENTS = ("custom.temple.store", "custom.temple.export")
_BAD_EVENTS = ("custom.temple.quarantine", "custom.temple.leak",
               "custom.temple.denied")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    sigil           TEXT PRIMARY KEY,   -- 'NULL1-K7M2Q-...' (the value)
    agent_id        TEXT NOT NULL,
    good            INTEGER DEFAULT 0,
    bad             INTEGER DEFAULT 0,
    verdict         TEXT DEFAULT 'clean',
    first_seen      TEXT,
    last_signal     TEXT,
    last_bad_reason TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_rep_agent   ON ledger(agent_id);
CREATE INDEX IF NOT EXISTS idx_rep_verdict ON ledger(verdict);
"""

VERDICTS = ("clean", "watch", "flagged", "trusted")


# ------------------------------------------------------------------ helpers

def _cfg(key, default=""):
    try:
        v = CTX.config(key)
        return default if v is None or v == "" else v
    except Exception:
        return default


def _int_cfg(key, default):
    try:
        return max(1, int(float(_cfg(key, str(default)))))
    except (TypeError, ValueError):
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


def _verdict_for(good, bad):
    if bad >= _int_cfg("flag_after_bad", 3):
        return "flagged"
    if bad >= _int_cfg("watch_after_bad", 1):
        return "watch"
    if bad == 0 and good >= _int_cfg("trust_after_good", 100):
        return "trusted"
    return "clean"


def _row_by_sigil(sigil):
    return _q("SELECT * FROM ledger WHERE sigil=?",
              (str(sigil or "").strip().upper(),), "one")


def _row_by_agent(agent_id):
    return _q("SELECT * FROM ledger WHERE agent_id=? ORDER BY last_signal"
              " DESC LIMIT 1", (str(agent_id or ""),), "one")


def _upsert_signal(sigil, agent_id, *, good=0, bad=0, reason=""):
    """One signal on one NULL1. The identity row is created by the
    custom.temple.sigil event; a signal for an unknown NULL1 is stored
    under agent_id when possible (backfilled when identity arrives)."""
    if not sigil:
        row = _row_by_agent(agent_id)
        sigil = row["sigil"] if row else ""
    sigil = str(sigil).strip().upper()
    if not sigil:
        return
    row = _row_by_sigil(sigil)
    now = _now()
    if row is None:
        _exec("INSERT INTO ledger (sigil, agent_id, good, bad, verdict,"
              " first_seen, last_signal, last_bad_reason)"
              " VALUES (?,?,?,?,?,?,?,?)",
              (sigil, str(agent_id or ""), max(0, good), max(0, bad),
               "clean", now, now, str(reason or "")[:200]))
        row = _row_by_sigil(sigil)
    else:
        _exec("UPDATE ledger SET good=good+?, bad=bad+?, last_signal=?,"
              " last_bad_reason=CASE WHEN ?<>'' THEN ? ELSE last_bad_reason"
              " END, agent_id=CASE WHEN ?<>'' THEN ? ELSE agent_id END"
              " WHERE sigil=?",
              (max(0, good), max(0, bad), now,
               str(reason or ""), str(reason or "")[:200],
               str(agent_id or ""), str(agent_id or ""), sigil))
    verdict = _verdict_for(row["good"] + max(0, good),
                           row["bad"] + max(0, bad))
    if verdict != row["verdict"]:
        _exec("UPDATE ledger SET verdict=? WHERE sigil=?", (verdict, sigil))
        if verdict in ("watch", "flagged"):
            try:
                CTX.log("warn", "NULL1 reputation: %s -> %s (%s)"
                        % (sigil, verdict,
                           str(reason or row["last_bad_reason"])[:120]))
            except Exception:
                pass
    _evict()


def _evict():
    """Bound the ledger: clean rows with no signals evicted first, then the
    oldest by last_signal. The NULL1 uniqueness lives in Temple."""
    try:
        cap = _int_cfg("max_entries", 5000)
    except Exception:
        cap = 5000
    n = _q("SELECT COUNT(*) c FROM ledger", (), "one")["c"]
    if n <= cap:
        return
    _exec("DELETE FROM ledger WHERE rowid IN "
          "(SELECT rowid FROM ledger WHERE good=0 AND bad=0 "
          "ORDER BY first_seen ASC LIMIT ?)", (n - cap,))
    n = _q("SELECT COUNT(*) c FROM ledger", (), "one")["c"]
    if n > cap:
        _exec("DELETE FROM ledger WHERE rowid IN "
              "(SELECT rowid FROM ledger WHERE verdict IN "
              "('clean','watch') ORDER BY last_signal ASC LIMIT ?)",
              (n - cap,))


# ----------------------------------------------------------- event handling

def _handle_sigil(data):
    """custom.temple.sigil — identity upsert (idempotent, like Temple)."""
    sigil = str(data.get("sigil") or "").strip().upper()
    agent_id = str(data.get("agent_id") or "").strip()
    if not sigil or not agent_id:
        return
    if _row_by_sigil(sigil) is None:
        _exec("INSERT OR IGNORE INTO ledger (sigil, agent_id, first_seen,"
              " last_signal) VALUES (?,?,?,?)", (sigil, agent_id, _now(),
                                                 _now()))
        _evict()
    else:
        _exec("UPDATE ledger SET agent_id=? WHERE sigil=?", (agent_id, sigil))


def _handle_good(data):
    _upsert_signal(data.get("sigil"), data.get("agent_id"), good=1)


def _handle_bad(data):
    reason = str(data.get("reason") or data.get("error") or "bad signal")
    _upsert_signal(data.get("sigil"), data.get("agent_id"), bad=1,
                   reason=reason)


_HANDLERS = {
    "custom.temple.sigil": _handle_sigil,
    "custom.temple.store": _handle_good,
    "custom.temple.export": _handle_good,
    "custom.temple.quarantine": _handle_bad,
    "custom.temple.leak": _handle_bad,
    "custom.temple.denied": _handle_bad,
}


def _observe(envelope):
    """The one bus handler: observe, count, never raise, never decide."""
    if not _ready():
        return
    try:
        fn = _HANDLERS.get(str(envelope.get("event") or ""))
        if fn:
            fn(envelope.get("data") or {})
    except Exception:
        pass  # the observer stays silent — the bus and emitter must not notice it


# ---------------------------------------------------------------- actions

def action_sigil_rep_show(params, run_ctx):
    """sigil_rep_show: one NULL1's ledger — good/bad, verdict, reason."""
    try:
        if not _ready():
            return False, "sigil-reputation is not loaded (on_load did not run)"
        p = params or {}
        sigil = str(p.get("sigil") or "").strip()
        row = _row_by_sigil(sigil) if sigil else None
        if row is None and p.get("agent_id"):
            row = _row_by_agent(p.get("agent_id"))
        if row is None:
            return False, ("unknown NULL1: %s — the ledger has seen no "
                           "signals for this entity (the ledger is passive "
                           "and fills up from temple events)"
                           % (sigil or str(p.get("agent_id") or ""),))
        return True, json.dumps(row, ensure_ascii=False)
    except Exception as e:
        return False, "sigil_rep_show failed: %s" % e


def action_sigil_rep_top(params, run_ctx):
    """sigil_rep_top: the best NULL1s — trusted/clean, sorted by good."""
    try:
        if not _ready():
            return False, "sigil-reputation is not loaded (on_load did not run)"
        p = params or {}
        try:
            limit = max(1, min(200, int(float(p.get("limit") or 20))))
        except (TypeError, ValueError):
            limit = 20
        rows = _q("SELECT * FROM ledger WHERE verdict IN ('trusted','clean')"
                  " ORDER BY good DESC, bad ASC LIMIT ?", (limit,), "all")
        return True, json.dumps({"verdicts": ["trusted", "clean"],
                                 "count": len(rows or []), "entries": rows or []},
                                ensure_ascii=False)
    except Exception as e:
        return False, "sigil_rep_top failed: %s" % e


def action_sigil_rep_flagged(params, run_ctx):
    """sigil_rep_flagged: problem NULL1s — flagged/watch, sorted
    by bad; for patrol trees and the human eye."""
    try:
        if not _ready():
            return False, "sigil-reputation is not loaded (on_load did not run)"
        p = params or {}
        try:
            limit = max(1, min(200, int(float(p.get("limit") or 20))))
        except (TypeError, ValueError):
            limit = 20
        rows = _q("SELECT * FROM ledger WHERE verdict IN ('flagged','watch')"
                  " ORDER BY bad DESC, last_signal DESC LIMIT ?",
                  (limit,), "all")
        return True, json.dumps({"verdicts": ["flagged", "watch"],
                                 "count": len(rows or []), "entries": rows or []},
                                ensure_ascii=False)
    except Exception as e:
        return False, "sigil_rep_flagged failed: %s" % e


def action_sigil_rep_decay(params, run_ctx):
    """sigil_rep_decay: half-life decay of the counters (factor 0..1,
    default 0.5) — old sins fade but never vanish silently; verdicts
    are recomputed."""
    try:
        if not _ready():
            return False, "sigil-reputation is not loaded (on_load did not run)"
        p = params or {}
        try:
            factor = min(1.0, max(0.0, float(p.get("factor") or 0.5)))
        except (TypeError, ValueError):
            factor = 0.5
        rows = _q("SELECT sigil, good, bad FROM ledger", (), "all") or []
        changed = 0
        for r in rows:
            g, b = int(r["good"] * factor), int(r["bad"] * factor)
            v = _verdict_for(g, b)
            _exec("UPDATE ledger SET good=?, bad=?, verdict=? WHERE sigil=?",
                  (g, b, v, r["sigil"]))
            if v != _verdict_for(r["good"], r["bad"]):
                changed += 1
        return True, json.dumps({"factor": factor, "rows": len(rows),
                                 "verdicts_changed": changed},
                                ensure_ascii=False)
    except Exception as e:
        return False, "sigil_rep_decay failed: %s" % e


def action_sigil_rep_stats(params, run_ctx):
    """sigil_rep_stats: ledger health — NULL1 counts per verdict."""
    try:
        if not _ready():
            return False, "sigil-reputation is not loaded (on_load did not run)"
        by_verdict = {v: 0 for v in VERDICTS}
        for r in _q("SELECT verdict, COUNT(*) c FROM ledger GROUP BY verdict",
                    (), "all") or []:
            by_verdict[r["verdict"]] = r["c"]
        sums = _q("SELECT COALESCE(SUM(good),0) g, COALESCE(SUM(bad),0) b"
                  " FROM ledger", (), "one")
        return True, json.dumps({
            "total": sum(by_verdict.values()), "by_verdict": by_verdict,
            "good_signals": sums["g"], "bad_signals": sums["b"],
            "thresholds": {"watch_after_bad": _int_cfg("watch_after_bad", 1),
                           "flag_after_bad": _int_cfg("flag_after_bad", 3),
                           "trust_after_good": _int_cfg("trust_after_good",
                                                        100)},
        }, ensure_ascii=False)
    except Exception as e:
        return False, "sigil_rep_stats failed: %s" % e


# -------------------------------------------------------------- lifecycle

def on_load(ctx):
    global CTX, _DB
    CTX = ctx
    try:
        _DB = sqlite3.connect(ctx.data_path("reputation.db"),
                              check_same_thread=False, timeout=10)
        _DB.row_factory = sqlite3.Row
        _DB.executescript(_SCHEMA)
    except Exception as e:
        _DB = None
        ctx.log("error", "sigil-reputation cannot open reputation.db: %s" % e)
        return
    subscribed = 0
    for name in _EVENTS_SUBSCRIBED:
        try:
            if ctx.on_event(name, _observe):
                subscribed += 1
        except Exception:
            pass
    ctx.log("info", "NULL1 Reputation active — passive trust ledger over "
                    "temple events (%d subscribed, thresholds watch>=%d bad, "
                    "flag>=%d bad, trusted: %d good and 0 bad, fail-open)"
                    % (subscribed, _int_cfg("watch_after_bad", 1),
                       _int_cfg("flag_after_bad", 3),
                       _int_cfg("trust_after_good", 100)))


def on_unload(ctx):
    global CTX, _DB
    CTX = None
    _DB = None
    ctx.log("info", "sigil-reputation unloaded — the ledger file stays")
