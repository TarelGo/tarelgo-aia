# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tarelgo-logs v1.2: the pride's flight recorder.

Everything the pride does, in ONE greppable place. v1.2 turns the plugin
from "trees write what they choose" into a full recorder:

  - BUS CAPTURE (new): the plugin subscribes to the kernel event bus and
    writes EVERY kernel event as a regular JSONL record (tag 'bus', the
    event name in 'ev', the capped payload in 'data'): every LLM call
    (provider, tokens, ms, failures, blocks), every tool/action call
    (started/finished/failed/blocked), every HITL approval, NEURO chat
    messages and the whole plugin lifecycle. Config `capture`:
      off    — only what trees write explicitly (v1.1 behaviour)
      errors — only failed/blocked calls and plugin failures
      all    — everything (default; recommended while testing)
    Records ride the same file, rotation and level filter as explicit
    ones, so log_tail / log_digest / log_search see the whole picture.

  - log_event  {level, tag, message}  — one explicit JSONL record
  - log_mark   {message}              — info milestone tagged 'mark'
  - log_tail   {n, min_level, tag}    — last entries -> {logs.text},
                {logs.count}
  - log_search (new) {q, hours, min_level, tag, agent, run_id, n,
                context} — substring search with filters and optional
                neighbouring lines per hit -> {logs.hits}
                ("every discourse failure yesterday", "the whole story
                of run 42").
  - log_stats  {}                     — counts by level, top tags
  - log_digest {hours, ...}           — the compact daily report
  - log_export (new) {hours, min_level, tag, agent, run_id, q, name}
                — copy the selected records into export-<name>.jsonl
                (one file, yours to download/archive before a wipe)
                -> {logs.export}
  - log_health (new) {}               — one-glance self-check: files and
                sizes, errors/warns in the last 24h, last error record,
                bus counters, capture/level settings -> {logs.health}
  - log_wipe   (new) {confirm}        — archive the whole event log into
                archive-<ts>.jsonl and start clean (refuses without
                confirm='yes') -> {logs.wipe}

Storage is the plugin's PRIVATE data dir (kernel-jailed:
data/plugins/tarelgo-logs/). Every path goes through ctx.data_path(); a
tree cannot name a file at all — the layout (events.jsonl, events.N.jsonl,
export-*.jsonl, archive-*.jsonl) is fixed by this plugin and export/
archive names are regex-checked. The active log rotates past `max_file_mb`
into events.1.jsonl ... events.N.jsonl (oldest dropped), so a chatty pride
can never fill a small VPS disk.

Levels: debug(10) < info(20) < warn(30) < error(40). The `level` config
filters what is WRITTEN — for explicit records AND bus records alike.
`echo_bell=1` mirrors explicit events into the kernel event bell (bus
records never ring the bell: the bell is for surprises, the file is for
history).

Bus handlers run INLINE in the emitter's thread (see aia/plugins/events.py)
— this one does nothing but one capped JSON append under a lock. A logging
failure can never break an emitter, and the recorder cannot recurse: it
writes a file, it never emits events.

