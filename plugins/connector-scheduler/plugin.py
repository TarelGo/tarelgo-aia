# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — connector-scheduler plugin v1.0.0 (Plugin API 2.x, free pack).

The anti-burst posting queue. Trails can already fire fb_post / ig_publish /
tt_publish_video / reels_publish at machine speed — which is exactly how a
pool of accounts gets flagged, throttled and banned. This plugin sits
BETWEEN the tree and the connectors:

    sched_enqueue (store the intent)
        -> pacing (per-account gap, per-platform hourly cap, per-account
           daily cap, quiet hours, jitter)
        -> sched_tick (called by Patrol, a trail, or the optional worker)
            -> approval gate (optional per-job HITL)
            -> REAL kernel task per release ({"act": "<connector action>",
               "params": {...}}) — the Journal carries the full trace
            -> retries with backoff, honest done/failed

Design, in the pack's fail-closed tradition:

  - Releases are REAL kernel tasks (ctx.tasks_submit), never direct calls:
    the kernel validates the tree, enforces the kill switch and quotas, and
    journals the run. The scheduler owns WHEN, the kernel owns HOW.
  - Pacing is enforced at RELEASE time, not enqueue time: a job is never
    executed earlier than the pacing rules allow, and deferrals are loud
    (custom.connector.sched.deferred with the reason).
  - Dedupe on (platform | account | action | params | dedupe_key): an
    identical job that is still pending/awaiting/in-flight REFUSES the
    enqueue (a second copy would double-post); an identical job that
    already completed inside the dedupe window is skipped quietly (idempotent
    trail retries). A different dedupe_key bypasses on purpose.
  - Optional per-job HITL (require_approval): the approval is requested
    when the job becomes DUE (not at enqueue — approvals have a TTL), and
    silence counts as REJECT, like every HITL door in AIA.
  - Queue cap (sched_queue_max, default 500) refuses loudly so a looping
    tree cannot fill the disk; finished rows are pruned after
    sched_keep_days (default 14).
  - Default working set is the connectors' WRITE actions only (fb_post,
    ig_publish, tt_publish_video, reels_publish, yt_publish_video,
    th_publish, x_publish, pin_create, li_post, ... — 1.1 adds the whole
    wave-4 platform set). sched_allow_actions
    widens or narrows it; "*" allows any action name (the kernel still
    validates the tree at release).

The queue lives in SQLite (WAL) inside the fs-jailed data dir — the same
pattern as notify-hub. An optional worker thread (sched_auto_tick, OFF by
default) releases due jobs every sched_tick_interval_sec without Patrol.

The intended Trail (see README):

    sched_enqueue {platform: "instagram", action: "ig_publish",
                   account: "main", params: {...}, run_at: "+2h"}
    ... and a Patrol binding whose tree is just sched_tick every 5 minutes.

The branding, in the pack tradition:
  TARELGO_SCHED_STAMP  "tarelgo:connector-scheduler:v1" — the greppable
                       stamp on every audit line (audit.jsonl in the fs jail)
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import sqlite3
import threading
import time
from contextlib import closing

PLUGIN_NAME = "connector-scheduler"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_SCHED_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"
EVENT_NS = "custom.connector.sched"            # custom.connector.sched.*
LOG_TAG = f"[{BRAND}:{PLUGIN_NAME}]"

DB_NAME = "queue.db"
AUDIT_FILE = "audit.jsonl"
AUDIT_LINE_CAP = 2000

PARAMS_JSON_CAP = 8000          # a tree body cap anyway
ACCOUNT_CAP = 80
ACTION_CAP = 60
GROUP_CAP = 60
DEDUPE_CAP = 120

# The connectors' WRITE actions per platform — the default working set.
# 1.1: the wave-4 connectors join (youtube/threads/x/pinterest/linkedin).
DEFAULT_ALLOWED = {
    "facebook": ["fb_post", "fb_reply", "fb_send_message"],
    "instagram": ["ig_publish", "ig_reply_comment", "ig_send_dm",
                  "ig_hide_comment", "ig_delete_comment"],
    "tiktok": ["tt_publish_video", "tt_publish_photo", "tt_comment",
               "tt_like", "tt_unlike", "tt_follow", "tt_unfollow"],
    "reels": ["reels_publish", "reels_reply_comment", "reels_like",
              "reels_unlike", "reels_hide_comment", "reels_delete_comment"],
    "dolphin": ["dolphin_start", "dolphin_stop", "dolphin_profile_create"],
    "youtube": ["yt_publish_video", "yt_reply_comment", "yt_post_comment",
                "yt_set_moderation"],
    "threads": ["th_publish", "th_reply", "th_hide"],
    "x": ["x_publish", "x_reply", "x_like", "x_unlike", "x_retweet",
          "x_unretweet", "x_follow", "x_unfollow", "x_delete_post"],
    "pinterest": ["pin_create", "pin_delete"],
    "linkedin": ["li_post", "li_post_org", "li_comment", "li_post_delete"],
}
PLATFORMS = tuple(DEFAULT_ALLOWED)

