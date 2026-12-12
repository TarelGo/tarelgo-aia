"""TarelGo AIA — tarelgo-logs: structured JSONL logging for the pride.

Extended logging of everything the pride considers important — for the
ecosystem, for testing, for debugging. Trees write events; trees read them
back; the operator greps the file on the VPS with plain jq/grep.

    log_event  {level, tag, message}  — one JSONL line: {ts, level, tag,
                agent, run_id, msg}; {text} is interpolated into message
    log_mark   {message}              — info milestone tagged 'mark'
    log_tail   {n, min_level, tag}    — last entries -> {logs.text},
                {logs.count}
    log_stats  {}                     — counts by level, top tags, sizes
                -> {logs.stats}
    log_digest {hours, min_level, tag, max_chars, title}  — a compact
                human-readable digest of the last N hours -> {logs.digest}
                (counts by level, top tags, the latest warn/error lines).
                Pair it with the kernel's discourse_post_reply action in a
                scheduled patrol tree and the pride reports itself to
                Discourse once a day — zero network inside this plugin.

Storage is the plugin's PRIVATE data dir (kernel-jailed:
data/plugins/tarelgo-logs/). Every path goes through ctx.data_path(); a
tree cannot name a file at all — the layout is fixed by this plugin. The
active log rotates past `max_file_mb` into events.1.jsonl ... events.N.jsonl
(oldest dropped), so a chatty pride can never fill a small VPS disk.

Levels: debug(10) < info(20) < warn(30) < error(40). The `level` config
field filters what is WRITTEN (set debug while testing, info in
production). `echo_bell=1` additionally mirrors each event into the
kernel event bell via ctx.log() — useful while debugging a tree live.

No network, no secrets, no background threads, no new dependencies.
"""
import json
import os
import re
import threading
import time

CTX = None

FILE_ACTIVE = "events.jsonl"

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
LEVEL_ORDER = ["debug", "info", "warn", "error"]
TAG_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
MSG_CAP = 2_000           # per-event message cap (chars)
LINE_CAP = 4_000          # hard cap on one serialized line
TAIL_BYTES = 262_144      # read at most the last 256 KB when tailing
MAX_TAIL = 200            # max entries returned by log_tail
BELL_LEVEL = {"debug": "info", "info": "info", "warn": "warn",
              "error": "error"}

_LOCK = threading.Lock()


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
    """Active file + rotated files as ctx.data_path() names."""
    return [FILE_ACTIVE] + [f"events.{i}.jsonl" for i in
                            range(1, max_files + 1)]


def _append_line(path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line[:LINE_CAP] + "\n")


def _rotate_if_needed(path, max_bytes: int, max_files: int) -> bool:
    """Shift events.N -> events.N+1 when the active file outgrew its cap.
    Returns True when a rotation happened. Caller holds _LOCK."""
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
                dst.unlink()
            src.rename(dst)
    rotated = path.parent / "events.1.jsonl"
    if rotated.exists():
        rotated.unlink()
    path.rename(rotated)
    return True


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


# ---------------------------------------------------------------- actions
def action_log_event(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Write one structured event. Params: level, tag, message, text."""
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
    max_files = _int_cfg("max_files", 3, 1, 9)
    max_bytes = _int_cfg("max_file_mb", 5, 1, 50) * 1024 * 1024
    path = _data_file(FILE_ACTIVE)
    if path is None:
        return False, "tarelgo-logs: data dir unavailable (fs permission?)"
    with _LOCK:
        _rotate_if_needed(path, max_bytes, max_files)
        try:
            _append_line(path, json.dumps(rec, ensure_ascii=False))
        except OSError as exc:
            return False, f"tarelgo-logs: write failed: {exc}"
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


def _ts_epoch(raw) -> float:
    """Parse a record ts (ISO-like local time) to an epoch, 0.0 when bad."""
    try:
        return time.mktime(time.strptime(str(raw)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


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


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    try:
        path = ctx.data_path(FILE_ACTIVE)
        ctx.log("info", f"tarelgo-logs ready — writing {path}")
    except Exception as exc:  # noqa: BLE001 — fs trouble is a warning
        ctx.log("warn", f"tarelgo-logs loaded without a data dir: {exc}")


def on_unload(ctx) -> None:
    if CTX is not None:
        ctx.log("info", "tarelgo-logs unloaded — log file kept on disk")
