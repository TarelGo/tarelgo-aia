# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tarelgo-logs v1.3: the pride's flight recorder, now with
a search engine and a cleaning crew.

Everything the pride does, in ONE greppable place. v1.3 keeps the whole
v1.2 contract (one rotated JSONL stream, explicit + captured records) and
adds the three things a big log actually needs:

  - FTS5 ACCELERATOR (new): every record also lands in a local SQLite
    FTS5 index (logs_fts.db, fs-jailed). The JSONL file stays the source
    of truth and stays byte-stable; the index is the accelerator that
    makes log_search fast over the FULL retained corpus (active window +
    rotated files + .gz archives). If SQLite lacks FTS5 the plugin falls
    back to the v1.2 linear scan automatically. log_reindex rebuilds the
    index from the files at any time.
  - SIGIL + KIND ON EVERY RECORD (new): the writer's NULL1 (resolved
    passively from custom.temple.sigil identity events — zero polling)
    and the event kind (llm / tool / hitl / temple / audit / plugin /
    agent / memory / rag / tree) ride on every line, so the whole pack
    can correlate logs per entity.
  - RETENTION + GC (new): log_gc applies TTL policies per level (config
    `retention`), compacts surviving history into archive/*.jsonl.gz,
    enforces the max_total_mb quota (oldest debug/info first, FIFO) and
    honors never_delete_kinds — security_audit and compliance_evidence
    records are NEVER deleted, only archived. Every applied cleanup
    emits custom.logs.pruned (security-audit 1.2.1 journals it) and
    writes its own audit record.

Full action set (v1.3):
  - log_event  {level, tag, kind, sigil, message}   one explicit record
  - log_mark   {message}                            milestone tagged 'mark'
  - log_tail   {n, min_level, tag, agent, sigil, kind, since, until}
  - log_search {q, hours, since, until, min_level, tag, agent, sigil,
               kind, correlation, limit, offset}    FTS-fast, scan fallback
  - log_group_by {by=sigil|kind|level|day|tag|agent, hours, ...}
  - log_summary  {hours}                            top errors, top entities,
                                                    warn/error share
  - log_context  {correlation}                      the whole Trail of one
                                                    run, start to end
  - log_follow   {since, n}                         cursor tail (tail -f
                                                    via polling; no threads)
  - log_stats  {}                                   sizes, counts, oldest/
                                                    newest, expired estimate,
                                                    index status, quota
  - log_digest {hours, ...}                         the compact daily report
  - log_export  {name, format=jsonl|md|csv, filters} DLP-scrubbed snapshot
  - log_health {}                                   one-glance self-check
  - log_gc     {apply, dry_run, force_protected}    TTL cleanup + compaction
                                                    + quota (plan by default)
  - log_reindex {}                                  rebuild the FTS index
                                                    from the files
  - log_wipe   {confirm}                            archive everything and
                                                    start clean

Storage is the plugin's PRIVATE data dir (kernel-jailed:
data/plugins/tarelgo-logs/). Every path goes through ctx.data_path(); a
tree cannot name a file at all. The active log rotates past `max_file_mb`
into events.1.jsonl ... events.N.jsonl (oldest displaced into archive/,
never deleted by default). gc compaction writes archive/<name>.jsonl.gz.

Bus handlers run INLINE in the emitter's thread — a logging failure can
never break an emitter, and the recorder cannot recurse: it writes files,
it never emits kernel events (only its own declared custom.logs.pruned).

No network, no secrets, no background threads, no new dependencies.
"""
import gzip
import json
import os
import re
import sqlite3
import threading
import time

CTX = None

FILE_ACTIVE = "events.jsonl"
BUS_TAG = "bus"
CAPTURE_OFF = "off"
CAPTURE_ERRORS = "errors"
CAPTURE_ALL = "all"
CAPTURE_MODES = (CAPTURE_OFF, CAPTURE_ERRORS, CAPTURE_ALL)

# The kernel-emitted catalogue (aia/plugins/events.py). Reserved names
# (memory.*, rag.*) have no emitters yet; the constants exist exactly so a
# manifest may subscribe ahead of the subsystems that will emit them.
BUS_ALL_EVENTS = [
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
BUS_ERROR_EVENTS = {
    "llm.call.failed", "llm.call.blocked",
    "tool.call.failed", "tool.call.blocked",
    "plugin.failed",
}
# Only the exceptions; everything else lands as info.
BUS_LEVEL = {
    "llm.call.failed": "error",
    "llm.call.blocked": "warn",
    "tool.call.failed": "error",
    "tool.call.blocked": "warn",
    "plugin.failed": "error",
}

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
LEVEL_ORDER = ["debug", "info", "warn", "error"]
TAG_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
EXPORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,31}$")
KIND_RE = re.compile(r"^[a-z0-9_]{1,24}$")
# v1.3 kind vocabulary: derived for captured records, declared for explicit
# ones. security_audit / compliance_evidence are the never-delete kinds by
# default (config `never_delete_kinds`).
MSG_CAP = 2_000           # per-event message cap (chars)
LINE_CAP = 4_000          # hard cap on one serialized line
TAIL_BYTES = 262_144      # read at most the last 256 KB when tailing
MAX_TAIL = 200            # max entries returned by log_tail
MAX_SEARCH = 1000         # max entries returned by log_search (v1.3)
COMPACT_MIN_AGE_SEC = 3600  # a plain file is compressed by gc only when
                            # it has not been touched for at least 1 hour
BELL_LEVEL = {"debug": "info", "info": "info", "warn": "warn",
              "error": "error"}

# v1.3 default retention (seconds). "never" levels are kept forever.
_RETENTION_DEFAULT = {"debug": 3 * 86400, "info": 14 * 86400,
                      "warn": 30 * 86400, "error": 90 * 86400}
NEVER_DELETE_DEFAULT = ("security_audit", "compliance_evidence")

_LOCK = threading.Lock()
_BUS_SEEN = 0             # bus records written since plugin load
_BUS_SIGNAL = 0           # bus warn/error records since plugin load

# ------------------------------------------------------------------ v1.3
_FTS_DB = None            # sqlite3 connection or None
_FTS_OK = False           # FTS5 accelerator healthy
_SIGILS = {}              # agent_id -> (sigil, class) identity map
_SIGIL_CAP = 20000
_GC_LAST = None           # last applied gc summary (also in kvs)
_IDENTITY_EVENT = "custom.temple.sigil"
_PRUNED_EVENT = "custom.logs.pruned"

_FTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS kvs(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS sigils(
    agent_id TEXT PRIMARY KEY, sigil TEXT, class TEXT, updated TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS logs_fts USING fts5(
    msg, ev, tag, agent, sigil,
    file UNINDEXED, ts UNINDEXED, day UNINDEXED, level UNINDEXED,
    kind UNINDEXED, run_id UNINDEXED);
"""

# Light DLP used for derived copies only (deck/export). The raw JSONL is
# never rewritten by the recorder — the source of truth stays honest.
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


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001 — config trouble must not kill logging
        return default


def _int_cfg(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_cfg(key, str(default)))))
    except ValueError:
        return default


def _float_cfg(key: str, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(_cfg(key, str(default)))))
    except (TypeError, ValueError):
        return default


def _int_param(value, fallback: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return fallback


def _level_num(name) -> int | None:
    return LEVELS.get(str(name or "").strip().lower())


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _run_meta(run_ctx: dict) -> tuple[str, object]:
    """(agent_name, run_id) as far as the run context carries them."""
    agent = ""
    run_id = None
    try:
        facts = run_ctx.get("facts") or {}
        agent = (run_ctx.get("agent_name") or facts.get("agent_name") or "")
        run_id = run_ctx.get("run_id", facts.get("run_id"))
    except Exception:  # noqa: BLE001 — a weird run ctx stays a weird event
        pass
    return str(agent or "")[:64], run_id


def _files(max_files: int) -> list[str]:
    """Active file + rotated files as ctx.data_path() names, NEWEST first."""
    return [FILE_ACTIVE] + [f"events.{i}.jsonl" for i in
                            range(1, max_files + 1)]


def _append_line(path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line[:LINE_CAP] + "\n")


def _rotate_if_needed(path, max_bytes: int, max_files: int) -> tuple[bool, str]:
    """Shift events.N -> events.N+1 when the active file outgrew its cap.
    The rotation that falls OUT of the active window (events.max_files)
    is not deleted: it moves into the fs-jailed archive/ directory as
    events-<timestamp>.jsonl (never deleted by default — see
    `archive_keep`). Returns (rotated, displaced_archive_name|'')."""
    displaced = ""
    try:
        if os.path.getsize(path) < max_bytes:
            return False, ""
    except OSError:
        return False, ""
    for i in range(max_files - 1, 0, -1):
        src = path.parent / f"events.{i}.jsonl"
        dst = path.parent / f"events.{i + 1}.jsonl"
        if src.exists():
            if dst.exists():
                displaced = _archive_displaced(dst) or displaced
            src.rename(dst)
    path.rename(path.parent / "events.1.jsonl")
    return True, displaced


def _archive_displaced(rotated) -> str:
    """Move the rotation that fell out of the active window into archive/
    (kept forever by default; `archive_keep` > 0 is a deliberate cap).
    Returns the archive file name, '' on trouble."""
    try:
        archive_dir = rotated.parent / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name = f"events-{stamp}.jsonl"
        rotated.rename(archive_dir / name)
        _prune_archive(archive_dir)
        return name
    except OSError:
        return ""


def _prune_archive(archive_dir) -> None:
    """Only when archive_keep > 0 (deliberate admin cap): delete the
    oldest archived logs. 0 (the default) deletes nothing."""
    keep = _int_cfg("archive_keep", 0, 0, 500)
    if keep <= 0:
        return
    archives = sorted(archive_dir.glob("events-*.jsonl"))
    for old in archives[:-keep] if len(archives) > keep else []:
        try:
            old.unlink()
        except OSError:
            pass


def _read_lines(path, limit_bytes: int) -> list[str]:
    """Last lines of one file, at most limit_bytes read. Never raises."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    try:
        with open(path, "rb") as fh:
            if size > limit_bytes:
                fh.seek(-limit_bytes, os.SEEK_END)
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if size > limit_bytes and lines:
        lines = lines[1:]  # the first line is likely cut mid-record
    return lines


def _read_all_lines(path) -> list[str]:
    """Every line of one plain file (gc/compaction path). Never raises."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()


def _read_gz_lines(path) -> list[str]:
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except (OSError, EOFError):
        return []


def _data_file(name: str):
    try:
        return CTX.data_path(name)
    except Exception:  # noqa: BLE001 — absent/unavailable file contributes 0
        return None


# ------------------------------------------------------- v1.3 kinds & sigil
def _kind_of(event: str) -> str:
    """The v1.3 kind vocabulary for captured records."""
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
    if event.startswith("custom."):
        return "audit"
    return "bus"


def _explicit_kind(tag: str, raw_kind) -> str:
    """kind for an explicit record: declared param, else derived from the
    tag (security_audit / compliance_evidence tags protect themselves)."""
    kind = str(raw_kind or "").strip().lower()
    if kind and KIND_RE.match(kind):
        return kind
    if tag == "security_audit":
        return "security_audit"
    if tag in ("compliance_evidence", "evidence"):
        return "compliance_evidence"
    return "tree"


def _sigil_normalize(value) -> str:
    s = str(value or "").strip().upper()
    return s[:64]


def _sigil_for(agent: str) -> str:
    """agent_id -> NULL1 via the passive identity map ('' when unknown)."""
    if not agent:
        return ""
    pair = _SIGILS.get(agent)
    return pair[0] if pair else ""


def _identity_learn(data: dict) -> None:
    """custom.temple.sigil handler: learn agent_id <-> NULL1 (and backfill
    the index), never raise, never write a record of our own."""
    sigil = _sigil_normalize(data.get("sigil") or data.get("agent_sigil"))
    agent = str(data.get("agent_id") or data.get("agent") or "").strip()[:64]
    if not sigil or not agent:
        return
    cls = str(data.get("class") or "").strip().upper()[:8]
    _SIGILS[agent] = (sigil, cls)
    if len(_SIGILS) > _SIGIL_CAP:
        for old in list(_SIGILS)[: len(_SIGILS) - _SIGIL_CAP]:
            _SIGILS.pop(old, None)
    if _FTS_OK:
        try:
            with _LOCK:
                _FTS_DB.execute(
                    "INSERT INTO sigils(agent_id, sigil, class, updated) "
                    "VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                    "sigil=excluded.sigil, class=excluded.class, "
                    "updated=excluded.updated",
                    (agent, sigil, cls, _now()))
                _FTS_DB.execute(
                    "UPDATE logs_fts SET sigil=? WHERE sigil='' AND agent=?",
                    (sigil, agent))
                _FTS_DB.commit()
        except Exception:  # noqa: BLE001 — identity is best-effort
            pass


def _scrub(text: str) -> str:
    """Light DLP for derived copies (deck/export): obvious secrets and PII
    masked. The raw JSONL is never touched."""
    out = str(text or "")
    for rx, repl in _DLP_RULES:
        try:
            out = rx.sub(repl, out)
        except Exception:  # noqa: BLE001 — a bad regex must not stop a copy
            continue
    return out


def _sigil_short(sigil: str) -> str:
    """NULL1-K7M2Q… — the short human form (the NULL1 convention)."""
    s = str(sigil or "")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) >= 2:
        return f"{parts[0]}-{parts[1]}…"
    return f"{s[:14]}…"


def _render_line(rec: dict, prefix: str = "") -> str:
    """Compact human line: time, level, tag, kind, NULL1, message."""
    bits = []
    if prefix:
        bits.append(prefix)
    bits.append(str(rec.get("ts") or "?"))
    bits.append(f"{str(rec.get('level') or '?').upper():5}")
    bits.append(f"[{rec.get('tag') or '?'}]")
    if rec.get("kind"):
        bits.append(f"{{{rec['kind']}}}")
    short = _sigil_short(rec.get("sigil"))
    if short:
        bits.append(f"<{short}>")
    msg = str(rec.get("msg") or "")
    bits.append(msg[:400])
    return " ".join(bits)


# ------------------------------------------------------- v1.3 FTS accelerator
def _fts_open(ctx) -> None:
    """Open logs_fts.db and make sure the FTS5 schema exists. Any trouble
    (no FTS5 in the system SQLite, unwritable dir) disables the
    accelerator — the v1.2 linear scan keeps everything working."""
    global _FTS_DB, _FTS_OK
    _FTS_DB = None
    _FTS_OK = False
    if _cfg("fts_index", "1") != "1":
        return
    name = os.path.basename(_cfg("fts_db_path", "logs_fts.db"))
    try:
        path = ctx.data_path(name)
        db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(_FTS_SCHEMA)
        db.commit()
        _FTS_DB = db
        _FTS_OK = True
    except Exception:  # noqa: BLE001 — no FTS5 / no dir: scan fallback
        _FTS_DB = None
        _FTS_OK = False


def _fts_max() -> int:
    if not _FTS_OK:
        return 0
    try:
        row = _FTS_DB.execute(
            "SELECT COALESCE(MAX(rowid), 0) AS m FROM logs_fts").fetchone()
        return int(row["m"])
    except Exception:
        return 0


def _fts_retag(seq_before: int, displaced: str, max_files: int) -> None:
    """After a rotation: point index rows at their new file names. The
    write order equals the rowid order, so rows <= seq_before are exactly
    the records that used to live in the active file."""
    if not _FTS_OK:
        return
    try:
        with _LOCK:
            for i in range(max_files - 1, 0, -1):
                _FTS_DB.execute("UPDATE logs_fts SET file=? WHERE file=?",
                                (f"events.{i + 1}.jsonl", f"events.{i}.jsonl"))
            if displaced:
                _FTS_DB.execute("UPDATE logs_fts SET file=? WHERE file=?",
                                (f"archive/{displaced}",
                                 f"events.{max_files}.jsonl"))
            _FTS_DB.execute(
                "UPDATE logs_fts SET file=? WHERE file=? AND rowid<=?",
                ("events.1.jsonl", FILE_ACTIVE, seq_before))
            _FTS_DB.commit()
    except Exception:  # noqa: BLE001 — retag trouble is healed by reindex
        pass


def _fts_drop_file(fname: str) -> None:
    if not _FTS_OK:
        return
    try:
        with _LOCK:
            _FTS_DB.execute("DELETE FROM logs_fts WHERE file=?", (fname,))
            _FTS_DB.commit()
    except Exception:  # noqa: BLE001
        pass


def _fts_rebuild_from(fname: str, lines: list[str]) -> int:
    """(Re)index every record of one file. Returns the rows added.
    Commits as it goes — an uncommitted batch would be lost on close
    (the DELETE side of every rebuild is committed too, so both halves
    of the sync must hit the disk)."""
    added = 0
    if not _FTS_OK:
        return 0
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        try:
            with _LOCK:
                _FTS_DB.execute(
                    "INSERT INTO logs_fts(rowid, msg, ev, tag, agent, sigil,"
                    " file, ts, day, level, kind, run_id) VALUES "
                    "((SELECT COALESCE(MAX(rowid),0)+1 FROM logs_fts), "
                    "?,?,?,?,?,?,?,?,?,?,?)",
                    (str(rec.get("msg") or "")[:MSG_CAP],
                     str(rec.get("ev") or ""), str(rec.get("tag") or ""),
                     str(rec.get("agent") or ""),
                     str(rec.get("sigil") or ""), fname,
                     str(rec.get("ts") or ""), str(rec.get("ts") or "")[:10],
                     str(rec.get("level") or ""), str(rec.get("kind") or ""),
                     str(rec.get("run_id")
                         if rec.get("run_id") is not None else "")))
                _FTS_DB.commit()
            added += 1
        except Exception:  # noqa: BLE001
            continue
    return added


def _fts_match_expr(q: str) -> str:
    """User query -> a safe FTS5 MATCH expression: every word becomes a
    quoted phrase (implicit AND); a trailing * turns into a prefix query."""
    toks = re.findall(r"[0-9A-Za-z_*]+", str(q or "").lower())[:8]
    parts = []
    for t in toks:
        if t.endswith("*") and len(t) > 1:
            parts.append('"%s*"' % t[:-1].replace('"', ""))
        else:
            parts.append('"%s"' % t.replace('"', ""))
    return " ".join(parts)


def _fts_query(f: dict, limit: int, offset: int) -> tuple[list[dict], int]:
    """One page of matches, CHRONOLOGICAL, paged from the newest end:
    offset=0 is the freshest page, offset>0 walks back in time."""
    where, args = [], []
    match = _fts_match_expr(f.get("q") or "")
    if match:
        where.append("logs_fts MATCH ?")
        args.append(match)
    if f.get("min_num"):
        where.append("level IN (?,?,?,?)")
        args += [lv for lv in LEVEL_ORDER
                 if LEVELS[lv] >= f["min_num"]] or ["error"]
    if f.get("tag"):
        where.append("tag=?")
        args.append(f["tag"])
    if f.get("agent"):
        where.append("agent=?")
        args.append(f["agent"])
    if f.get("sigil"):
        where.append("sigil=?")
        args.append(f["sigil"])
    if f.get("kind"):
        where.append("kind=?")
        args.append(f["kind"])
    if f.get("run_id") is not None:
        where.append("run_id=?")
        args.append(str(f["run_id"]))
    if f.get("since_str"):
        where.append("ts>=?")
        args.append(f["since_str"])
    if f.get("until_str"):
        where.append("ts<=?")
        args.append(f["until_str"])
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        row = _FTS_DB.execute(
            "SELECT COUNT(*) c FROM logs_fts" + cond, args).fetchone()
        total = int(row["c"])
        start = max(0, total - offset - limit)
        rows = _FTS_DB.execute(
            "SELECT rowid, msg, ev, tag, agent, sigil, file, ts, level, "
            "kind, run_id FROM logs_fts" + cond +
            " ORDER BY rowid ASC LIMIT ? OFFSET ?",
            args + [limit, start]).fetchall()
    except Exception:  # noqa: BLE001 — a broken MATCH falls back to scan
        return [], -1
    out = []
    for r in rows:
        rec = {"msg": r["msg"], "ev": r["ev"], "tag": r["tag"],
               "agent": r["agent"], "sigil": r["sigil"], "ts": r["ts"],
               "level": r["level"], "kind": r["kind"], "run_id": r["run_id"],
               "file": r["file"], "rowid": r["rowid"]}
        out.append(rec)
    return out, total


def _fts_stats() -> dict:
    if not _FTS_OK:
        return {"enabled": False}
    try:
        row = _FTS_DB.execute(
            "SELECT COUNT(*) c, COALESCE(MAX(rowid),0) m FROM logs_fts"
        ).fetchone()
        db_bytes = 0
        name = os.path.basename(_cfg("fts_db_path", "logs_fts.db"))
        for suffix in ("", "-wal", "-shm"):
            p = _data_file(name + suffix)
            if p is not None:
                try:
                    db_bytes += os.path.getsize(p)
                except OSError:
                    pass
        return {"enabled": True, "rows": int(row["c"]),
                "last_rowid": int(row["m"]), "db_bytes": db_bytes}
    except Exception:  # noqa: BLE001
        return {"enabled": False, "error": "index query failed"}


def _write_record(rec: dict) -> str | None:
    """Append one record (explicit or captured) with rotation under the
    lock, then feed the FTS accelerator. Returns an error string, or None
    on success."""
    max_files = _int_cfg("max_files", 3, 1, 9)
    max_bytes = _int_cfg("max_file_mb", 5, 1, 50) * 1024 * 1024
    path = _data_file(FILE_ACTIVE)
    if path is None:
        return "tarelgo-logs: data dir unavailable (fs permission?)"
    try:
        line = json.dumps(rec, ensure_ascii=False)
    except (TypeError, ValueError):
        line = json.dumps({"ts": str(rec.get("ts") or _now()),
                           "level": str(rec.get("level") or "info"),
                           "tag": str(rec.get("tag") or BUS_TAG),
                           "msg": "unserializable record (kept the frame)"})
    seq_before = _fts_max()
    rotated = False
    displaced = ""
    with _LOCK:
        rotated, displaced = _rotate_if_needed(path, max_bytes, max_files)
        try:
            _append_line(path, line)
        except OSError as exc:
            return f"tarelgo-logs: write failed: {exc}"
    # the FTS helpers take the lock themselves — never nested
    if _FTS_OK:
        if rotated:
            _fts_retag(seq_before, displaced, max_files)
        try:
            with _LOCK:
                _FTS_DB.execute(
                    "INSERT INTO logs_fts(rowid, msg, ev, tag, agent, sigil,"
                    " file, ts, day, level, kind, run_id) VALUES "
                    "((SELECT COALESCE(MAX(rowid),0)+1 FROM logs_fts), "
                    "?,?,?,?,?,?,?,?,?,?,?)",
                    (str(rec.get("msg") or "")[:MSG_CAP],
                     str(rec.get("ev") or ""), str(rec.get("tag") or ""),
                     str(rec.get("agent") or ""),
                     str(rec.get("sigil") or ""), FILE_ACTIVE,
                     str(rec.get("ts") or ""), str(rec.get("ts") or "")[:10],
                     str(rec.get("level") or ""), str(rec.get("kind") or ""),
                     str(rec.get("run_id")
                         if rec.get("run_id") is not None else "")))
                _FTS_DB.commit()
        except Exception:  # noqa: BLE001 — index lags, reindex heals
            pass
    return None


# ------------------------------------------------------------------ capture
def _cap_data(data: dict, cap: int) -> dict:
    """Bound every captured field: strings and nested values truncated to
    `cap` chars — a huge prompt lands as a stub, never as megabytes."""
    out: dict = {}
    for key, value in (data or {}).items():
        k = str(key)[:64]
        if isinstance(value, str):
            out[k] = value[:cap] + ("…cut" if len(value) > cap else "")
        elif isinstance(value, (int, float, bool)) or value is None:
            out[k] = value
        else:
            try:
                sv = json.dumps(value, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                sv = str(value)
            out[k] = sv[:cap] + ("…cut" if len(sv) > cap else "")
    return out


def _fallback_msg(data: dict) -> str:
    """k=v k=v over the first scalar fields — any event renders readably."""
    parts = []
    for key, value in list((data or {}).items())[:6]:
        sv = str(value)
        if len(sv) > 120:
            sv = f"<{len(sv)} chars>"
        parts.append(f"{key}={sv}")
    return " ".join(parts) or "(empty payload)"


def _bus_render(event: str, data: dict) -> tuple[str, str, object]:
    """(msg, agent, run_id) for one kernel event. Known events render as
    short human sentences; unknown/late-added events fall back to k=v so
    a future kernel release still lands in the log readably."""
    agent = str(data.get("agent_name") or data.get("agent") or "")[:64]
    run_id = data.get("run_id", data.get("run"))

    def q(key: str) -> str:
        return str(data.get(key, "") or "")

    if event == "llm.call.started":
        return f"LLM call started: provider={q('provider')}", agent, run_id
    if event == "llm.call.finished":
        return (f"LLM call finished: provider={q('provider')} "
                f"tokens={q('tokens')} {q('ms')}ms"), agent, run_id
    if event == "llm.call.failed":
        return f"LLM call failed: {q('error')}", agent, run_id
    if event == "llm.call.blocked":
        return f"LLM call blocked by '{q('by')}': {q('reason')}", agent, run_id
    if event == "tool.call.started":
        return f"tool call started: {q('action')}", agent, run_id
    if event == "tool.call.finished":
        detail = q("detail")
        return ("tool call finished: " + q("action")
                + (f" — {detail}" if detail else "")), agent, run_id
    if event == "tool.call.failed":
        return f"tool call FAILED: {q('action')} — {q('detail')}", agent, run_id
    if event == "tool.call.blocked":
        return (f"tool call blocked by '{q('by')}': {q('action')}"
                f" — {q('reason')}"), agent, run_id
    if event == "approval.requested":
        return (f"approval #{q('approval')} requested via {q('via')}: "
                f"{q('prompt')[:120]}"), agent, run_id
    if event in ("approval.granted", "approval.denied"):
        verdict = "granted" if event == "approval.granted" else "denied"
        if data.get("approval"):
            return f"approval #{q('approval')} {verdict}", agent, run_id
        return f"approval {verdict}: {_fallback_msg(data)}", agent, run_id
    if event == "plugin.loaded":
        return f"plugin loaded: {q('plugin')}", agent, run_id
    if event == "plugin.unloaded":
        return f"plugin unloaded: {q('plugin')}", agent, run_id
    if event == "plugin.failed":
        return f"plugin FAILED: {q('plugin')} — {q('reason')}", agent, run_id
    if event == "agent.message.received":
        return (f"message received: {q('agent_name')} ({q('role')}, "
                f"{q('len')} chars)"), agent, run_id
    if event == "agent.message.sent":
        sent = (f"message sent: {q('agent_name')} ({q('role')}, "
                f"{q('len')} chars")
        if q("ok"):
            sent += f", ok={q('ok')}"
        return sent + ")", agent, run_id
    return f"{event}: {_fallback_msg(data)}", agent, run_id


def _on_bus_event(payload) -> None:
    """Event bus handler: the flight recorder itself. Runs INLINE in the
    emitter's thread — one capped JSON append (+ one index insert) under
    the lock, nothing else. A failure here is swallowed: the emitter's
    work must always go on, and the recorder cannot recurse (it writes a
    file, never emits kernel events)."""
    global _BUS_SEEN, _BUS_SIGNAL
    try:
        if CTX is None or not isinstance(payload, dict):
            return
        event = str(payload.get("event") or "")
        if not event:
            return
        if event == _IDENTITY_EVENT:
            data = payload.get("data")
            if isinstance(data, dict):
                _identity_learn(data)
            return  # identity learning never writes a record
        capture = _cfg("capture", "all")
        if capture == CAPTURE_OFF:
            return
        if capture == CAPTURE_ERRORS and event not in BUS_ERROR_EVENTS:
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            data = {"value": data}
        level = BUS_LEVEL.get(event, "info")
        min_num = _level_num(_cfg("level", "info")) or 20
        if LEVELS.get(level, 20) < min_num:
            return  # the write-level filter applies to bus records too
        cap = _int_cfg("capture_max_chars", 400, 80, 4000)
        msg, agent, run_id = _bus_render(event, data)
        rec = {"ts": str(payload.get("ts") or _now())[:19],
               "level": level, "tag": BUS_TAG, "agent": agent,
               "sigil": _sigil_for(agent),
               "kind": _kind_of(event),
               "run_id": run_id, "ev": event, "msg": msg[:MSG_CAP],
               "data": _cap_data(data, cap)}
        if _write_record(rec) is None:
            _BUS_SEEN += 1
            if LEVELS.get(level, 20) >= 30:
                _BUS_SIGNAL += 1
    except Exception:  # noqa: BLE001 — the recorder stays invisible
        pass


def _bus_targets(capture: str) -> list[str]:
    """Which events the manifest-declared subscriptions listen to."""
    if capture == CAPTURE_ERRORS:
        return sorted(BUS_ERROR_EVENTS)
    if capture == CAPTURE_ALL:
        return list(BUS_ALL_EVENTS)
    return []


# ---------------------------------------------------------------- actions
def action_log_event(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Write one explicit structured record. Params: level, tag, kind,
    sigil, message, text."""
    level_raw = str((params or {}).get("level") or "info").strip().lower()
    num = _level_num(level_raw)
    if num is None:
        return False, (f"tarelgo-logs: unknown level {level_raw[:16]!r} — "
                       f"one of: {', '.join(LEVEL_ORDER)}")
    min_num = _level_num(_cfg("level", "info")) or 20
    if num < min_num:
        return True, (f"tarelgo-logs: {level_raw} event dropped "
                      f"(config level is {_cfg('level', 'info')})")
    tag = str((params or {}).get("tag") or _cfg("source", "aia")).strip()
    if not TAG_RE.match(tag):
        return False, (f"tarelgo-logs: bad tag {tag[:40]!r} — 1-32 chars of "
                       f"letters, digits, _ . -")
    msg = str((params or {}).get("message")
              or (params or {}).get("text") or "").strip()
    if "{text}" in msg:
        msg = msg.replace("{text}", str(run_ctx.get("llm_output", "")))
    msg = msg.strip()
    if not msg:
        return False, "tarelgo-logs: 'message' is required"
    agent, run_id = _run_meta(run_ctx)
    rec = {"ts": _now(), "level": level_raw, "tag": tag,
           "agent": agent, "sigil": _sigil_normalize(
               (params or {}).get("sigil") or _sigil_for(agent)),
           "kind": _explicit_kind(tag, (params or {}).get("kind")),
           "run_id": run_id, "msg": msg[:MSG_CAP]}
    err = _write_record(rec)
    if err:
        return False, err
    if _cfg("echo_bell", "0") == "1" and CTX is not None:
        try:
            CTX.log(BELL_LEVEL.get(level_raw, "info"),
                    f"[{tag}] {rec['msg'][:160]}")
        except Exception:  # noqa: BLE001 — bell is best-effort
            pass
    return True, f"tarelgo-logs: {level_raw} event logged ({tag})"


def action_log_mark(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Milestone checkpoint: info level, 'mark' tag, {text} interpolated."""
    p = dict(params or {})
    p.setdefault("level", "info")
    p.setdefault("tag", "mark")
    if not str(p.get("message") or "").strip():
        p["message"] = "checkpoint: {text}"
    return action_log_event(p, run_ctx)


def action_log_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Last N events -> {logs.text}, {logs.count}. v1.3 filters: min_level,
    tag, agent, sigil, kind, since, until."""
    p = params or {}
    n = _int_param(p.get("n"), 20, 1, MAX_TAIL)
    min_raw = str(p.get("min_level") or "").strip().lower()
    min_num = _level_num(min_raw) if min_raw else 0
    if min_raw and min_num is None:
        return False, (f"tarelgo-logs: unknown min_level {min_raw[:16]!r} — "
                       f"one of: {', '.join(LEVEL_ORDER)}")
    tag_f = str(p.get("tag") or "").strip()
    agent_f = str(p.get("agent") or "").strip()
    sigil_f = _sigil_normalize(p.get("sigil"))
    kind_f = str(p.get("kind") or "").strip().lower()
    since_raw = str(p.get("since") or "").strip()
    until_raw = str(p.get("until") or "").strip()
    since_ts = _ts_epoch(_ts_norm(since_raw)) if since_raw else None
    until_ts = _ts_epoch(_ts_norm(until_raw, end=True)) if until_raw else None
    if since_raw and since_ts == 0.0:
        return False, (f"tarelgo-logs: bad since {since_raw[:24]!r} — use "
                       f"YYYY-MM-DD[THH:MM:SS]")
    if until_raw and until_ts == 0.0:
        return False, (f"tarelgo-logs: bad until {until_raw[:24]!r} — use "
                       f"YYYY-MM-DD[THH:MM:SS]")
    max_files = _int_cfg("max_files", 3, 1, 9)
    lines: list[str] = []
    for name in _files(max_files):
        path = _data_file(name)
        if path is not None:
            lines += _read_lines(path, TAIL_BYTES)
    events = []
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        ts = _ts_epoch(rec.get("ts"))
        if since_ts is not None and (ts == 0.0 or ts < since_ts):
            continue
        if until_ts is not None and (ts == 0.0 or ts > until_ts):
            continue
        rec_num = _level_num(rec.get("level"))
        if min_num and rec_num is not None and rec_num < min_num:
            continue
        if tag_f and rec.get("tag") != tag_f:
            continue
        if agent_f and str(rec.get("agent") or "") != agent_f:
            continue
        if sigil_f and str(rec.get("sigil") or "") != sigil_f:
            continue
        if kind_f and str(rec.get("kind") or "") != kind_f:
            continue
        events.append(rec)
    picked = events[-n:]
    rendered = [_render_line(e) for e in picked]
    _store(run_ctx, "logs", {"text": "\n".join(rendered),
                             "count": len(picked)})
    return True, (f"tarelgo-logs: {len(picked)} event(s) returned "
                  f"(scanned {len(lines)} lines, kept last {n}) "
                  f"-> {{logs.text}}")


# ------------------------------------------------------------ read filters
def _ts_epoch(raw) -> float:
    """Parse a record ts (ISO-like local time) to an epoch, 0.0 when bad."""
    try:
        return time.mktime(time.strptime(str(raw)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def _ts_norm(raw: str, end: bool = False) -> str:
    """Normalize a user since/until to the record ts shape for the FTS
    string comparisons ('2026-12-20' -> '2026-12-20T00:00:00')."""
    s = str(raw or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            t = time.strptime(s[:19], fmt)
            out = time.strftime("%Y-%m-%dT%H:%M:%S", t)
            if fmt == "%Y-%m-%d" and end:
                return out.replace("T00:00:00", "T23:59:59")
            return out
        except ValueError:
            continue
    return ""


def _period_hours(raw) -> float | None:
    """'24h' / '7d' / '30d' / '2w' / a bare number of hours -> hours."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(h|d|w)?$", s)
    if not m:
        return None
    value = float(m.group(1))
    unit = m.group(2) or "h"
    return value * {"h": 1.0, "d": 24.0, "w": 168.0}[unit]


def _collect(max_files: int, limit_bytes: int) -> list[dict]:
    """Every parseable record of the active set, OLDEST first (rotations
    are older than the active file by definition)."""
    records: list[dict] = []
    for name in list(reversed(_files(max_files))):
        path = _data_file(name)
        if path is None:
            continue
        for raw in _read_lines(path, limit_bytes):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
    return records


def _haystack(rec: dict) -> str:
    """What log_search matches against: message, tag, agent, event name."""
    return " ".join(str(rec.get(k) or "")
                    for k in ("msg", "tag", "agent", "ev")).lower()


def _filters_from(p: dict) -> tuple[dict, str | None]:
    """Common read-side filters (v1.3): hours OR since/until, min_level,
    tag, agent, sigil, kind, run_id (correlation), q.
    Returns (filters, error or None)."""
    f: dict = {}
    hours_raw = p.get("hours")
    period = _period_hours(p.get("period"))
    if period is not None:
        hours = period
    else:
        try:
            hours = float(hours_raw) if hours_raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            return {}, f"bad hours {str(hours_raw)[:16]!r}"
    hours = max(0.0, min(hours, 87600.0))
    f["cutoff"] = (time.time() - hours * 3600) if hours else None
    f["since_str"] = _ts_norm(p.get("since"))
    f["until_str"] = _ts_norm(p.get("until"), end=True)
    if str(p.get("since") or "").strip() and not f["since_str"]:
        return {}, (f"bad since {str(p.get('since'))[:24]!r} — use "
                    f"YYYY-MM-DD[THH:MM:SS]")
    if str(p.get("until") or "").strip() and not f["until_str"]:
        return {}, (f"bad until {str(p.get('until'))[:24]!r} — use "
                    f"YYYY-MM-DD[THH:MM:SS]")
    min_raw = str(p.get("min_level") or "").strip().lower()
    if min_raw:
        num = _level_num(min_raw)
        if num is None:
            return {}, (f"unknown min_level {min_raw[:16]!r} — "
                        f"one of: {', '.join(LEVEL_ORDER)}")
        f["min_num"] = num
    f["tag"] = str(p.get("tag") or "").strip()
    f["agent"] = str(p.get("agent") or "").strip()
    f["sigil"] = _sigil_normalize(p.get("sigil"))
    kind = str(p.get("kind") or "").strip().lower()
    if kind and not KIND_RE.match(kind):
        return {}, f"bad kind {kind[:24]!r} — a-z 0-9 _ only"
    f["kind"] = kind
    corr = p.get("correlation")
    rid = p.get("run_id", corr)
    if rid not in (None, ""):
        try:
            f["run_id"] = int(rid)
        except (TypeError, ValueError):
            f["run_id"] = str(rid)
    f["q"] = str(p.get("q") or "").strip().lower()
    return f, None


def _keep(rec: dict, f: dict) -> bool:
    """The v1.1 window rule holds: a record with an unparseable timestamp
    never enters a time window (silence beats a wrong count)."""
    if f.get("cutoff") is not None:
        ts = _ts_epoch(rec.get("ts"))
        if ts == 0.0 or ts < f["cutoff"]:
            return False
    if f.get("since_str"):
        ts = _ts_epoch(rec.get("ts"))
        if ts == 0.0 or time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(ts)) < f["since_str"]:
            return False
    if f.get("until_str"):
        ts = _ts_epoch(rec.get("ts"))
        if ts == 0.0 or time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(ts)) > f["until_str"]:
            return False
    if f.get("min_num") and (_level_num(rec.get("level")) or 0) < f["min_num"]:
        return False
    if f.get("tag") and rec.get("tag") != f["tag"]:
        return False
    if f.get("agent") and str(rec.get("agent") or "") != f["agent"]:
        return False
    if f.get("sigil") and str(rec.get("sigil") or "") != f["sigil"]:
        return False
    if f.get("kind") and str(rec.get("kind") or "") != f["kind"]:
        return False
    if "run_id" in f and rec.get("run_id") != f["run_id"]:
        return False
    if f.get("q") and f["q"] not in _haystack(rec):
        return False
    return True


def _page_from_end(matches: list[dict], limit: int, offset: int):
    """offset=0 is the freshest page (the LAST `limit` matches), offset>0
    walks back in time. Returns (page, total)."""
    total = len(matches)
    end = max(0, total - offset)
    start = max(0, end - limit)
    return matches[start:end], total


def action_log_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Substring search with filters and pagination -> {logs.hits}.
    Params: q (REQUIRED), hours (0 = all) OR period, since, until,
    min_level, tag, agent, sigil, kind, correlation, limit (default 100,
    max 1000), offset (pages BACK from the newest match). Uses the FTS5
    accelerator when available; otherwise the v1.2 linear scan."""
    p = dict(params or {})
    if not str(p.get("q") or "").strip():
        return False, ("tarelgo-logs: 'q' is required for log_search — "
                       "log_tail is for 'just the last N'")
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    limit = _int_param(p.get("limit", p.get("n")), 100, 1, MAX_SEARCH)
    offset = _int_param(p.get("offset"), 0, 0, 1_000_000)
    if _FTS_OK:
        page, total = _fts_query(f, limit, offset)
        if total >= 0:
            lines = []
            for r in page:
                prefix = "" if str(r.get("file") or "").startswith(
                    "events") else f"(archived:{r['file']}) "
                lines.append(_render_line(r, prefix))
            matches = [{k: v for k, v in r.items() if k != "file"}
                       for r in page]
            merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
            merged["hits"] = {"text": "\n".join(lines), "count": len(page),
                              "total": total, "offset": offset,
                              "query": str(p.get("q"))[:200],
                              "engine": "fts5", "matches": matches}
            _store(run_ctx, "logs", merged)
            return True, (f"tarelgo-logs: {len(page)} of {total} match(es) "
                          f"for {str(p.get('q'))[:40]!r} (fts5, "
                          f"offset={offset}) -> {{logs.hits}}")
        # FTS query failed (bad syntax etc.) — fall through to the scan
    max_files = _int_cfg("max_files", 3, 1, 9)
    records = _collect(max_files, TAIL_BYTES * 4)
    hit_idx = [i for i, rec in enumerate(records) if _keep(rec, f)]
    page_idx, total = _page_from_end(hit_idx, limit, offset)
    picked_set = set(page_idx)
    want = set(picked_set)
    for i in page_idx:
        for j in range(max(0, i), min(len(records), i + 1)):
            want.add(j)
    lines = []
    for j in sorted(want):
        rec = records[j]
        prefix = f"#{j}" if j in picked_set else ""
        lines.append(_render_line(rec, prefix))
    matches = [records[i] for i in page_idx]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["hits"] = {"text": "\n".join(lines), "count": len(page_idx),
                      "total": total, "offset": offset,
                      "query": str(p.get("q"))[:200], "engine": "scan",
                      "matches": matches}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: {len(page_idx)} of {total} match(es) for "
                  f"{str(p.get('q'))[:40]!r} (scan, offset={offset}) "
                  f"-> {{logs.hits}}")


def action_log_group_by(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Aggregate counts per bucket -> {logs.groups}. Params: by
    (sigil|kind|level|day|tag|agent; default kind), hours (default 24),
    plus the common filters (min_level, tag, agent, sigil, kind, q)."""
    p = dict(params or {})
    by = str(p.get("by") or "kind").strip().lower()
    if by not in ("sigil", "kind", "level", "day", "tag", "agent"):
        return False, ("tarelgo-logs: bad by=%r — one of sigil, kind, "
                       "level, day, tag, agent" % by[:16])
    p.setdefault("hours", 24)
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    buckets: dict[str, dict] = {}
    scanned = 0
    if _FTS_OK:
        rows, total = _fts_query(f, MAX_SEARCH, 0)
        if total >= 0:
            for r in rows:
                key = _bucket_key(r, by)
                b = buckets.setdefault(key, {"count": 0, "bytes": 0})
                b["count"] += 1
                b["bytes"] += len(str(r.get("msg") or "")) + 160
                scanned += 1
    if not scanned:
        max_files = _int_cfg("max_files", 3, 1, 9)
        for rec in _collect(max_files, TAIL_BYTES * 4):
            if not _keep(rec, f):
                continue
            key = _bucket_key(rec, by)
            b = buckets.setdefault(key, {"count": 0, "bytes": 0})
            b["count"] += 1
            b["bytes"] += len(json.dumps(rec, ensure_ascii=False,
                                         default=str)) + 1
            scanned += 1
    items = [{"key": k, **v} for k, v in
             sorted(buckets.items(), key=lambda kv: (-kv[1]["count"], kv[0]))]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["groups"] = {"by": by, "records": scanned, "buckets": items}
    _store(run_ctx, "logs", merged)
    top = ", ".join(f"{i['key']}:{i['count']}" for i in items[:6]) or "none"
    return True, (f"tarelgo-logs: group_by({by}) over {scanned} record(s) — "
                  f"{len(items)} bucket(s); top: {top} -> {{logs.groups}}")


def _bucket_key(rec: dict, by: str) -> str:
    if by == "day":
        return str(rec.get("ts") or "?")[:10] or "?"
    if by == "sigil":
        s = str(rec.get("sigil") or "")
        return s if s else "(no NULL1)"
    value = str(rec.get(by) or "")
    return value if value else f"(no {by})"


def action_log_summary(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """The v1.3 summary over a period -> {logs.summary}: counts by level,
    tool/llm/hitl call counts, top errors, top entities by activity,
    warn/error share, per-day buckets, last activity."""
    p = dict(params or {})
    hours = _period_hours(p.get("period") or p.get("hours") or 24) or 24.0
    p["hours"] = hours
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    records: list[dict] = []
    if _FTS_OK:
        rows, total = _fts_query(f, MAX_SEARCH, 0)
        if total >= 0:
            records = rows
    if not records:
        max_files = _int_cfg("max_files", 3, 1, 9)
        records = [r for r in _collect(max_files, TAIL_BYTES * 4)
                   if _keep(r, f)]
    by_level: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    by_day: dict[str, int] = {}
    entities: dict[str, dict] = {}
    errors: dict[str, dict] = {}
    last_ts = ""
    for r in records:
        lvl = str(r.get("level") or "?")
        kind = str(r.get("kind") or "bus")
        day = str(r.get("ts") or "?")[:10]
        ts = str(r.get("ts") or "")
        by_level[lvl] = by_level.get(lvl, 0) + 1
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_day[day] = by_day.get(day, 0) + 1
        if ts > last_ts:
            last_ts = ts
        ent = str(r.get("sigil") or "")
        label = _sigil_short(ent) or ("agent:" + str(r.get("agent") or "?")
                                      if r.get("agent") else "(kernel)")
        e = entities.setdefault(label, {"count": 0, "errors": 0, "last": ""})
        e["count"] += 1
        if lvl == "error":
            e["errors"] += 1
        if ts > e["last"]:
            e["last"] = ts
        if lvl == "error":
            key = " ".join(str(r.get("msg") or "").split())[:100]
            er = errors.setdefault(key, {"count": 0, "last": ""})
            er["count"] += 1
            if ts > er["last"]:
                er["last"] = ts
    total_n = len(records)
    bad = by_level.get("warn", 0) + by_level.get("error", 0)
    top_errors = [{"msg": k, **v} for k, v in
                  sorted(errors.items(),
                         key=lambda kv: (-kv[1]["count"], kv[0]))[:5]]
    top_entities = [{"entity": k, **v} for k, v in
                    sorted(entities.items(),
                           key=lambda kv: (-kv[1]["count"], kv[0]))[:10]]
    days = [{"day": d, "count": c} for d, c in
            sorted(by_day.items())[-30:]]
    summary = {
        "hours": hours, "total": total_n,
        "by_level": by_level, "by_kind": by_kind, "by_day": days,
        "tool_calls": by_kind.get("tool", 0), "llm_calls": by_kind.get("llm", 0),
        "hitl": by_kind.get("hitl", 0), "temple_events": by_kind.get("temple", 0),
        "warn_error_share": round(bad / total_n, 3) if total_n else 0.0,
        "top_errors": top_errors, "top_entities": top_entities,
        "last_activity": last_ts, "engine": "fts5" if _FTS_OK else "scan",
    }
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["summary"] = summary
    _store(run_ctx, "logs", merged)
    if not total_n:
        return True, (f"tarelgo-logs: nothing logged in the last "
                      f"{hours:g}h -> {{logs.summary}}")
    return True, (f"tarelgo-logs: {total_n} event(s) in {hours:g}h "
                  f"(errors {by_level.get('error', 0)}, warns "
                  f"{by_level.get('warn', 0)}, tools {summary['tool_calls']}"
                  f"; share {summary['warn_error_share']:.1%}) "
                  f"-> {{logs.summary}}")


def action_log_context(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """The whole Trail of one run -> {logs.context}: every record whose
    run_id (or explicit correlation field) equals `correlation`, from the
    start to the end, chronological. Params: correlation (REQUIRED),
    n (cap, default 200, max 500)."""
    p = dict(params or {})
    corr = str(p.get("correlation") or p.get("correlation_id") or "").strip()
    if not corr:
        return False, ("tarelgo-logs: 'correlation' is required — the "
                       "run_id (Trail) or the explicit correlation id")
    n = _int_param(p.get("n"), 200, 1, 500)
    found: dict[tuple, dict] = {}
    if _FTS_OK:
        try:
            # archived rows only — the active window is scanned below, so
            # a record never enters the context twice
            rows = _FTS_DB.execute(
                "SELECT rowid, msg, ev, tag, agent, sigil, file, ts, level,"
                " kind, run_id FROM logs_fts WHERE run_id=? AND file LIKE "
                "'archive%' ORDER BY rowid ASC LIMIT ?",
                (corr, n)).fetchall()
            for r in rows:
                found[("fts", r["rowid"])] = {
                    "msg": r["msg"], "ev": r["ev"], "tag": r["tag"],
                    "agent": r["agent"], "sigil": r["sigil"], "ts": r["ts"],
                    "level": r["level"], "kind": r["kind"],
                    "run_id": r["run_id"], "file": r["file"]}
        except Exception:  # noqa: BLE001 — index trouble: scan still runs
            pass
    max_files = _int_cfg("max_files", 3, 1, 9)
    for i, rec in enumerate(_collect(max_files, TAIL_BYTES * 4)):
        if str(rec.get("run_id", "")) == corr or \
                str(rec.get("correlation") or "") == corr:
            found[("scan", i)] = rec
    records = sorted(found.values(), key=lambda r: str(r.get("ts") or ""))
    records = records[:n]
    lines = [_render_line(r, f"(archived:{r['file']})"
                          if str(r.get("file") or "").startswith("archive")
                          else "") for r in records]
    span = {"first": records[0].get("ts") if records else "",
            "last": records[-1].get("ts") if records else ""}
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["context"] = {"correlation": corr, "count": len(records),
                         "span": span, "text": "\n".join(lines),
                         "records": records}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: Trail {corr[:32]!r} — {len(records)} "
                  f"record(s) {span['first'][:16]}..{span['last'][:16]} "
                  f"-> {{logs.context}}")


def action_log_follow(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """tail -f for panels: everything AFTER the cursor -> {logs.follow}.
    Params: since (a ts 'YYYY-MM-DDTHH:MM:SS'; default = now, i.e. only
    fresh records), n (default 50, max 200). Returns the records, the
    next cursor and has_more — poll this action; no threads involved."""
    p = dict(params or {})
    n = _int_param(p.get("n"), 50, 1, 200)
    since_raw = str(p.get("since") or "").strip()
    if since_raw.isdigit():
        since = since_raw
    else:
        since = _ts_norm(since_raw) or _now()
    records: list[dict] = []
    has_more = False
    next_since = since
    if _FTS_OK and since.isdigit():
        try:
            rows = _FTS_DB.execute(
                "SELECT rowid, msg, ev, tag, agent, sigil, ts, level, kind,"
                " run_id, file FROM logs_fts WHERE rowid>? ORDER BY rowid"
                " ASC LIMIT ?", (int(since), n + 1)).fetchall()
            has_more = len(rows) > n
            for r in rows[:n]:
                records.append({"rowid": r["rowid"], "msg": r["msg"],
                                "ev": r["ev"], "tag": r["tag"],
                                "agent": r["agent"], "sigil": r["sigil"],
                                "ts": r["ts"], "level": r["level"],
                                "kind": r["kind"], "run_id": r["run_id"],
                                "file": r["file"]})
            if records:
                next_since = str(records[-1]["rowid"])
        except Exception:  # noqa: BLE001
            pass
    else:
        max_files = _int_cfg("max_files", 3, 1, 9)
        candidates = []
        for rec in _collect(max_files, TAIL_BYTES):
            ts = str(rec.get("ts") or "")
            if ts > since:
                candidates.append(rec)
        has_more = len(candidates) > n
        records = candidates[:n]
        if records:
            next_since = str(records[-1].get("ts") or since)
    lines = [_render_line(r) for r in records]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["follow"] = {"count": len(records), "has_more": has_more,
                        "next_since": next_since, "text": "\n".join(lines),
                        "records": records}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: {len(records)} fresh record(s) after "
                  f"{next_since[:19]} (has_more={has_more}) "
                  f"-> {{logs.follow}}")


def action_log_stats(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Counts by level, top tags and file sizes -> {logs.stats}. v1.3
    adds: oldest/newest record, the expired estimate per level, the FTS5
    index status, the archive size and the max_total_mb quota status."""
    max_files = _int_cfg("max_files", 3, 1, 9)
    by_level: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    total = 0
    files = []
    oldest = newest = ""
    expired: dict[str, int] = {}
    ttl = _retention_map()
    protected = _never_delete_kinds()
    now = time.time()
    for name in _files(max_files):
        path = _data_file(name)
        if path is None:
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size:
            files.append({"file": name, "bytes": size})
        for raw in _read_lines(path, TAIL_BYTES * 4):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            total += 1
            lvl = str(rec.get("level") or "?")
            by_level[lvl] = by_level.get(lvl, 0) + 1
            tg = str(rec.get("tag") or "?")
            by_tag[tg] = by_tag.get(tg, 0) + 1
            ts = str(rec.get("ts") or "")
            if ts:
                if not oldest or ts < oldest:
                    oldest = ts
                if not newest or ts > newest:
                    newest = ts
            if str(rec.get("kind") or "") not in protected and lvl in ttl:
                limit = ttl[lvl]
                if limit is not None:
                    ts_e = _ts_epoch(rec.get("ts"))
                    if ts_e and now - ts_e > limit:
                        expired[lvl] = expired.get(lvl, 0) + 1
    tags_top = sorted(by_tag.items(), key=lambda kv: -kv[1])[:10]
    archive_bytes, archive_files = _archive_stats()
    quota_mb = _float_cfg("max_total_mb", 512.0, 0.1, 100000.0)
    corpus = sum(f["bytes"] for f in files) + archive_bytes
    stats = {"total": total, "by_level": by_level,
             "top_tags": [{"tag": t, "count": c} for t, c in tags_top],
             "files": files,
             "oldest": oldest, "newest": newest,
             "expired_estimate": expired,
             "retention": {k: ("never" if v is None else f"{v / 86400:g}d")
                           for k, v in ttl.items()},
             "never_delete_kinds": sorted(protected),
             "fts": _fts_stats(),
             "archive": {"files": archive_files, "bytes": archive_bytes},
             "corpus_bytes": corpus, "max_total_mb": quota_mb,
             "quota_used": round(corpus / (quota_mb * 1024 * 1024), 3)
             if quota_mb else 0.0}
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["stats"] = stats
    _store(run_ctx, "logs", merged)
    top = ", ".join(f"{t}:{c}" for t, c in tags_top[:5]) or "none"
    if not total:
        return True, "tarelgo-logs: the log is empty so far"
    return True, (f"tarelgo-logs: {total} event(s) on disk "
                  f"(levels: {json.dumps(by_level)}; top tags: {top}; "
                  f"corpus {corpus // 1024} KB of {quota_mb:g} MB quota) "
                  f"-> {{logs.stats}}")


def action_log_digest(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """A compact digest of the last N hours -> {logs.digest} (and
    {logs.digest.text} for templates). Counts by level, top tags and the
    latest notable (warn/error) lines — sized for a Discourse reply or a
    Telegram message. Read-only: touches exactly the same JSONL files."""
    p = params or {}
    hours = _period_hours(p.get("period") or p.get("hours") or 24) or 24.0
    min_raw = str(p.get("min_level") or "").strip().lower()
    min_num = _level_num(min_raw) if min_raw else 0
    if min_raw and min_num is None:
        return False, (f"tarelgo-logs: unknown min_level {min_raw[:16]!r} — "
                       f"one of: {', '.join(LEVEL_ORDER)}")
    tag_f = str(p.get("tag") or "").strip()
    max_chars = _int_param(p.get("max_chars"), 1500, 200, 4000)
    title = str(p.get("title") or "TarelGo AIA — log digest").strip()[:120]
    cutoff = time.time() - hours * 3600
    max_files = _int_cfg("max_files", 3, 1, 9)
    window: list[dict] = []
    scanned = 0
    for name in _files(max_files):
        path = _data_file(name)
        if path is None:
            continue
        lines = _read_lines(path, TAIL_BYTES * 4)
        scanned += len(lines)
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = _ts_epoch(rec.get("ts"))
            if ts < cutoff:
                continue
            if tag_f and rec.get("tag") != tag_f:
                continue
            rec_num = _level_num(rec.get("level")) or 0
            if min_num and rec_num < min_num:
                continue
            rec["_num"] = rec_num
            window.append(rec)
    window.sort(key=lambda r: str(r.get("ts") or ""))
    by_level: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    for r in window:
        lvl = str(r.get("level") or "?")
        by_level[lvl] = by_level.get(lvl, 0) + 1
        tg = str(r.get("tag") or "?")
        by_tag[tg] = by_tag.get(tg, 0) + 1
    tags_top = sorted(by_tag.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    notable_n = _int_param(p.get("max_lines"), 10, 0, 50)
    notable = [r for r in window
               if r.get("_num", 0) >= max(min_num, 30)][-notable_n:]
    lines_out = [title, ""]
    if window:
        first, last = window[0].get("ts", "?"), window[-1].get("ts", "?")
        counts = ", ".join(f"{k}={v}" for k, v in
                           sorted(by_level.items(), key=lambda kv: -kv[1]))
        lines_out.append(f"Window: {first[:16]} .. {last[:16]} "
                         f"(last {hours:g}h) — {len(window)} event(s) "
                         f"[{counts or 'none'}]")
        if tags_top:
            lines_out.append("Top tags: " + ", ".join(
                f"{t}:{c}" for t, c in tags_top))
        if notable:
            lines_out.append("")
            lines_out.append("Notable (warn/error):")
            for r in notable:
                lines_out.append(f"  {r.get('ts', '?')} "
                                 f"{str(r.get('level', '?')).upper():5} "
                                 f"[{r.get('tag', '?')}] "
                                 f"{str(r.get('msg', ''))[:160]}")
    else:
        lines_out.append(f"Nothing logged in the last {hours:g}h — "
                         "the pride is calm (or the log level eats it).")
    text = "\n".join(lines_out)[:max_chars]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["digest"] = {"text": text, "count": len(window), "hours": hours,
                        "by_level": by_level,
                        "top_tags": [t for t, _ in tags_top]}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: digest of the last {hours:g}h — "
                  f"{len(window)} event(s) (scanned {scanned} lines), "
                  f"notable={len(notable)} -> {{logs.digest}}")


def action_log_export(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Copy the selected records into export-<name>.<ext> -> {logs.export}.
    Params: name (REQUIRED, 1-32 chars of a-z 0-9 _ -), hours (default 24,
    0 = all), format jsonl|md|csv (default jsonl), plus the common filters.
    The export file is OUTSIDE the rotation: yours to download over SSH
    and keep before a wipe. A light DLP scrub runs over the copy by
    default (config export_scrub) — the raw files stay untouched."""
    p = dict(params or {})
    if p.get("hours") is None and p.get("period") is None \
            and p.get("since") is None:
        p["hours"] = 24
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    fmt = str(p.get("format") or "jsonl").strip().lower()
    if fmt not in ("jsonl", "md", "csv"):
        return False, ("tarelgo-logs: bad format %r — one of jsonl, md, "
                       "csv" % fmt[:16])
    scrub = _cfg("export_scrub", "1") == "1"
    name = str(p.get("name") or "").strip().lower()
    if not name:
        name = time.strftime("%Y%m%d-%H%M%S")
    if not EXPORT_NAME_RE.match(name):
        return False, ("tarelgo-logs: export 'name' must be 1-32 chars of "
                       "a-z 0-9 _ - (no dots, no slashes)")
    records: list[dict] = []
    if _FTS_OK:
        rows, total = _fts_query(f, MAX_SEARCH, 0)
        if total >= 0:
            records = rows
    if not records:
        max_files = _int_cfg("max_files", 3, 1, 9)
        records = [r for r in _collect(max_files, TAIL_BYTES * 4)
                   if _keep(r, f)]
    fname = f"export-{name}.{fmt}"
    path = _data_file(fname)
    if path is None:
        return False, "tarelgo-logs: data dir unavailable (fs permission?)"
    try:
        with open(path, "w", encoding="utf-8") as fh:
            if fmt == "jsonl":
                for rec in records:
                    line = json.dumps(rec, ensure_ascii=False, default=str)
                    fh.write((_scrub(line) if scrub else line)[:LINE_CAP]
                             + "\n")
            elif fmt == "csv":
                import csv as _csv
                w = _csv.writer(fh)
                w.writerow(["ts", "level", "kind", "tag", "agent", "sigil",
                            "run_id", "ev", "msg"])
                for r in records:
                    w.writerow([r.get("ts", ""), r.get("level", ""),
                                r.get("kind", ""), r.get("tag", ""),
                                r.get("agent", ""), r.get("sigil", ""),
                                r.get("run_id", ""), r.get("ev", ""),
                                _scrub(str(r.get("msg", "")))[:500]
                                if scrub else str(r.get("msg", ""))[:500]])
            else:
                fh.write(f"# tarelgo-logs export — {len(records)} record(s),"
                         f" {time.strftime('%Y-%m-%dT%H:%M:%S')}\n\n")
                by_day: dict[str, list] = {}
                for r in records:
                    by_day.setdefault(str(r.get("ts") or "?")[:10],
                                      []).append(r)
                for day in sorted(by_day):
                    fh.write(f"## {day}\n\n")
                    for r in by_day[day]:
                        line = _render_line(r)
                        fh.write(("- " + (_scrub(line) if scrub else line)
                                  + "\n")[:LINE_CAP])
                    fh.write("\n")
    except OSError as exc:
        return False, f"tarelgo-logs: export write failed: {exc}"
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["export"] = {"file": fname, "count": len(records), "bytes": size,
                        "format": fmt, "scrubbed": scrub}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: {len(records)} event(s) exported to "
                  f"{fname} ({size} bytes, format {fmt}, "
                  f"scrub={scrub}) -> {{logs.export}}")


def action_log_health(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """One-glance self-check -> {logs.health}: files and sizes, events
    seen, errors/warns in the last 24h, the last error record, bus
    counters, index status, identity map, last gc, capture/level
    settings. The first thing a test session should run after a
    suspicious silence."""
    max_files = _int_cfg("max_files", 3, 1, 9)
    records = _collect(max_files, TAIL_BYTES * 4)
    now = time.time()
    day_ago = now - 86_400
    files = []
    total_bytes = 0
    for name in _files(max_files):
        path = _data_file(name)
        if path is None:
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size:
            files.append({"file": name, "bytes": size})
            total_bytes += size
    errors_24 = [r for r in records
                 if r.get("level") == "error" and 0 < _ts_epoch(r.get("ts"))
                 and day_ago <= _ts_epoch(r.get("ts")) <= now]
    warns_24 = [r for r in records
                if r.get("level") == "warn" and 0 < _ts_epoch(r.get("ts"))
                and day_ago <= _ts_epoch(r.get("ts")) <= now]
    last_error = (errors_24 or [r for r in records
                                if r.get("level") == "error"])
    last_error = last_error[-1] if last_error else None
    warns_any = warns_24 or [r for r in records if r.get("level") == "warn"]
    last_warn = warns_any[-1] if warns_any else None
    health = {
        "files": files, "total_bytes": total_bytes,
        "events_seen": len(records),
        "bus_records": _BUS_SEEN, "bus_warn_error": _BUS_SIGNAL,
        "capture": _cfg("capture", "all"),
        "write_level": _cfg("level", "info"),
        "fts": _fts_stats(),
        "identity_map": len(_SIGILS),
        "last_gc": _GC_LAST or _kv_get("last_gc"),
        "errors_24h": len(errors_24), "warns_24h": len(warns_24),
        "last_error": last_error, "last_warn": last_warn,
        "healthy": not errors_24,
    }
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["health"] = health
    _store(run_ctx, "logs", merged)
    if not records:
        return True, ("tarelgo-logs: the log is EMPTY — check that trees "
                      "write events and capture is not 'off'")
    head = (f"tarelgo-logs: {len(records)} event(s) on disk "
            f"({total_bytes} bytes), errors/warns last 24h: "
            f"{len(errors_24)}/{len(warns_24)}, capture="
            f"{health['capture']} (bus: {_BUS_SEEN} records, "
            f"{_BUS_SIGNAL} warn/error)")
    if errors_24:
        msg = str(last_error.get("msg") or "")[:120]
        head += f"; LAST ERROR: {msg}"
    return True, head + " -> {logs.health}"


def action_log_wipe(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Archive the whole event log into archive-<ts>.jsonl and start
    clean -> {logs.wipe}. Refuses without confirm='yes' — a wipe that
    answers politely to a stray call is a wipe that deletes evidence.
    v1.3: the index rows are retagged to the archive file, never lost."""
    p = dict(params or {})
    if str(p.get("confirm") or "").strip().lower() != "yes":
        return False, ("tarelgo-logs: log_wipe refuses without "
                       "confirm='yes' — it archives and then CLEARS the "
                       "whole event log")
    max_files = _int_cfg("max_files", 3, 1, 9)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive_name = f"archive-{stamp}.jsonl"
    archive = _data_file(archive_name)
    if archive is None:
        return False, "tarelgo-logs: data dir unavailable (fs permission?)"
    total = 0
    with _LOCK:
        # oldest first, so the archive reads chronologically
        for name in list(reversed(_files(max_files))):
            path = _data_file(name)
            if path is None:
                continue
            try:
                if not os.path.exists(path):
                    continue
                with open(path, "rb") as fh:
                    raw = fh.read()
                if not raw:
                    os.unlink(path)
                    continue
                with open(archive, "ab") as fh:
                    fh.write(raw)
                os.unlink(path)
                total += raw.count(b"\n")
            except OSError:
                continue
    if _FTS_OK:
        try:
            with _LOCK:
                _FTS_DB.execute(
                    "UPDATE logs_fts SET file=? WHERE file LIKE 'events%'",
                    (archive_name,))
                _FTS_DB.commit()
        except Exception:  # noqa: BLE001 — reindex heals
            pass
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["wipe"] = {"archived": total, "file": archive_name}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: wiped — {total} event(s) archived to "
                  f"{archive_name} -> {{logs.wipe}}")


# ------------------------------------------------------- v1.3 gc & reindex
def _kv_get(key: str, default=None):
    if not _FTS_OK:
        return default
    try:
        row = _FTS_DB.execute("SELECT v FROM kvs WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default
    except Exception:  # noqa: BLE001
        return default


def _kv_set(key: str, value: str) -> None:
    if not _FTS_OK:
        return
    try:
        with _LOCK:
            _FTS_DB.execute(
                "INSERT INTO kvs(k, v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))
            _FTS_DB.commit()
    except Exception:  # noqa: BLE001
        pass


def _parse_ttl(raw: str) -> float | None:
    """'3d' / '14d' / '12h' / 'never' / '0' -> seconds | None (never)."""
    s = str(raw or "").strip().lower()
    if s in ("", "never", "inf", "none", "0", "false"):
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(h|d|w)?$", s)
    if not m:
        return None
    value = float(m.group(1))
    return value * {"h": 3600.0, "d": 86400.0, "w": 604800.0}[m.group(2) or "d"]


def _retention_map() -> dict[str, float | None]:
    """level -> TTL seconds | None (never). Config `retention` is a JSON
    object {"debug": "3d", ...}; defaults follow the TZ (3d/14d/30d/90d)."""
    out = dict(_RETENTION_DEFAULT)
    raw = _cfg("retention", "")
    if raw:
        try:
            conf = json.loads(raw)
            if isinstance(conf, dict):
                for level, ttl in conf.items():
                    lv = str(level).strip().lower()
                    if lv in LEVELS:
                        out[lv] = _parse_ttl(ttl)
        except (ValueError, TypeError):
            pass
    for level in LEVEL_ORDER:  # per-level keys override the JSON blob
        per = _cfg(f"retention_{level}", "")
        if per:
            out[level] = _parse_ttl(per)
    return out


def _never_delete_kinds() -> set[str]:
    raw = _cfg("never_delete_kinds", ",".join(NEVER_DELETE_DEFAULT))
    return {k.strip().lower() for k in raw.split(",") if k.strip()}


def _archive_stats() -> tuple[int, int]:
    """(bytes, files) of the archive/ directory (jsonl + jsonl.gz)."""
    total = 0
    count = 0
    base = _data_file("archive")
    if base is not None and base.exists():
        for p in sorted(base.iterdir()):
            if p.suffix in (".jsonl", ".gz") and p.is_file():
                try:
                    total += p.stat().st_size
                    count += 1
                except OSError:
                    continue
    return total, count


def _is_protected(rec: dict, protected: set[str]) -> bool:
    return str(rec.get("kind") or "").lower() in protected


def _expired(rec: dict, ttl: dict, now: float) -> bool:
    lvl = str(rec.get("level") or "info")
    limit = ttl.get(lvl)
    if limit is None:
        return False  # "never" — kept forever
    ts = _ts_epoch(rec.get("ts"))
    if ts == 0.0:
        return False  # undated records are kept (silence beats a wrong gc)
    return now - ts > limit


def _rotated_oldest_first(max_files: int) -> list[str]:
    """Rotated file names (events.max_files ... events.1), OLDEST first —
    the active file is NEVER in this list."""
    return [f"events.{i}.jsonl" for i in range(max_files, 0, -1)]


def _gc_collect_files(max_files: int) -> list[tuple[str, object]]:
    """Every JSONL file gc may touch, OLDEST first: displaced archives,
    rotated files, then the active file. Export files are never touched."""
    out: list[tuple[str, object]] = []
    base = _data_file("archive")
    if base is not None and base.exists():
        for p in sorted(base.iterdir(), key=lambda q: q.name):
            if p.is_file() and p.suffix == ".jsonl" \
                    and p.name.startswith(("events-", "archive-")):
                out.append((f"archive/{p.name}", p))
    for name in _rotated_oldest_first(max_files):
        path = _data_file(name)
        if path is not None and path.exists():
            out.append((name, path))
    active = _data_file(FILE_ACTIVE)
    if active is not None and active.exists():
        out.append((FILE_ACTIVE, active))
    return out


def _prune_archive_days() -> int:
    """archive_keep_days > 0 (deliberate admin cap): delete gc archives
    older than N days. Returns the number of files removed."""
    days = _float_cfg("archive_keep_days", 0.0, 0.0, 3650.0)
    if days <= 0:
        return 0
    removed = 0
    cutoff = time.time() - days * 86400
    base = _data_file("archive")
    if base is None or not base.exists():
        return 0
    for p in base.iterdir():
        if p.suffix == ".gz" and p.is_file():
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    _fts_drop_file(f"archive/{p.name}")
                    removed += 1
            except OSError:
                continue
    return removed


def action_log_gc(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """The cleaning crew -> {logs.gc}. Plan by default; the apply needs
    BOTH apply=true AND dry_run=false explicitly (a gc that deletes on a
    stray call is a gc that deletes evidence). What it does:
      - TTL per level (config `retention`); records of never_delete_kinds
        are NEVER deleted — they survive in the .gz archive;
      - surviving history compacts into archive/<name>.jsonl.gz;
      - the max_total_mb quota prunes the OLDEST debug/info first (FIFO);
      - a forced attempt to delete protected kinds is refused loudly;
      - every applied pass emits custom.logs.pruned (security-audit
        journals it) and writes its own audit record."""
    p = dict(params or {})
    apply = str(p.get("apply") or "").strip().lower() in ("1", "true", "yes")
    dry_explicit = "dry_run" in p
    dry_run = (str(p.get("dry_run")).strip().lower()
               not in ("0", "false", "no")) if dry_explicit else \
        _cfg("gc_default_dry_run", "1") != "0"
    if apply and dry_run:
        return False, ("tarelgo-logs: log_gc apply needs BOTH apply=true "
                       "AND dry_run=false explicitly — it deletes records "
                       "by TTL and rewrites files")
    force_protected = str(p.get("force_protected") or "").strip().lower() \
        in ("1", "true", "yes")
    if force_protected:
        # the refusal is a security-relevant decision: audit it, then refuse
        _write_record({"ts": _now(), "level": "warn", "tag": "gc",
                       "agent": "", "sigil": "", "kind": "audit",
                       "run_id": None,
                       "msg": ("log_gc REFUSED: force_protected attempt — "
                               "never_delete_kinds (%s) are archived, never "
                               "deleted" % ", ".join(
                                   sorted(_never_delete_kinds())))})
        try:
            CTX.log("warn", "tarelgo-logs: log_gc refused a "
                            "force_protected attempt (never-delete kinds)")
        except Exception:  # noqa: BLE001 — the bell is best-effort
            pass
        return False, ("tarelgo-logs: REFUSED — never_delete_kinds "
                       f"({', '.join(sorted(_never_delete_kinds()))}) are "
                       "protected: they are archived, never deleted. "
                       "This refusal is the audit trail.")
    ttl = _retention_map()
    protected = _never_delete_kinds()
    now = time.time()
    max_files = _int_cfg("max_files", 3, 1, 9)
    max_bytes_quota = _float_cfg("max_total_mb", 512.0, 0.1, 100000.0) \
        * 1024 * 1024
    plan = {"files": [], "removed": 0, "removed_bytes": 0,
            "by_level": {}, "archived_files": 0, "protected_kept": 0,
            "quota_pruned": 0, "quota": _float_cfg("max_total_mb", 512.0,
                                                   0.1, 100000.0)}
    # pass 1: TTL + compaction, oldest file first
    for fname, path in _gc_collect_files(max_files):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        is_active = fname == FILE_ACTIVE
        lines = _read_all_lines(path)
        kept: list[dict] = []
        removed_here: dict[str, int] = {}
        removed_bytes = 0
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue  # a torn line is garbage, drop it silently
            if not isinstance(rec, dict):
                continue
            if _is_protected(rec, protected):
                kept.append(rec)
                plan["protected_kept"] += 1
                continue
            if _expired(rec, ttl, now):
                lvl = str(rec.get("level") or "?")
                removed_here[lvl] = removed_here.get(lvl, 0) + 1
                removed_bytes += len(raw) + 1
                continue
            kept.append(rec)
        any_expired = bool(removed_here)
        if is_active:
            # the hot file is TTL-pruned by rewrite IN PLACE (no .gz move)
            if any_expired:
                plan["files"].append({"file": fname, "action": "pruned",
                                      "removed": removed_here,
                                      "kept": len(kept)})
                plan["removed"] += sum(removed_here.values())
                plan["removed_bytes"] += removed_bytes
                for lvl, cnt in removed_here.items():
                    plan["by_level"][lvl] = \
                        plan["by_level"].get(lvl, 0) + cnt
                if not dry_run:
                    kept_lines = [json.dumps(r, ensure_ascii=False,
                                             default=str) for r in kept]
                    with _LOCK:
                        tmp = path.with_suffix(".jsonl.tmp")
                        with open(tmp, "w", encoding="utf-8") as fh:
                            for ln in kept_lines:
                                fh.write(ln[:LINE_CAP] + "\n")
                        os.replace(tmp, path)
                        os.utime(path, (time.time(), time.time()))
                    _fts_drop_file(fname)
                    _fts_rebuild_from(fname, kept_lines)
                continue
            # nothing expired in the active file: leave it alone
            continue
        if not any_expired:
            # plain archive/rotated file with nothing to drop: compress it
            # once it aged past the compaction floor
            if not dry_run and not fname.endswith(".gz") \
                    and now - mtime > COMPACT_MIN_AGE_SEC:
                gz_name = "archive/" + os.path.basename(fname) + ".gz"
                gz_path = _data_file(gz_name)
                if gz_path is not None and not gz_path.exists():
                    _fts_drop_file(fname)
                    with gzip.open(gz_path, "wt",
                                   encoding="utf-8") as fh:
                        fh.write("\n".join(lines) + "\n")
                    path.unlink()
                    _fts_rebuild_from(gz_name, lines)
                    plan["archived_files"] += 1
                    plan["files"].append({"file": fname,
                                          "action": "compressed",
                                          "kept": len(kept)})
            continue
        # expired records in a rotated/archived file: compact to .gz
        plan["files"].append({"file": fname, "action": "compacted",
                              "removed": removed_here, "kept": len(kept)})
        plan["removed"] += sum(removed_here.values())
        plan["removed_bytes"] += removed_bytes
        for lvl, cnt in removed_here.items():
            plan["by_level"][lvl] = plan["by_level"].get(lvl, 0) + cnt
        if not dry_run:
            gz_name = "archive/" + os.path.basename(fname) + ".gz"
            gz_path = _data_file(gz_name)
            gz_lines = [json.dumps(r, ensure_ascii=False, default=str)
                        for r in kept]
            _fts_drop_file(fname)
            if kept and gz_path is not None:
                with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                    fh.write("\n".join(gz_lines) + "\n")
            path.unlink()
            if kept:
                _fts_rebuild_from(gz_name, gz_lines)
    # pass 2: the max_total_mb quota — oldest debug/info first (FIFO)
    corpus_files = []
    base = _data_file(".")
    if base is not None and base.exists():
        for pth in sorted(base.iterdir()):
            if pth.is_file() and pth.suffix == ".jsonl" \
                    and pth.name.startswith("events"):
                corpus_files.append((pth.name, pth))
    archive_dir = _data_file("archive")
    if archive_dir is not None and archive_dir.exists():
        for pth in sorted(archive_dir.iterdir(), key=lambda q: q.name):
            if pth.is_file() and pth.suffix in (".jsonl", ".gz"):
                corpus_files.append((f"archive/{pth.name}", pth))

    def corpus_size() -> int:
        total = 0
        for _, pth in corpus_files:
            try:
                total += pth.stat().st_size
            except OSError:
                continue
        return total

    if corpus_size() > max_bytes_quota:
        # prune the oldest plain files record-by-record (debug/info first)
        for fname, path in list(corpus_files):
            if corpus_size() <= max_bytes_quota:
                break
            if fname.endswith(".gz") or not path.exists():
                continue  # compacted history is final; archives age out
            lines = _read_all_lines(path)
            kept: list[dict] = []
            removed_here: dict[str, int] = {}
            for raw in lines:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                lvl = str(rec.get("level") or "info")
                if lvl in ("debug", "info") \
                        and not _is_protected(rec, protected) \
                        and corpus_size() > max_bytes_quota:
                    removed_here[lvl] = removed_here.get(lvl, 0) + 1
                    plan["quota_pruned"] += 1
                    continue
                kept.append(rec)
            if removed_here:
                plan["files"].append({"file": fname,
                                      "action": "quota_pruned",
                                      "removed": removed_here,
                                      "kept": len(kept)})
                if not dry_run:
                    gz_lines = [json.dumps(r, ensure_ascii=False,
                                           default=str) for r in kept]
                    if fname == FILE_ACTIVE:
                        with _LOCK:
                            tmp = path.with_suffix(".jsonl.tmp")
                            with open(tmp, "w", encoding="utf-8") as fh:
                                for ln in gz_lines:
                                    fh.write(ln[:LINE_CAP] + "\n")
                            os.replace(tmp, path)
                        _fts_drop_file(fname)
                        _fts_rebuild_from(fname, gz_lines)
                    else:
                        gz_name = "archive/" + os.path.basename(fname) + ".gz"
                        gz_path = _data_file(gz_name)
                        _fts_drop_file(fname)
                        if kept and gz_path is not None:
                            with gzip.open(gz_path, "wt",
                                           encoding="utf-8") as fh:
                                fh.write("\n".join(gz_lines) + "\n")
                        path.unlink()
                        if kept:
                            _fts_rebuild_from(gz_name, gz_lines)
    if not dry_run:
        _prune_archive_days()
        over = corpus_size() - max_bytes_quota
        plan["over_quota_bytes"] = max(0, over)
        plan["applied_at"] = _now()
        summary = {"records_removed": plan["removed"],
                   "bytes_removed": plan["removed_bytes"],
                   "by_level": plan["by_level"],
                   "quota_pruned": plan["quota_pruned"],
                   "files_touched": len(plan["files"]),
                   "files": [f["file"] for f in plan["files"]],
                   "protected_kept": plan["protected_kept"],
                   "source": "tarelgo-logs"}
        globals()["_GC_LAST"] = summary
        _kv_set("last_gc", json.dumps(summary, ensure_ascii=False))
        # the audit trail: own record + the bus event security-audit journals
        _write_record({"ts": _now(), "level": "info", "tag": "gc",
                       "agent": "", "sigil": "", "kind": "audit",
                       "run_id": None,
                       "msg": ("logs_pruned: %d record(s), %d bytes, "
                               "quota_pruned %d, protected_kept %d, "
                               "files %d" % (plan["removed"],
                                             plan["removed_bytes"],
                                             plan["quota_pruned"],
                                             plan["protected_kept"],
                                             len(plan["files"])))})
        try:
            CTX.event_emit(_PRUNED_EVENT, dict(summary))
        except Exception:  # noqa: BLE001 — the bus must not break the gc
            pass
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["gc"] = {"dry_run": dry_run, **plan}
    _store(run_ctx, "logs", merged)
    verb = "PLAN (nothing deleted)" if dry_run else "APPLIED"
    return True, (f"tarelgo-logs: gc {verb} — {plan['removed']} record(s) "
                  f"expired ({json.dumps(plan['by_level'])}), "
                  f"{plan['quota_pruned']} quota-pruned, "
                  f"{plan['protected_kept']} protected kept, "
                  f"{plan['archived_files']} file(s) compressed "
                  f"-> {{logs.gc}}")


def action_log_reindex(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Rebuild the FTS5 index from the files (active + rotated + .gz
    archives) -> {logs.reindex}. The healing tool: after a crash, a
    manual edit or an index-schema change this restores exact sync with
    the JSONL source of truth."""
    if not _FTS_OK:
        return False, ("tarelgo-logs: the FTS5 index is disabled (fts_index "
                       "off or no FTS5 in the system SQLite) — search runs "
                       "on the linear scan, nothing to reindex")
    max_files = _int_cfg("max_files", 3, 1, 9)
    with _LOCK:
        _FTS_DB.execute("DELETE FROM logs_fts")
        _FTS_DB.commit()
    added = 0
    files_done = 0
    # oldest first so the rowid order follows time
    base = _data_file("archive")
    if base is not None and base.exists():
        for p in sorted(base.iterdir()):
            if p.is_file() and p.suffix == ".gz":
                added += _fts_rebuild_from(f"archive/{p.name}",
                                           _read_gz_lines(p))
                files_done += 1
            elif p.is_file() and p.suffix == ".jsonl" \
                    and p.name.startswith(("events-", "archive-")):
                added += _fts_rebuild_from(f"archive/{p.name}",
                                           _read_all_lines(p))
                files_done += 1
    for name in _rotated_oldest_first(max_files):
        path = _data_file(name)
        if path is not None and path.exists():
            added += _fts_rebuild_from(name, _read_all_lines(path))
            files_done += 1
    active = _data_file(FILE_ACTIVE)
    if active is not None and active.exists():
        added += _fts_rebuild_from(FILE_ACTIVE, _read_all_lines(active))
        files_done += 1
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["reindex"] = {"rows": added, "files": files_done,
                         "stats": _fts_stats()}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: index rebuilt — {added} row(s) from "
                  f"{files_done} file(s) -> {{logs.reindex}}")


def on_load(ctx) -> None:
    global CTX, _BUS_SEEN, _BUS_SIGNAL, _SIGILS
    CTX = ctx
    _BUS_SEEN = 0
    _BUS_SIGNAL = 0
    _SIGILS = {}
    try:
        path = ctx.data_path(FILE_ACTIVE)
    except Exception as exc:  # noqa: BLE001 — fs trouble is a warning
        ctx.log("warn", f"tarelgo-logs loaded without a data dir: {exc}")
        path = "(unavailable)"
    _fts_open(ctx)
    if _FTS_OK:
        try:
            for row in _FTS_DB.execute(
                    "SELECT agent_id, sigil, class FROM sigils LIMIT ?",
                    (_SIGIL_CAP,)).fetchall():
                _SIGILS[row["agent_id"]] = (row["sigil"], row["class"])
        except Exception:  # noqa: BLE001 — an empty map rebuilds itself
            pass
    capture = _cfg("capture", "all")
    if capture not in CAPTURE_MODES:
        ctx.log("warn", f"tarelgo-logs: unknown capture '{capture[:16]}' — "
                        f"using 'all' (one of: {', '.join(CAPTURE_MODES)})")
        capture = CAPTURE_ALL
    subscribed = 0
    for name in _bus_targets(capture) + [_IDENTITY_EVENT]:
        try:
            if ctx.on_event(name, _on_bus_event):
                subscribed += 1
        except Exception:  # noqa: BLE001 — an undeclared event is a loud
            pass          # manifest bug, not a crash of the panel
    ctx.log("info", f"tarelgo-logs ready — file {path}; capture={capture} "
                    f"({subscribed} bus events subscribed); "
                    f"fts={'on' if _FTS_OK else 'scan-fallback'}; "
                    f"identity={len(_SIGILS)}")


def on_unload(ctx) -> None:
    global _FTS_DB, _FTS_OK
    if CTX is not None:
        ctx.log("info", "tarelgo-logs unloaded — log file kept on disk")
    if _FTS_DB is not None:
        try:
            _FTS_DB.close()
        except Exception:  # noqa: BLE001
            pass
    _FTS_DB = None
    _FTS_OK = False