STATUSES = ("pending", "awaiting_approval", "in_flight", "done", "failed",
            "cancelled")
ACTIVE_STATUSES = ("pending", "awaiting_approval", "in_flight")

_lock = threading.Lock()
_stop = threading.Event()
_thread = None

TASK_ID_RE = re.compile(r"#\s*(\d+)")
INT_RE = re.compile(r"(\d+)")


# ---------------------------------------------------------------------------
# Tiny helpers
# ---------------------------------------------------------------------------
def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return (data if len(json.dumps(data, ensure_ascii=False)) <= limit
                else {"clipped": True})
    except Exception:  # noqa: BLE001
        return {}


def _as_bool(value, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _now() -> float:
    return time.time()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else ""


def _local_date(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts else _now()))


def _scrub(text: str) -> str:
    return _clip(text, 300)


# ---------------------------------------------------------------------------
# Context + audit hub (pack tradition: one brand hub)
# ---------------------------------------------------------------------------
class TarelgoHub:
    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.log_tag = LOG_TAG
        self.stats = {"enqueued": 0, "released": 0, "done": 0, "failed": 0,
                      "cancelled": 0, "deferred": 0, "approvals": 0,
                      "dedupe_skipped": 0, "ticks": 0}

    def bind(self, ctx) -> None:
        self.ctx = ctx

    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(float(self.cfg(key, str(default))))
        except Exception:  # noqa: BLE001
            value = default
        return max(lo, min(hi, value))

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_SCHED_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path(AUDIT_FILE), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False)[:AUDIT_LINE_CAP]
                         + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{EVENT_NS}.{name}",
                                    _clip_obj(data, 2000))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Queue storage (SQLite WAL inside the fs jail — the notify-hub pattern)