No network, no secrets, no background threads, no new dependencies.
"""
import json
import os
import re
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
MSG_CAP = 2_000           # per-event message cap (chars)
LINE_CAP = 4_000          # hard cap on one serialized line
TAIL_BYTES = 262_144      # read at most the last 256 KB when tailing
MAX_TAIL = 200            # max entries returned by log_tail
BELL_LEVEL = {"debug": "info", "info": "info", "warn": "warn",
              "error": "error"}

_LOCK = threading.Lock()
_BUS_SEEN = 0             # bus records written since plugin load
_BUS_SIGNAL = 0           # bus warn/error records since plugin load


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


def _rotate_if_needed(path, max_bytes: int, max_files: int) -> bool:
    """Shift events.N -> events.N+1 when the active file outgrew its cap.
    The rotation that falls OUT of the active window (events.max_files)
    is not deleted: it moves into the fs-jailed archive/ directory as
    events-<timestamp>.jsonl (never deleted by default — see
    `archive_keep`). Returns True when a rotation happened. Caller holds
    _LOCK."""
    try:
        if os.path.getsize(path) < max_bytes:
            return False
    except OSError:
        return False
    for i in range(max_files - 1, 0, -1):
        src = path.parent / f"events.{i}.jsonl"
        dst = path.parent / f"events.{i + 1}.jsonl"
        if src.exists():
            if dst.exists():
                _archive_displaced(dst)  # archive, never delete
            src.rename(dst)
    path.rename(path.parent / "events.1.jsonl")
    return True


def _archive_displaced(rotated) -> None:
    """Move the rotation that fell out of the active window into archive/
    (kept forever by default; `archive_keep` > 0 is a deliberate cap)."""
    try:
        archive_dir = rotated.parent / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        rotated.rename(archive_dir / f"events-{stamp}.jsonl")
        _prune_archive(archive_dir)
    except OSError:
        pass  # archiving trouble must never block the active rotation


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


def _data_file(name: str):
    try:
        return CTX.data_path(name)
    except Exception:  # noqa: BLE001 — absent/unavailable file contributes 0
        return None


def _write_record(rec: dict) -> str | None:
    """Append one record (explicit or captured) with rotation under the
    lock. Returns an error string, or None on success."""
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
    with _LOCK:
        _rotate_if_needed(path, max_bytes, max_files)
        try:
            _append_line(path, line)
        except OSError as exc:
            return f"tarelgo-logs: write failed: {exc}"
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
    emitter's thread — one capped JSON append under the lock, nothing
    else. A failure here is swallowed: the emitter's work must always go
    on, and the recorder cannot recurse (it writes a file, never emits)."""
    global _BUS_SEEN, _BUS_SIGNAL
    try:
        if CTX is None or not isinstance(payload, dict):
            return
        capture = _cfg("capture", "all")
        if capture == CAPTURE_OFF:
            return
        event = str(payload.get("event") or "")
        if not event:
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
    """Write one explicit structured record. Params: level, tag, message,
    text."""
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
           "agent": agent, "run_id": run_id, "msg": msg[:MSG_CAP]}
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
    """Last N events -> {logs.text}, {logs.count}."""
    n = _int_param((params or {}).get("n"), 20, 1, MAX_TAIL)
    min_raw = str((params or {}).get("min_level") or "").strip().lower()
    min_num = _level_num(min_raw) if min_raw else 0
    if min_raw and min_num is None:
        return False, (f"tarelgo-logs: unknown min_level {min_raw[:16]!r} — "
                       f"one of: {', '.join(LEVEL_ORDER)}")
    tag_f = str((params or {}).get("tag") or "").strip()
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
        rec_num = _level_num(rec.get("level"))
        if min_num and rec_num is not None and rec_num < min_num:
            continue
        if tag_f and rec.get("tag") != tag_f:
            continue
        events.append(rec)
    picked = events[-n:]
    rendered = [f"{e.get('ts', '?')} {str(e.get('level', '?')).upper():5} "
                f"[{e.get('tag', '?')}] {e.get('msg', '')}"
                for e in picked]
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
    """Common read-side filters: hours (0 = unlimited), min_level, tag,
    agent, run_id, q. Returns (filters, error or None)."""
    f: dict = {}
    hours = _int_param(p.get("hours"), 0, 0, 8760)
    f["cutoff"] = (time.time() - hours * 3600) if hours else None
    min_raw = str(p.get("min_level") or "").strip().lower()
    if min_raw:
        num = _level_num(min_raw)
        if num is None:
            return {}, (f"unknown min_level {min_raw[:16]!r} — "
                        f"one of: {', '.join(LEVEL_ORDER)}")
        f["min_num"] = num
    f["tag"] = str(p.get("tag") or "").strip()
    f["agent"] = str(p.get("agent") or "").strip()
    rid = p.get("run_id")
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
    if f.get("min_num") and (_level_num(rec.get("level")) or 0) < f["min_num"]:
        return False
    if f.get("tag") and rec.get("tag") != f["tag"]:
        return False
    if f.get("agent") and str(rec.get("agent") or "") != f["agent"]:
        return False
    if "run_id" in f and rec.get("run_id") != f["run_id"]:
        return False
    if f.get("q") and f["q"] not in _haystack(rec):
        return False
    return True