# ---------------------------------------------------------------------------
def _db() -> sqlite3.Connection:
    con = sqlite3.connect(TARELGO.ctx.data_path(DB_NAME), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _init_db() -> None:
    with closing(_db()) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS jobs("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " created_ts TEXT DEFAULT (datetime('now')), platform TEXT,"
            " account TEXT DEFAULT '', action TEXT, params_json TEXT DEFAULT '',"
            " priority INTEGER DEFAULT 0, group_tag TEXT DEFAULT '',"
            " not_before REAL, released_at REAL, released_date TEXT DEFAULT '',"
            " task_id INTEGER DEFAULT 0, approval_id INTEGER DEFAULT 0,"
            " require_approval INTEGER DEFAULT 0,"
            " attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 0,"
            " status TEXT DEFAULT 'pending',"
            " last_error TEXT DEFAULT '', result TEXT DEFAULT '',"
            " dedupe TEXT DEFAULT '')")
        con.execute("CREATE INDEX IF NOT EXISTS idx_job_status "
                    "ON jobs(status, not_before)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_job_pacing "
                    "ON jobs(platform, account, released_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_job_group "
                    "ON jobs(group_tag)")
        con.execute(
            "CREATE TABLE IF NOT EXISTS dedupe("
            " hash TEXT PRIMARY KEY, ts TEXT, job_id INTEGER)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_dedupe_ts ON dedupe(ts)")


def _dedupe_hash(platform: str, account: str, action: str,
                 params_json: str, dedupe_key: str) -> str:
    basis = f"{platform}|{account}|{action}|{params_json}|{dedupe_key}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Config-derived rules
# ---------------------------------------------------------------------------
def _allowed_actions(platform: str) -> tuple[set, str]:
    """(allowed set, mode) — mode: 'default' | 'any' | 'custom'."""
    raw = TARELGO.cfg("sched_allow_actions", "")
    if not raw:
        return set(DEFAULT_ALLOWED.get(platform) or []), "default"
    if raw.strip() == "*":
        return set(), "any"
    items = {a.strip() for a in raw.split(",") if a.strip()}
    return items, "custom"


def _quiet_hours() -> tuple[int, int] | None:
    """'23:00-07:00' -> (start_min, end_min); None = off / unparsable."""
    raw = TARELGO.cfg("sched_quiet_hours", "")
    m = re.match(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", raw.strip())
    if not m:
        return None
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None
    return h1 * 60 + m1, h2 * 60 + m2


def _in_quiet_hours(now: float) -> float:
    """Return the epoch when quiet hours end, or 0 if we are not inside.
    Overnight windows (23:00-07:00) work: 'inside' spans midnight."""
    q = _quiet_hours()
    if not q:
        return 0.0
    start, end = q
    lt = time.localtime(now)
    cur = lt.tm_hour * 60 + lt.tm_min
    if start == end:
        return 0.0
    inside = (start <= cur < end if start < end
              else cur >= start or cur < end)
    if not inside:
        return 0.0
    # epoch of the NEXT time the clock hits `end` minutes (local wall clock)
    day_start = now - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    end_ts = day_start + end * 60
    if end_ts <= now:
        end_ts += 86400
    return end_ts


def _parse_run_at(raw: str) -> tuple[float, str]:
    """User-friendly run_at: '' / '+30m' / '+2h' / '+1d' / 'HH:MM' /
    'YYYY-MM-DD HH:MM' (or ISO with 'T'). Local server time. Returns
    (epoch, err)."""
    raw = str(raw or "").strip()
    if not raw:
        return _now(), ""
    m = re.match(r"^\+(\d+)\s*([mhd])$", raw.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return _now() + n * {"m": 60, "h": 3600, "d": 86400}[unit], ""
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            return 0.0, f"bad time-of-day '{raw}' (HH:MM expected)"
        lt = time.localtime()
        ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
        if ts <= _now():
            ts += 86400
        return ts, ""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S"):
        try:
            ts = time.mktime(time.strptime(raw, fmt))
            return ts, ""
        except ValueError:
            continue
    try:
        ts = float(raw)
        if ts > 10_000_000_000:      # epoch milliseconds, be kind
            ts = ts / 1000.0
        return ts, ""
    except ValueError:
        return 0.0, (f"cannot parse run_at '{_clip(raw, 40)}' — use '', "
                     "'+30m', '+2h', '18:45' or '2027-01-05 09:30'")


# ---------------------------------------------------------------------------
# Agent pick (pack pattern, same as connector-guard)
# ---------------------------------------------------------------------------
def _pick_agent() -> tuple[int | None, str]:
    raw = TARELGO.cfg("sched_default_agent_id", "")
    if raw:
        try:
            return int(raw), ""
        except (TypeError, ValueError):
            pass
    try:
        rows = TARELGO.ctx.pride_list() or []
    except Exception as exc:  # noqa: BLE001
        return None, f"pride_list unavailable: {type(exc).__name__}"
    active = [r for r in rows if str(r.get("status") or "") == "active"]
    workers = [r for r in active
               if str(r.get("breed") or "").lower() == "aiki"]
    for row in workers + active:
        try:
            return int(row["id"]), ""
        except (TypeError, ValueError, KeyError):
            continue
    return None, "no active agent in the pride — set sched_default_agent_id"


# ---------------------------------------------------------------------------
# Pacing
# ---------------------------------------------------------------------------
def _pacing_defer(job: dict, now: float) -> tuple[float, str]:
    """The pacing ladder. Returns (defer_to_epoch, reason); defer_to <= now
    means the job may release."""
    # 1. quiet hours (window in server-local time)
    quiet_end = _in_quiet_hours(now)
    if quiet_end:
        return quiet_end + _jitter(), "quiet hours"
    # 2. per-platform hourly cap
    hourly = TARELGO.cfg_int("sched_hourly_cap", 6, 1, 1000)
    with closing(_db()) as con:
        n = con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE platform=? AND released_at>=? "
            "AND status IN ('in_flight','done','failed')",
            [job["platform"], now - 3600]).fetchone()["c"]
    if n >= hourly:
        next_hour = (int(now) // 3600 + 1) * 3600
        return next_hour + _jitter(), f"platform hourly cap ({n}/{hourly}/h)"
    # 3. per-platform+account daily cap
    daily = TARELGO.cfg_int("sched_daily_cap", 24, 1, 1000)
    today = _local_date(now)
    with closing(_db()) as con:
        n = con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE platform=? AND account=? AND "
            "released_date=? AND status IN ('in_flight','done','failed')",
            [job["platform"], job["account"], today]).fetchone()["c"]
    if n >= daily:
        # tomorrow 00:05 SERVER-LOCAL: local midnight + one day + 5 minutes
        lt = time.localtime(now)
        day_start = now - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
        tomorrow = day_start + 86400 + 5 * 60
        return tomorrow + _jitter(), f"account daily cap ({n}/{daily}/day)"
    # 4. per-platform+account minimum gap (+ deterministic-ish jitter)
    gap = TARELGO.cfg_int("sched_min_gap_sec", 900, 0, 86400)
    if gap:
        with closing(_db()) as con:
            row = con.execute(
                "SELECT released_at FROM jobs WHERE platform=? AND account=? "
                "AND released_at IS NOT NULL AND status IN "
                "('in_flight','done','failed') ORDER BY released_at DESC "
                "LIMIT 1", [job["platform"], job["account"]]).fetchone()
        if row:
            last = float(row["released_at"] or 0)
            earliest = last + gap
            if now < earliest:
                return earliest + _jitter(), (
                    f"min gap {gap}s since previous release of this account")
    return 0.0, ""


def _jitter() -> float:
    cap = TARELGO.cfg_int("sched_jitter_sec", 45, 0, 3600)
    return random.uniform(0, cap) if cap else 0.0


# ---------------------------------------------------------------------------
# Release + finalize
# ---------------------------------------------------------------------------
def _release_job(job: dict, now: float) -> tuple[str, str]:
    """Turn one due job into a REAL kernel task (or an approval request).
    Returns (kind, detail): kind is 'released' | 'approval' | 'deferred'."""
    action = job["action"]
    try:
        params = json.loads(job["params_json"] or "{}")
    except ValueError:
        params = {}
    if not isinstance(params, dict):
        params = {}
    tree = {"act": action, "params": params}
    name = f"sched #{job['id']} {action} -> {job['platform']}" \
           f"/{job['account'] or '-'}"
    if job["require_approval"] and not job["approval_id"]:
        try:
            approval_id = TARELGO.ctx.approval_request(
                f"[connector-scheduler] release job #{job['id']} — "
                f"{action} on {job['platform']}"
                f"/{job['account'] or '-'}? Params: "
                f"{_clip(job['params_json'], 200)}", 24)
        except Exception as exc:  # noqa: BLE001 — refusals are results
            _defer(job["id"], now + 300,
                   f"approval request refused: {type(exc).__name__}")
            return "deferred", "approval refused"
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET status='awaiting_approval', "
                        "approval_id=?, last_error='' WHERE id=?",
                        [int(approval_id), job["id"]])
        TARELGO.stats["approvals"] += 1
        TARELGO.audit("job.approval_requested", job=job["id"],
                      approval=approval_id)
        TARELGO.emit("approval_requested",
                     {"id": job["id"], "approval_id": approval_id,
                      "action": action, "platform": job["platform"]})
        return "approval", f"approval #{approval_id} requested"
    agent_id, err = _pick_agent()
    if err:
        _defer(job["id"], now + 300, f"no agent yet ({err})")
        return "deferred", err
    try:
        ok, detail = TARELGO.ctx.tasks_submit(agent_id, name[:120], tree)
    except Exception as exc:  # noqa: BLE001 — quota/kill switch are results
        ok, detail = False, f"{type(exc).__name__}: {_clip(exc, 150)}"
    TARELGO.audit("job.submit", job=job["id"], action=action,
                  ok=bool(ok), detail=_clip(detail, 160))
    if not ok:
        _defer(job["id"], now + 120, f"kernel refused the task: {_clip(detail, 120)}")
        return "deferred", _clip(detail, 160)
    m = TASK_ID_RE.search(str(detail)) or INT_RE.search(str(detail))
    task_id = int(m.group(1)) if m else 0
    with closing(_db()) as con, con:
        con.execute("UPDATE jobs SET status='in_flight', task_id=?, "
                    "released_at=?, released_date=?, last_error='' "
                    "WHERE id=?",
                    [task_id, now, _local_date(now), job["id"]])
    TARELGO.stats["released"] += 1
    TARELGO.emit("released", {"id": job["id"], "action": action,
                              "platform": job["platform"],
                              "account": job["account"],
                              "task_id": task_id})
    TARELGO.log("info", f"job #{job['id']} released -> task #{task_id} "
                        f"({action} on {job['platform']}"
                        f"/{job['account'] or '-'}")
    return "released", f"released as task #{task_id}"


def _defer(job_id: int, when: float, reason: str) -> None:
    with closing(_db()) as con, con:
        con.execute("UPDATE jobs SET not_before=?, last_error=? "
                    "WHERE id=? AND status IN ('pending','awaiting_approval')",
                    [when, _clip(reason, 200), job_id])
    TARELGO.stats["deferred"] += 1
    TARELGO.audit("job.deferred", job=job_id, when=_iso(when), reason=_clip(reason, 120))
    TARELGO.emit("deferred", {"id": job_id, "reason": _clip(reason, 120),
                              "not_before": _iso(when)})


def _finalize_one(job: dict) -> str:
    """Poll ONE in-flight job through ctx.tasks_status and settle it.
    Returns 'done' | 'failed' | 'retry' | 'waiting' | 'in_flight'."""
    task_id = job["task_id"] or 0
    if not task_id:
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET status='failed', "
                        "last_error='task id missing after submit' WHERE id=?",
                        [job["id"]])
        return "failed"
    try:
        res = TARELGO.ctx.tasks_status(task_id, limit=1)
    except Exception as exc:  # noqa: BLE001 — kernel trouble is data
        TARELGO.audit("job.poll_error", job=job["id"],
                      error=f"{type(exc).__name__}: {_clip(exc, 120)}")
        return "in_flight"
    if not isinstance(res, dict) or not res.get("ok"):
        err = _clip((res or {}).get("error") if isinstance(res, dict) else "",
                    120)
        if "not found" in err.lower():
            _settle_failure(job, f"kernel task #{task_id} vanished")
            return "failed"
        return "in_flight"
    runs = res.get("runs") or []
    if not runs:
        return "in_flight"
    run = runs[0]
    status = str(run.get("status") or "")
    if status == "ok":
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET status='done', result=?, "
                        "last_error='' WHERE id=?",
                        [_clip(f"run #{run.get('id')} finished ok", 200),
                         job["id"]])
        TARELGO.stats["done"] += 1
        TARELGO.audit("job.done", job=job["id"], task=task_id)
        TARELGO.emit("done", {"id": job["id"], "action": job["action"],
                              "platform": job["platform"],
                              "account": job["account"]})
        return "done"
    if status in ("fail", "error"):
        return _settle_failure(job, _clip(run.get("error")
                                          or "run failed", 200))
    if status == "waiting":
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET last_error=? WHERE id=?",
                        ["run paused for a human verdict inside the tree",
                         job["id"]])
        return "waiting"
    return "in_flight"


def _settle_failure(job: dict, error: str) -> str:
    attempts = int(job["attempts"] or 0) + 1
    max_attempts = int(job["max_attempts"] or
                       TARELGO.cfg_int("sched_max_attempts", 3, 1, 20))
    if attempts < max_attempts:
        backoff = TARELGO.cfg_int("sched_retry_backoff_sec", 300, 5, 86400)
        when = _now() + backoff * attempts + _jitter()
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET status='pending', attempts=?, "
                        "not_before=?, last_error=? WHERE id=?",
                        [attempts, when, _clip(error, 200), job["id"]])
        TARELGO.audit("job.retry", job=job["id"], attempt=attempts,
                      of=max_attempts, error=_clip(error, 140))
        TARELGO.emit("deferred", {"id": job["id"],
                                  "reason": f"retry {attempts}/{max_attempts}: "
                                            f"{_clip(error, 80)}",
                                  "not_before": _iso(when)})
        TARELGO.log("warn", f"job #{job['id']} failed (attempt {attempts}/"
                            f"{max_attempts}), retry at {_iso(when)}: "
                            f"{_scrub(error)}")
        return "retry"
    with closing(_db()) as con, con:
        con.execute("UPDATE jobs SET status='failed', attempts=?, "
                    "last_error=? WHERE id=?",
                    [attempts, _clip(error, 200), job["id"]])
    TARELGO.stats["failed"] += 1
    TARELGO.audit("job.failed", job=job["id"], attempts=attempts,
                  error=_clip(error, 160))
    TARELGO.emit("failed", {"id": job["id"], "action": job["action"],
                            "platform": job["platform"],
                            "attempts": attempts,
                            "error": _clip(error, 140)})
    TARELGO.log("error", f"job #{job['id']} FAILED after {attempts} "
                         f"attempt(s): {_scrub(error)}")
    return "failed"