def action_log_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Substring search with filters and context -> {logs.hits}.
    Params: q (REQUIRED), hours (0 = all), min_level, tag, agent, run_id,
    n (max hits, default 50), context (0-5 neighbouring lines per hit)."""
    p = dict(params or {})
    if not str(p.get("q") or "").strip():
        return False, ("tarelgo-logs: 'q' is required for log_search — "
                       "log_tail is for 'just the last N'")
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    n = _int_param(p.get("n"), 50, 1, 200)
    context = _int_param(p.get("context"), 0, 0, 5)
    max_files = _int_cfg("max_files", 3, 1, 9)
    records = _collect(max_files, TAIL_BYTES * 4)
    hit_idx = [i for i, rec in enumerate(records) if _keep(rec, f)]
    picked = hit_idx[-n:]
    picked_set = set(picked)
    want = set(picked_set)
    for i in picked:
        for j in range(max(0, i - context), min(len(records), i + context + 1)):
            want.add(j)
    lines = []
    for j in sorted(want):
        rec = records[j]
        prefix = f"#{j}" if j in picked_set else f"~#{j}"
        ev = f" ({rec.get('ev')})" if rec.get("ev") else ""
        lines.append(f"{prefix} {rec.get('ts', '?')} "
                     f"{str(rec.get('level', '?')).upper():5} "
                     f"[{rec.get('tag', '?')}]{ev} {rec.get('msg', '')}")
    matches = [records[i] for i in picked]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["hits"] = {"text": "\n".join(lines), "count": len(matches),
                      "query": str(p.get("q"))[:200], "matches": matches}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: {len(matches)} match(es) for "
                  f"{str(p.get('q'))[:40]!r} (scanned {len(records)}, "
                  f"context={context}) -> {{logs.hits}}")


def action_log_stats(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Counts by level, top tags and file sizes -> {logs.stats}."""
    max_files = _int_cfg("max_files", 3, 1, 9)
    by_level: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    total = 0
    files = []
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
    tags_top = sorted(by_tag.items(), key=lambda kv: -kv[1])[:10]
    stats = {"total": total, "by_level": by_level,
             "top_tags": [{"tag": t, "count": c} for t, c in tags_top],
             "files": files}
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["stats"] = stats
    _store(run_ctx, "logs", merged)
    top = ", ".join(f"{t}:{c}" for t, c in tags_top[:5]) or "none"
    if not total:
        return True, "tarelgo-logs: the log is empty so far"
    return True, (f"tarelgo-logs: {total} event(s) on disk "
                  f"(levels: {json.dumps(by_level)}; top tags: {top}) "
                  f"-> {{logs.stats}}")


def action_log_digest(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """A compact digest of the last N hours -> {logs.digest} (and
    {logs.digest.text} for templates). Counts by level, top tags and the
    latest notable (warn/error) lines — sized for a Discourse reply or a
    Telegram message. Read-only: touches exactly the same JSONL files."""
    p = params or {}
    hours = _int_param(p.get("hours"), 24, 1, 168)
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
                         f"(last {hours}h) — {len(window)} event(s) "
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
        lines_out.append(f"Nothing logged in the last {hours}h — "
                         "the pride is calm (or the log level eats it).")
    text = "\n".join(lines_out)[:max_chars]
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["digest"] = {"text": text, "count": len(window), "hours": hours,
                        "by_level": by_level,
                        "top_tags": [t for t, _ in tags_top]}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: digest of the last {hours}h — "
                  f"{len(window)} event(s) (scanned {scanned} lines), "
                  f"notable={len(notable)} -> {{logs.digest}}")