def _resolve_approvals(now: float) -> int:
    """Poll awaiting_approval jobs: approved -> back to pending (due now);
    rejected/missing (TTL silence) -> cancelled. Silence never approves."""
    settled = 0
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT id, approval_id, action, platform, account FROM jobs "
            "WHERE status='awaiting_approval' ORDER BY id").fetchall()]
    for row in rows:
        try:
            verdict = TARELGO.ctx.approval_result(row["approval_id"])
        except Exception as exc:  # noqa: BLE001
            TARELGO.audit("job.approval_poll_error", job=row["id"],
                          error=_clip(f"{type(exc).__name__}: {exc}", 120))
            continue
        if verdict == "approved":
            with closing(_db()) as con, con:
                con.execute("UPDATE jobs SET status='pending', not_before=?, "
                            "last_error='' WHERE id=?", [now, row["id"]])
            TARELGO.audit("job.approved", job=row["id"])
            settled += 1
        elif verdict in ("rejected", "missing"):
            with closing(_db()) as con, con:
                con.execute("UPDATE jobs SET status='cancelled', last_error=? "
                            "WHERE id=?",
                            ["approval "
                             f"{row['approval_id']}: {verdict} (silence "
                             "never approves)", row["id"]])
            TARELGO.stats["cancelled"] += 1
            TARELGO.audit("job.cancelled", job=row["id"], reason=verdict)
            TARELGO.emit("cancelled", {"id": row["id"], "reason": verdict})
            settled += 1
    return settled


def _prune() -> None:
    keep_days = TARELGO.cfg_int("sched_keep_days", 14, 1, 365)
    cut = time.strftime("%Y-%m-%dT%H:%M:%S",
                        time.localtime(_now() - keep_days * 86400))
    with closing(_db()) as con, con:
        con.execute("DELETE FROM jobs WHERE status IN ('done','failed',"
                    "'cancelled') AND created_ts < ?", [cut])
        con.execute("DELETE FROM dedupe WHERE ts < ?",
                    [time.strftime("%Y-%m-%dT%H:%M:%S",
                                   time.localtime(_now() -
                                                  30 * 86400))])


# ---------------------------------------------------------------------------
# The tick
# ---------------------------------------------------------------------------
def tick_impl(max_jobs: int | None = None) -> dict:
    """One worker sweep: finalize in-flight, resolve approvals, release due
    jobs (paced), prune. Returns a summary dict (also good for run vars)."""
    now = _now()
    budget_s = TARELGO.cfg_int("sched_tick_budget_sec", 15, 1, 19)
    t0 = time.time()
    summary = {"finalized_done": 0, "finalized_failed": 0, "retried": 0,
               "approvals_settled": 0, "approvals_requested": 0,
               "released": 0, "deferred_now": 0,
               "in_flight": 0, "next_release": ""}
    # 1. finalize in-flight
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM jobs WHERE status='in_flight' ORDER BY id"
            ).fetchall()]
    for job in rows:
        outcome = _finalize_one(job)
        if outcome == "done":
            summary["finalized_done"] += 1
        elif outcome == "failed":
            summary["finalized_failed"] += 1
        elif outcome == "retry":
            summary["retried"] += 1
        elif outcome == "in_flight":
            summary["in_flight"] += 1
        if time.time() - t0 > budget_s:
            break
    # 2. approvals
    summary["approvals_settled"] = _resolve_approvals(now)
    # 3. release due jobs (paced)
    cap = max_jobs if max_jobs else TARELGO.cfg_int("sched_tick_max_jobs", 1, 1, 25)
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM jobs WHERE status='pending' AND not_before<=? "
            "ORDER BY priority DESC, id ASC LIMIT ?", [now, cap * 5]).fetchall()]
    for job in rows:
        if summary["released"] >= cap:
            break
        if time.time() - t0 > budget_s:
            TARELGO.log("warn", "tick budget reached — the rest waits for "
                                "the next tick")
            break
        defer_to, reason = _pacing_defer(job, now)
        if defer_to > now:
            _defer(job["id"], defer_to, reason)
            summary["deferred_now"] += 1
            continue
        ok, _detail = _release_job(job, now)
        if ok == "released":
            summary["released"] += 1
        elif ok == "approval":
            summary["approvals_requested"] = summary.get("approvals_requested", 0) + 1
        else:
            # _release_job defers loudly on every refusal path
            summary["deferred_now"] += 1
    # 4. housekeeping
    _prune()
    with closing(_db()) as con:
        nxt = con.execute("SELECT MIN(not_before) n FROM jobs WHERE "
                          "status='pending'").fetchone()["n"]
    summary["next_release"] = _iso(nxt) if nxt else ""
    TARELGO.stats["ticks"] += 1
    return summary