def action_log_export(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Copy the selected records into export-<name>.jsonl -> {logs.export}.
    Params: name (REQUIRED, 1-32 chars of a-z 0-9 _ -), hours (default 24,
    0 = all), min_level, tag, agent, run_id, q. The export file is OUTSIDE
    the rotation: yours to download over SSH and keep before a wipe."""
    p = dict(params or {})
    if p.get("hours") is None:
        p["hours"] = 24
    f, err = _filters_from(p)
    if err:
        return False, f"tarelgo-logs: {err}"
    name = str(p.get("name") or "").strip().lower()
    if not name:
        name = time.strftime("%Y%m%d-%H%M%S")
    if not EXPORT_NAME_RE.match(name):
        return False, ("tarelgo-logs: export 'name' must be 1-32 chars of "
                       "a-z 0-9 _ - (no dots, no slashes)")
    max_files = _int_cfg("max_files", 3, 1, 9)
    records = _collect(max_files, TAIL_BYTES * 4)
    kept = [r for r in records if _keep(r, f)]
    fname = f"export-{name}.jsonl"
    path = _data_file(fname)
    if path is None:
        return False, "tarelgo-logs: data dir unavailable (fs permission?)"
    try:
        with open(path, "w", encoding="utf-8") as fh:
            for rec in kept:
                try:
                    fh.write(json.dumps(rec, ensure_ascii=False)[:LINE_CAP]
                             + "\n")
                except (TypeError, ValueError):
                    continue
    except OSError as exc:
        return False, f"tarelgo-logs: export write failed: {exc}"
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["export"] = {"file": fname, "count": len(kept), "bytes": size}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: {len(kept)} event(s) exported to {fname} "
                  f"({size} bytes) -> {{logs.export}}")


def action_log_health(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """One-glance self-check -> {logs.health}: files and sizes, events
    seen, errors/warns in the last 24h, the last error record, bus
    counters, capture/level settings. The first thing a test session
    should run after a suspicious silence."""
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
    answers politely to a stray call is a wipe that deletes evidence."""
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
    merged = dict((run_ctx.get("vars") or {}).get("logs") or {})
    merged["wipe"] = {"archived": total, "file": archive_name}
    _store(run_ctx, "logs", merged)
    return True, (f"tarelgo-logs: wiped — {total} event(s) archived to "
                  f"{archive_name} -> {{logs.wipe}}")


def on_load(ctx) -> None:
    global CTX, _BUS_SEEN, _BUS_SIGNAL
    CTX = ctx
    _BUS_SEEN = 0
    _BUS_SIGNAL = 0
    try:
        path = ctx.data_path(FILE_ACTIVE)
    except Exception as exc:  # noqa: BLE001 — fs trouble is a warning
        ctx.log("warn", f"tarelgo-logs loaded without a data dir: {exc}")
        path = "(unavailable)"
    capture = _cfg("capture", "all")
    if capture not in CAPTURE_MODES:
        ctx.log("warn", f"tarelgo-logs: unknown capture '{capture[:16]}' — "
                        f"using 'all' (one of: {', '.join(CAPTURE_MODES)})")
        capture = CAPTURE_ALL
    subscribed = 0
    for name in _bus_targets(capture):
        try:
            if ctx.on_event(name, _on_bus_event):
                subscribed += 1
        except Exception:  # noqa: BLE001 — an undeclared event is a loud
            pass          # manifest bug, not a crash of the panel
    ctx.log("info", f"tarelgo-logs ready — file {path}; capture={capture} "
                    f"({subscribed} bus events subscribed)")


def on_unload(ctx) -> None:
    if CTX is not None:
        ctx.log("info", "tarelgo-logs unloaded — log file kept on disk")