def _worker_loop() -> None:
    while not _stop.is_set():
        try:
            tick_impl()
        except Exception as exc:  # noqa: BLE001 — the worker never dies
            TARELGO.log("error", f"tick failed: {type(exc).__name__}: "
                                 f"{_clip(exc, 160)}")
        _stop.wait(max(5, TARELGO.cfg_int("sched_tick_interval_sec", 60, 5, 86400)))


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    global _stop, _thread
    TARELGO.bind(ctx)
    _stop = threading.Event()
    _init_db()
    auto = _as_bool(TARELGO.cfg("sched_auto_tick", ""), False)
    if auto:
        _thread = threading.Thread(target=_worker_loop,
                                   name="aia-plugin-connector-scheduler",
                                   daemon=True)
        _thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — "
                    f"pacing: gap {TARELGO.cfg_int('sched_min_gap_sec', 900, 0, 86400)}s, "
                    f"{TARELGO.cfg_int('sched_hourly_cap', 6, 1, 1000)}/h/platform, "
                    f"{TARELGO.cfg_int('sched_daily_cap', 24, 1, 1000)}/day/account, "
                    f"quiet hours '{TARELGO.cfg('sched_quiet_hours', '') or 'off'}', "
                    f"jitter {TARELGO.cfg_int('sched_jitter_sec', 45, 0, 3600)}s"
                    + ("; AUTO-TICK worker ON"
                       if auto else "; auto-tick off (drive it with Patrol or sched_tick)"))


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=5)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — worker stopped, "
                    "queue keeps its state")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def action_sched_enqueue(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `sched_enqueue`: {platform, action, params, account?,
    run_at?, priority?, group?, require_approval?, max_attempts?,
    dedupe_key?} — store one paced posting intent."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    platform = str(params.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        return False, (f"unknown platform '{_clip(platform, 30)}' — known: "
                       + ", ".join(PLATFORMS))
    action = str(params.get("action") or "").strip()
    if not action:
        return False, "which connector action? e.g. ig_publish"
    allowed, mode = _allowed_actions(platform)
    if mode == "default" and action not in allowed:
        return False, (f"'{action}' is not in the default working set for "
                       f"{platform} ({', '.join(sorted(allowed))}) — widen "
                       "sched_allow_actions if you know what you are doing")
    if mode == "custom" and action not in allowed:
        return False, f"'{action}' is not in sched_allow_actions"
    account = _clip(params.get("account"), ACCOUNT_CAP)
    group = _clip(params.get("group"), GROUP_CAP)
    dedupe_key = _clip(params.get("dedupe_key"), DEDUPE_CAP)
    job_params = params.get("params")
    if not isinstance(job_params, dict):
        job_params = {}
    try:
        params_json = json.dumps(job_params, ensure_ascii=False,
                                 sort_keys=True)
    except (TypeError, ValueError):
        return False, "params must be a JSON object"
    if len(params_json) > PARAMS_JSON_CAP:
        return False, (f"params too large ({len(params_json)} > "
                       f"{PARAMS_JSON_CAP} chars)")
    run_at, err = _parse_run_at(params.get("run_at"))
    if err:
        return False, err
    try:
        priority = max(0, min(99, int(params.get("priority") or 0)))
    except (TypeError, ValueError):
        priority = 0
    try:
        max_attempts = max(1, min(20, int(params.get("max_attempts") or
                                         TARELGO.cfg_int("sched_max_attempts",
                                                         3, 1, 20))))
    except (TypeError, ValueError):
        max_attempts = 3
    require_approval = 1 if _as_bool(params.get("require_approval")) else 0
    # queue cap
    with closing(_db()) as con:
        active = con.execute(
            f"SELECT COUNT(*) c FROM jobs WHERE status IN "
            f"({','.join('?' * len(ACTIVE_STATUSES))})",
            list(ACTIVE_STATUSES)).fetchone()["c"]
    cap = TARELGO.cfg_int("sched_queue_max", 500, 1, 20000)
    if active >= cap:
        return False, (f"queue is full ({active}/{cap}) — refusing to "
                       "enqueue; drain it with sched_queue / sched_cancel")
    # dedupe (pending duplicate refuses; completed duplicate skips quietly)
    window_h = TARELGO.cfg_int("sched_dedupe_hours", 24, 0, 720)
    h = _dedupe_hash(platform, account, action, params_json, dedupe_key)
    if window_h:
        cut = time.strftime("%Y-%m-%dT%H:%M:%S",
                            time.localtime(_now() - window_h * 3600))
        with closing(_db()) as con:
            row = con.execute("SELECT d.job_id, d.ts, j.status FROM dedupe d "
                              "LEFT JOIN jobs j ON j.id=d.job_id "
                              "WHERE d.hash=? AND d.ts>=?",
                              [h, cut]).fetchone()
        if row:
            status = str(row["status"] or "gone")
            if status in ACTIVE_STATUSES:
                return False, (f"identical job #{row['job_id']} is still "
                               f"{status} — a second copy would double-post; "
                               "cancel it or pass a different dedupe_key")
            if status == "done":
                TARELGO.stats["dedupe_skipped"] += 1
                return True, (f"skipped duplicate of completed job "
                              f"#{row['job_id']} (from {row['ts']}, dedupe "
                              "window) — pass a different dedupe_key to "
                              "post the same content again")
            # failed / cancelled / row vanished — release the old hash
            with closing(_db()) as con, con:
                con.execute("DELETE FROM dedupe WHERE hash=?", [h])
    now = _now()
    if run_at < now:
        run_at = now
    with closing(_db()) as con, con:
        cur = con.execute(
            "INSERT INTO jobs(platform, account, action, params_json, "
            "priority, group_tag, not_before, require_approval, "
            "max_attempts, dedupe) VALUES(?,?,?,?,?,?,?,?,?,?)",
            [platform, account, action, params_json, priority, group,
             run_at, require_approval, max_attempts, h])
        job_id = cur.lastrowid
        con.execute("INSERT INTO dedupe(hash, ts, job_id) VALUES(?,?,?)",
                    [h, time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(now)), job_id])
    TARELGO.stats["enqueued"] += 1
    TARELGO.audit("job.enqueued", job=job_id, platform=platform,
                  account=account, action=action, run_at=_iso(run_at),
                  require_approval=bool(require_approval))
    TARELGO.emit("enqueued", {"id": job_id, "platform": platform,
                              "account": account, "action": action,
                              "run_at": _iso(run_at),
                              "require_approval": bool(require_approval)})
    TARELGO.log("info", f"job #{job_id} enqueued: {action} on "
                        f"{platform}/{account or '-'} at {_iso(run_at)}"
                        + (" (needs approval)" if require_approval else ""))
    try:
        run_ctx.setdefault("vars", {})["sched"] = {
            "job_id": job_id, "platform": platform, "account": account,
            "action": action, "run_at": _iso(run_at)}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"job #{job_id} enqueued ({action} on {platform}"
                  f"/{account or '-'}, release at {_iso(run_at)})"
                  + (" — approval will be requested when due"
                     if require_approval else ""))


def action_sched_tick(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `sched_tick`: one worker sweep — finalize in-flight,
    settle approvals, release due jobs (paced). Patrol-friendly."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    try:
        max_jobs = max(1, min(25, int(params.get("max_jobs") or 0) or
                              TARELGO.cfg_int("sched_tick_max_jobs", 1, 1, 25)))
    except (TypeError, ValueError):
        max_jobs = TARELGO.cfg_int("sched_tick_max_jobs", 1, 1, 25)
    with _lock:
        summary = tick_impl(max_jobs)
    try:
        run_ctx.setdefault("vars", {})["sched"] = {"tick": summary}
    except Exception:  # noqa: BLE001
        pass
    text = (f"released {summary['released']}, done "
            f"{summary['finalized_done']}, failed "
            f"{summary['finalized_failed']}, retried {summary['retried']}, "
            f"deferred {summary['deferred_now']}, in flight "
            f"{summary['in_flight']}, approvals settled "
            f"{summary['approvals_settled']}"
            + (f", next release {summary['next_release']}"
               if summary["next_release"] else ""))
    return True, f"sched tick — {text}"


def action_sched_queue(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `sched_queue`: {status?, platform?, limit?} — the queue
    rows (newest first) into {sched.queue}."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    status = str(params.get("status") or "").strip().lower()
    platform = str(params.get("platform") or "").strip().lower()
    try:
        limit = max(1, min(200, int(params.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    q = "SELECT * FROM jobs"
    conds, args = [], []
    if status in STATUSES:
        conds.append("status=?")
        args.append(status)
    if platform:
        conds.append("platform=?")
        args.append(platform)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(q, args).fetchall()]
    for r in rows:
        r["not_before_iso"] = _iso(r.get("not_before") or 0)
        r["released_at_iso"] = _iso(r.get("released_at") or 0)
        r.pop("dedupe", None)
    try:
        run_ctx.setdefault("vars", {})["sched"] = {"queue": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"#{r['id']} [{r['status']}] {r['platform']}/{r['account'] or '-'} "
             f"{r['action']} pri={r['priority']} at={r['not_before_iso']}"
             + (f" err={_clip(r['last_error'], 60)}"
                if r.get("last_error") else "")
             for r in rows]
    return True, "\n".join(lines) or "the queue is empty"


def action_sched_cancel(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `sched_cancel`: {id? | group?} — cancel pending /
    awaiting-approval jobs (already-released jobs are kernel tasks: they
    finish on their own; use the kernel Kill switch for those)."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    job_id = params.get("id")
    group = _clip(params.get("group"), GROUP_CAP)
    if not job_id and not group:
        return False, "give job id=<n> or group='<tag>'"
    with closing(_db()) as con:
        if job_id:
            rows = [dict(r) for r in con.execute(
                "SELECT id, approval_id, status FROM jobs WHERE id=?",
                [job_id]).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                "SELECT id, approval_id, status FROM jobs WHERE group_tag=? "
                "AND status IN ('pending','awaiting_approval')",
                [group]).fetchall()]
    if not rows:
        return False, "no such job(s) in a cancellable state"
    cancelled = 0
    for row in rows:
        if row["status"] not in ("pending", "awaiting_approval"):
            continue
        if row.get("approval_id"):
            try:
                TARELGO.ctx.approval_resolve(row["approval_id"], False,
                                             by=f"{PLUGIN_NAME}:cancel")
            except Exception:  # noqa: BLE001 — the TTL reject is the fallback
                pass
        with closing(_db()) as con, con:
            con.execute("UPDATE jobs SET status='cancelled', last_error=? "
                        "WHERE id=?",
                        ["cancelled by admin", row["id"]])
        TARELGO.stats["cancelled"] += 1
        TARELGO.audit("job.cancelled", job=row["id"], reason="by admin")
        TARELGO.emit("cancelled", {"id": row["id"], "reason": "by admin"})
        cancelled += 1
    return True, f"cancelled {cancelled} job(s)"


def action_sched_stats(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `sched_stats`: queue counters, next release, cap state
    into {sched.stats}."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    now = _now()
    today = _local_date(now)
    with closing(_db()) as con:
        by_status = {s: con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE status=?", [s]).fetchone()["c"]
            for s in STATUSES}
        per_platform = {p: con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE platform=? AND released_date=? "
            "AND status IN ('in_flight','done','failed')",
            [p, today]).fetchone()["c"] for p in PLATFORMS}
        nxt = con.execute("SELECT MIN(not_before) n FROM jobs WHERE "
                          "status='pending'").fetchone()["n"]
        awaiting = con.execute(
            "SELECT COUNT(*) c FROM jobs WHERE status='awaiting_approval'"
            ).fetchone()["c"]
    stats = {
        "by_status": by_status,
        "released_today_per_platform": per_platform,
        "awaiting_approval": awaiting,
        "next_release": _iso(nxt) if nxt else "",
        "caps": {"min_gap_sec": TARELGO.cfg_int("sched_min_gap_sec", 900, 0, 86400),
                 "hourly_cap": TARELGO.cfg_int("sched_hourly_cap", 6, 1, 1000),
                 "daily_cap": TARELGO.cfg_int("sched_daily_cap", 24, 1, 1000),
                 "quiet_hours": TARELGO.cfg("sched_quiet_hours", "") or "off",
                 "jitter_sec": TARELGO.cfg_int("sched_jitter_sec", 45, 0, 3600)},
        "stats": dict(TARELGO.stats),
        "stamp": TARELGO_SCHED_STAMP,
    }
    try:
        run_ctx.setdefault("vars", {})["sched"] = {"stats": stats}
    except Exception:  # noqa: BLE001
        pass
    text = (f"queue: pending {by_status['pending']}, awaiting approval "
            f"{awaiting}, in flight {by_status['in_flight']}, done "
            f"{by_status['done']}, failed {by_status['failed']}, cancelled "
            f"{by_status['cancelled']}"
            + (f"; next release {stats['next_release']}"
               if stats["next_release"] else "; nothing scheduled"))
    return True, text


CTX = None
