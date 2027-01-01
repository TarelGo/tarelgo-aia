# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — account-warming plugin v1.0.0 (Plugin API 2.x, free pack).

The slow ladder that makes a fresh (or cooling-down) account look alive
again: small human-sized actions — a few likes, a follow, a comment, the
occasional post — spread over days at gently growing volume. This plugin
SCHEDULES the ladder and never touches a platform. warm_apply enrolls an
account onto a named plan; warm_tick (the heartbeat, once per local day)
materializes the current ladder day: dry-run (the DEFAULT) reports only,
while real mode (warm_dry_run=0) submits ONE kernel task per step, every
tree a single {"act": "sched_enqueue", ...} node — the connector-scheduler
owns pacing, quiet hours, jitter, dedupe and the approval gate at release,
the connectors execute, connector-guard watches. Day rollover is by LOCAL
date; a day whose tick never ran is materialized LATE, never skipped.

What warming is NOT: not a poster (no network, no tokens — steps travel as
sched_enqueue kernel tasks); not a pacer (the scheduler decides WHEN a
step leaves); not a guard (a guard storm PAUSES warming instead of
fighting it). Safety rails, all fail-closed: dry-run-first (flipping
warm_dry_run to 0 is a loud, journaled decision — audit line
dry_run.disabled); one enrollment per platform+account
(WARM_ALREADY_ACTIVE); the daily step cap warm_max_steps_per_day
(default 12); guard storms auto-pause every active enrollment of that
platform (reason=guard_storm); scheduler failure bursts (>=3 failed jobs
for one platform+account within 1h, from custom.connector.sched.failed)
auto-pause (reason=sched_failures); posting steps (publish/post/create in
the action name) default to require_approval — silence never approves;
paused enrollments KEEP their reason; nothing is ever dropped silently —
every refusal is audited and emitted (custom.warm.refused) with a
structured SCREAMING_SNAKE code.

Plans come from warm_plans_json ({"name": {"platform", "days", "ladder":
[{"day": N, "steps": [{"action", "count", "params", "require_approval"?}]}
]}), validated on sight: platform known, action schedulable for that
platform (the connector-scheduler 1.1.0 working set), steps/day <= cap,
params <= 8 KB; an unschedulable action is a validation REFUSAL
(WARM_ACTION_UNSCHEDULABLE), never a silent skip. warm_apply stores a
plan snapshot, so later config edits cannot reshape a running enrollment.
State lives in SQLite (warm.db, WAL) inside the fs jail; the state machine
is active -> paused -> active ... -> done | stopped, one ladder day per
LOCAL date; every state change lands in audit.jsonl stamped
"tarelgo:account-warming:v1". Cross-plugin seams: releases go out as
sched_enqueue kernel tasks, and warming pauses itself on the guard's storm
event — both subscriptions are declared in the manifest exactly like
connector-guard declares the fleet events it listens to.
"""
from __future__ import annotations

import json
import random
import sqlite3
import threading
import time
from contextlib import closing

PLUGIN_NAME = "account-warming"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_WARM_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"
EVENT_NS = "custom.warm"                       # custom.warm.*
LOG_TAG = f"[{BRAND}:{PLUGIN_NAME}]"

DB_NAME = "warm.db"
AUDIT_FILE = "audit.jsonl"
AUDIT_LINE_CAP, AUDIT_MAX_LINES, AUDIT_TRIM_EVERY = 2000, 4000, 50

PARAMS_JSON_CAP = 8000                         # 8 KB per step params
ACCOUNT_CAP, PLAN_NAME_CAP, REASON_CAP = 80, 60, 200
AGENT_CAP, STEP_COUNT_CAP, DAYS_CAP = 60, 25, 365
ACTIVE_ENROLLMENTS_CAP = 200

STATES = ("active", "paused", "done", "stopped")

# The connector-scheduler 1.1.0 working set — the ONLY actions a warming
# step may ask for. Frozen on purpose: widening sched_allow_actions on the
# scheduler does NOT widen warming — a ladder stays in the tested envelope.
WORKING_SET = {
    "facebook": ("fb_post", "fb_reply", "fb_send_message"),
    "instagram": ("ig_publish", "ig_reply_comment", "ig_send_dm",
                  "ig_hide_comment", "ig_delete_comment"),
    "tiktok": ("tt_publish_video", "tt_publish_photo", "tt_comment",
               "tt_like", "tt_unlike", "tt_follow", "tt_unfollow"),
    "reels": ("reels_publish", "reels_reply_comment", "reels_like",
              "reels_unlike", "reels_hide_comment", "reels_delete_comment"),
    "dolphin": ("dolphin_start", "dolphin_stop", "dolphin_profile_create"),
    "youtube": ("yt_publish_video", "yt_reply_comment", "yt_post_comment",
                "yt_set_moderation"),
    "threads": ("th_publish", "th_reply", "th_hide"),
    "x": ("x_publish", "x_reply", "x_like", "x_unlike", "x_retweet",
          "x_unretweet", "x_follow", "x_unfollow", "x_delete_post"),
    "pinterest": ("pin_create", "pin_delete"),
    "linkedin": ("li_post", "li_post_org", "li_comment", "li_post_delete"),
}
PLATFORMS = tuple(WORKING_SET)

# connector-guard storm payloads name the PLUGIN ("instagram-connector");
# warming pauses the PLATFORM's enrollments.
CONNECTOR_TO_PLATFORM = {
    "facebook-connector": "facebook", "instagram-connector": "instagram",
    "tiktok-connector": "tiktok", "reels-connector": "reels",
    "dolphin-connector": "dolphin", "youtube-connector": "youtube",
    "threads-connector": "threads", "x-connector": "x",
    "pinterest-connector": "pinterest", "linkedin-connector": "linkedin",
}

# POSTING_TOKENS: a step whose action name carries one of these tokens is a
# posting step — it defaults to require_approval=True (silence never
# approves). SUBSCRIBED_EVENTS: the cross-plugin events warming reacts to.
POSTING_TOKENS = ("publish", "post", "create")
SUBSCRIBED_EVENTS = ("custom.connector.guard.storm",
                     "custom.connector.sched.failed")

SCHED_FAIL_BURST = 3                           # failed jobs within 1h
SCHED_FAIL_WINDOW_SEC = 3600

_lock = threading.Lock()
_audit_writes = 0
_STATS = {"applied": 0, "ticks": 0, "steps_submitted": 0, "steps_refused": 0,
          "paused": 0, "resumed": 0, "done": 0, "stopped": 0, "auto_pauses": 0,
          "refusals": 0, "events_seen": 0}

# --- tiny helpers -----------------------------------------------------------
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
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_int(value, default: int, lo: int, hi: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _now() -> float:
    return time.time()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _local_date(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts else _now()))


def _is_posting(action: str) -> bool:
    return any(tok in str(action or "").lower() for tok in POSTING_TOKENS)


def _step_approval(action: str, step: dict) -> tuple[bool, bool]:
    """Effective require_approval: explicit plan value wins; silence never
    approves a posting step. Returns (value, defaulted)."""
    explicit = (step or {}).get("require_approval")
    if explicit is None:
        return _is_posting(action), True
    return _as_bool(explicit), False


def _store(run_ctx: dict, payload: dict) -> None:
    try:  # output vars: run_ctx["vars"]["warm"] = {...} (ns warm)
        run_ctx.setdefault("vars", {})["warm"] = payload
    except Exception:  # noqa: BLE001 — vars are sugar, never the path
        pass


# --- context seams: config, log, audit.jsonl, event bus --------------------
def _cfg(key: str, default: str = "") -> str:
    try:
        value = CTX.config(key)
    except Exception:  # noqa: BLE001
        value = None
    return default if value is None or str(value).strip() == "" \
        else str(value).strip()


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    return _as_int(_cfg(key, str(default)), default, lo, hi)


def _log(level: str, msg: str) -> None:
    try:
        CTX.log(level, f"{LOG_TAG} {msg}")
    except Exception:  # noqa: BLE001
        pass


def _emit(name: str, data: dict) -> None:
    try:
        if CTX is not None:
            CTX.event_emit(f"{EVENT_NS}.{name}", _clip_obj(data, 2000))
    except Exception:  # noqa: BLE001 — the bus is sugar, never the path
        pass


def _audit(event: str, **fields) -> None:
    """One stamped JSONL line in audit.jsonl (size-capped journal)."""
    global _audit_writes
    record = {"ts": _now_iso(), "origin": BRAND, "plugin": PLUGIN_NAME,
              "stamp": TARELGO_WARM_STAMP, "event": event, **fields}
    try:
        path = CTX.data_path(AUDIT_FILE)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False)[:AUDIT_LINE_CAP] + "\n")
        _audit_writes += 1
        if _audit_writes % AUDIT_TRIM_EVERY == 0:  # rotate-by-trim
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
            if len(lines) > AUDIT_MAX_LINES:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.writelines(lines[-AUDIT_MAX_LINES:])
    except Exception:  # noqa: BLE001 — audit degrades to the event bell
        pass


def _refuse(code: str, text: str, **fields) -> None:
    """One structured refusal through both doors: audit + bus, never silent."""
    _STATS["refusals"] += 1
    _audit("refused", code=code, text=_clip(text, 200), **fields)
    _emit("refused", {"code": code, "text": _clip(text, 200),
                      **_clip_obj(fields, 800)})


def _mark(event: str, data: dict, emit_as: str = "") -> None:
    """One state change through both doors: audit.jsonl + the event bus.
    The emit name defaults to the second token of the audit event."""
    _audit(event, **_clip_obj(data, 1600))
    _emit(emit_as or event.split(".")[1], _clip_obj(data, 2000))


# --- storage: SQLite WAL inside the fs jail (scheduler pattern) -------------
def _db() -> sqlite3.Connection:
    con = sqlite3.connect(CTX.data_path(DB_NAME), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _init_db() -> None:
    with closing(_db()) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS enrollments("
                    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    " created_ts TEXT, updated_ts TEXT DEFAULT '',"
                    " plan TEXT, platform TEXT, account TEXT,"
                    " days INTEGER DEFAULT 1, start_day INTEGER DEFAULT 1,"
                    " ladder_json TEXT DEFAULT '', plan_json TEXT DEFAULT '',"
                    " agent_id TEXT DEFAULT '',"
                    " current_day INTEGER DEFAULT 0, current_date TEXT DEFAULT '',"
                    " day_materialized INTEGER DEFAULT 0,"
                    " steps_done INTEGER DEFAULT 0,"
                    " status TEXT DEFAULT 'active',"
                    " paused_reason TEXT DEFAULT '',"
                    " finished_ts TEXT DEFAULT '')")
        con.execute("CREATE INDEX IF NOT EXISTS idx_enr_status "
                    "ON enrollments(status, id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_enr_pair "
                    "ON enrollments(platform, account, status)")
        con.execute("CREATE TABLE IF NOT EXISTS sched_fail("
                    " key TEXT, ts REAL, detail TEXT DEFAULT '')")
        con.execute("CREATE INDEX IF NOT EXISTS idx_sched_fail_key "
                    "ON sched_fail(key, ts)")
        con.execute("CREATE TABLE IF NOT EXISTS meta("
                    " key TEXT PRIMARY KEY, value TEXT DEFAULT '')")


# --- plan parsing + validation (the honest gate) ----------------------------
def _plans_raw() -> tuple[dict, str, str]:
    """Parse warm_plans_json. Returns (plans, refusal_code, refusal_text)."""
    raw = _cfg("warm_plans_json", "")
    if not raw:
        return {}, "WARM_PLANS_EMPTY", (
            "warm_plans_json is empty — set it to a JSON object of plan_name "
            '-> {"platform", "days", "ladder"} (see README)')
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {}, "WARM_PLANS_JSON_INVALID", (
            f"warm_plans_json is not valid JSON: {type(exc).__name__}: "
            f"{_clip(exc, 120)}")
    if not isinstance(data, dict) or not data:
        return {}, "WARM_PLANS_JSON_INVALID", (
            "warm_plans_json must be a JSON object of "
            "plan_name -> plan definition")
    return data, "", ""


def _validate_step(platform: str, day: int, idx: int,
                   step) -> tuple[list, int, bool]:
    """Validate ONE step; returns (errors, count, is_posting)."""
    if not isinstance(step, dict):
        return [f"WARM_STEP_INVALID day {day} step {idx}: must be a JSON "
                "object with an action"], 0, False
    errors: list[str] = []

    def bad(msg: str) -> None:
        errors.append(f"WARM_STEP_INVALID day {day} step {idx}: {msg}")

    action = str(step.get("action") or "").strip()
    if not action:
        bad("missing 'action'")
    elif action not in WORKING_SET[platform]:
        errors.append(f"WARM_ACTION_UNSCHEDULABLE day {day} step {idx}: "
                      f"'{action}' is not schedulable for {platform} "
                      f"(scheduler 1.1.0 working set: "
                      f"{', '.join(WORKING_SET[platform])})")
    raw_count = step.get("count", 1)
    if (not isinstance(raw_count, (int, float)) or isinstance(raw_count, bool)
            or raw_count < 1 or raw_count > STEP_COUNT_CAP):
        bad(f"'count' must be a number 1-{STEP_COUNT_CAP}")
    params = step.get("params")
    if params is None:
        params = {}
    params_json = ""
    if isinstance(params, dict):
        try:
            params_json = json.dumps(params, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            bad("'params' is not JSON-serializable")
    else:
        bad("'params' must be a JSON object")
    if params_json and len(params_json) > PARAMS_JSON_CAP:
        errors.append(f"WARM_PARAMS_TOO_LARGE day {day} step {idx}: params are "
                      f"{len(params_json)} bytes (cap {PARAMS_JSON_CAP})")
    ra = step.get("require_approval")
    if ra is not None and not isinstance(ra, (bool, int, float, str)):
        bad("'require_approval' must be a boolean")
    return errors, _as_int(raw_count, 1, 1, STEP_COUNT_CAP), _is_posting(action)


def _validate_plan(name: str, plan, max_steps: int) -> tuple[list, dict]:
    """Validate ONE named plan; returns (errors, info). Honest and total:
    every violation is collected, never truncated to the first."""
    info: dict = {"name": _clip(name, PLAN_NAME_CAP), "ok": False}
    if not isinstance(name, str) or not name.strip() \
            or len(name) > PLAN_NAME_CAP:
        return [f"WARM_PLAN_NAME_INVALID: plan names must be 1-"
                f"{PLAN_NAME_CAP} chars"], info
    if not isinstance(plan, dict):
        return ["WARM_LADDER_INVALID: plan must be a JSON object with "
                "platform, days, ladder"], info
    platform = str(plan.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        return [f"WARM_PLATFORM_UNKNOWN: '{_clip(platform, 30)}' — known "
                "platforms: " + ", ".join(PLATFORMS)], info
    days = plan.get("days")
    if not isinstance(days, int) or isinstance(days, bool) \
            or days < 1 or days > DAYS_CAP:
        return [f"WARM_LADDER_INVALID: 'days' must be an integer "
                f"1-{DAYS_CAP}"], info
    ladder = plan.get("ladder")
    if not isinstance(ladder, list) or not ladder:
        return ["WARM_LADDER_INVALID: 'ladder' must be a non-empty list of "
                '{"day": N, "steps": [...]} entries'], info
    errors: list[str] = []
    info.update({"platform": platform, "days": days, "steps_per_day": {},
                 "rest_days": [], "posting_steps": 0, "total_steps": 0})
    seen: set[int] = set()
    for entry in ladder:
        day = entry.get("day") if isinstance(entry, dict) else None
        if not isinstance(day, int) or isinstance(day, bool) \
                or day < 1 or day > days or day in seen:
            errors.append(f"WARM_DAY_INVALID: ladder day {_clip(day, 10)} "
                          f"must be an integer 1-{days}, appearing once")
            continue
        seen.add(day)
        before = len(errors)
        steps = entry.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append(f"WARM_STEPS_INVALID: day {day} has no steps (a "
                          "rest day is MISSING from the ladder, not empty)")
            continue
        day_total, usable = 0, 0
        for idx, step in enumerate(steps, start=1):
            serr, count, posting = _validate_step(platform, day, idx, step)
            errors.extend(serr)
            if not serr and count:
                usable += 1
                day_total += count
                info["posting_steps"] += 1 if posting else 0
        if usable:
            info["total_steps"] += day_total
            info["steps_per_day"][str(day)] = day_total
            if day_total > max_steps:
                errors.append(f"WARM_STEPS_DAY_OVER_CAP: day {day} plans "
                              f"{day_total} steps (cap {max_steps} = "
                              "warm_max_steps_per_day)")
        elif len(errors) == before:
            errors.append(f"WARM_STEPS_INVALID: day {day} has no usable steps")
    info["rest_days"] = [d for d in range(1, days + 1) if d not in seen]
    info["ok"] = not errors
    return errors, info


def _plan_snapshot(name: str) -> tuple[dict, str]:
    """The validated plan for warm_apply (fail-closed: an invalid plan
    never becomes an enrollment)."""
    plans, code, text = _plans_raw()
    if code:
        return {}, f"{code}: {text}"
    plan = plans.get(name)
    if plan is None:
        return {}, (f"WARM_PLAN_UNKNOWN: no plan named "
                    f"'{_clip(name, PLAN_NAME_CAP)}' in warm_plans_json "
                    f"(known: {', '.join(sorted(plans)) or 'none'})")
    errors, info = _validate_plan(
        name, plan, _cfg_int("warm_max_steps_per_day", 12, 1, 500))
    if errors:
        return {}, ("WARM_PLAN_INVALID: plan '" + _clip(name, PLAN_NAME_CAP)
                    + "' refused — " + "; ".join(errors[:5]))
    snapshot = dict(plan)
    snapshot["platform"], snapshot["days"] = info["platform"], info["days"]
    return snapshot, ""


# --- agent pick (pack pattern, same as connector-scheduler) -----------------
def _pick_agent(preferred: str = "") -> tuple[int | None, str]:
    raw = _clip(preferred, AGENT_CAP) or _cfg("warm_default_agent_id", "")
    if raw:
        try:
            return int(raw), ""
        except (TypeError, ValueError):
            pass
    try:
        rows = CTX.pride_list() or []
    except Exception as exc:  # noqa: BLE001
        return None, f"pride_list unavailable: {type(exc).__name__}"
    active = [r for r in rows if str(r.get("status") or "") == "active"]
    workers = [r for r in active if str(r.get("breed") or "").lower() == "aiki"]
    for row in workers + active:
        try:
            return int(row["id"]), ""
        except (TypeError, ValueError, KeyError):
            continue
    return None, "no active agent in the pride — set warm_default_agent_id"


# --- enrollment state machine helpers ---------------------------------------
def _active_exists(platform: str, account: str) -> bool:
    with closing(_db()) as con:
        row = con.execute("SELECT COUNT(*) c FROM enrollments WHERE "
                          "platform=? AND account=? AND status='active'",
                          [platform, account]).fetchone()
    return bool(row["c"])


def _set_status(enr_id: int, status: str, reason: str = "",
                finished: bool = False) -> None:
    tail = ", finished_ts=?" if finished else ""
    with closing(_db()) as con, con:
        con.execute("UPDATE enrollments SET status=?, paused_reason=?, "
                    "updated_ts=?" + tail + " WHERE id=?",
                    [status, _clip(reason, REASON_CAP), _now_iso()]
                    + ([_now_iso()] if finished else []) + [enr_id])


def _pause_rows(rows: list, reason: str, source: str) -> list[dict]:
    """Pause ACTIVE enrollments, keeping the reason; audited + emitted per
    enrollment — an auto-pause is never silent."""
    paused: list[dict] = []
    for row in rows:
        enr = dict(row)
        if enr.get("status") != "active":
            continue
        _set_status(enr["id"], "paused", reason)
        _STATS["paused"] += 1
        _STATS["auto_pauses"] += 1 if source != "manual" else 0
        data = {"enrollment": enr["id"], "plan": enr["plan"],
                "platform": enr["platform"], "account": enr["account"],
                "day": enr["current_day"], "reason": _clip(reason, REASON_CAP),
                "source": source}
        _mark("enrollment.paused", data)
        paused.append(data)
    return paused


def _finish(enr: dict, day: int, steps_done: int) -> None:
    """Ladder complete -> done, through both doors."""
    _STATS["done"] += 1
    _mark("enrollment.done", {"enrollment": enr["id"], "plan": enr["plan"],
                              "platform": enr["platform"],
                              "account": enr["account"], "day": day,
                              "steps_done": steps_done})


def _load_ladder(enr: dict) -> tuple[dict, str]:
    """Parse the plan snapshot into {day: [steps...]}; fail-closed."""
    try:
        plan = json.loads(enr.get("plan_json") or "{}")
    except ValueError as exc:
        return {}, (f"WARM_SNAPSHOT_INVALID: plan snapshot is not JSON "
                    f"({type(exc).__name__})")
    if not isinstance(plan, dict):
        return {}, "WARM_SNAPSHOT_INVALID: plan snapshot is not an object"
    ladder: dict[int, list] = {}
    for entry in (plan.get("ladder") or []):
        if isinstance(entry, dict) and isinstance(entry.get("day"), int):
            ladder[entry["day"]] = entry.get("steps") or []
    return ladder, ""


def _sched_params(enr: dict, day: int, step_idx: int, action: str,
                  params: dict, approval: bool,
                  instance: int) -> tuple[dict, str]:
    """Params of ONE sched_enqueue kernel-task tree; returns (params, err).
    A per-instance dedupe_key is deliberate: the scheduler refuses an
    identical PENDING job, and a ladder legitimately repeats an action
    (3 likes = 3 enqueues)."""
    params = dict(params or {})
    if "account" not in params:
        params["account"] = enr["account"]
    window = _cfg_int("warm_window_minutes", 90, 1, 1440)
    run_at = int(_now() + random.uniform(15, window * 60))
    out = {"platform": enr["platform"], "account": enr["account"],
           "action": action, "params": params, "require_approval": approval,
           "run_at": str(run_at), "group": _clip(f"warm-{enr['id']}", 60),
           "dedupe_key": _clip(f"warm-{enr['id']}-d{day}-s{step_idx}-"
                               f"{action}-{instance}", 120)}
    try:
        blob = json.dumps(out, ensure_ascii=False)
    except (TypeError, ValueError):
        return {}, "WARM_STEP_INVALID: step params are not serializable"
    if len(blob) > PARAMS_JSON_CAP + 512:
        return {}, ("WARM_PARAMS_TOO_LARGE: materialized sched_enqueue "
                    "params exceed the cap")
    return out, ""


def _submit_steps(enr: dict, day: int, steps: list, summary: dict,
                  dry_run: bool) -> None:
    """Materialize ONE ladder day: dry-run reports, real mode submits REAL
    sched_enqueue kernel tasks. Every refusal is audited and emitted — a
    step is never dropped silently."""
    eid, plat, acct = enr["id"], enr["platform"], enr["account"]
    tag = f"enrollment #{eid} ({plat}/{acct})"
    if not steps:
        summary["rest_days"] += 1
        summary["lines"].append(f"{tag} day {day}: rest day — no steps in "
                                "the ladder")
        return
    agent_id, agent_err = (None, "") if dry_run else _pick_agent(
        _clip(enr.get("agent_id") or "", AGENT_CAP))
    submitted = refused = planned = 0

    def bad(code: str, text: str, **kw) -> None:
        nonlocal refused
        refused += 1
        _refuse(code, text, enrollment=eid, day=day, **kw)

    for idx, raw_step in enumerate(steps, start=1):
        # defensive re-validation of the snapshot (fail-closed)
        action = str(raw_step.get("action") or "").strip() \
            if isinstance(raw_step, dict) else ""
        if not action:
            bad("WARM_STEP_INVALID", f"step {idx}: not a usable step object "
                "(no action)", step=idx)
            continue
        if action not in WORKING_SET[plat]:
            bad("WARM_ACTION_UNSCHEDULABLE", f"'{action}' is not schedulable "
                f"for {plat}", step=idx)
            continue
        count = _as_int(raw_step.get("count", 1), 1, 1, STEP_COUNT_CAP)
        approval, defaulted = _step_approval(action, raw_step)
        if dry_run:
            planned += count
            suffix = (" (approval defaulted: silence never approves)"
                      if defaulted and approval
                      else f" (approval: {str(approval).lower()})")
            summary["lines"].append(f"{tag} day {day} step {idx}: would submit "
                                    f"{count}x {action}{suffix}")
            continue
        if agent_id is None:
            bad("WARM_NO_AGENT", agent_err, action=action)
            refused += count - 1  # bad() counted one; add the rest
            continue
        for i in range(1, count + 1):
            sp, err = _sched_params(enr, day, idx, action,
                                    raw_step.get("params") or {}, approval, i)
            if err:
                bad(err.split(":")[0], err, step=idx, action=action)
                continue
            name = _clip(f"warm #{eid} d{day} {action} -> {plat}/{acct}", 120)
            try:
                ok, detail = CTX.tasks_submit(
                    agent_id, name, {"act": "sched_enqueue", "params": sp})
            except Exception as exc:  # noqa: BLE001 — quota/kill switch
                ok, detail = False, f"{type(exc).__name__}: {_clip(exc, 150)}"
            if not ok:
                bad("WARM_STEP_SUBMIT_REFUSED", f"kernel refused the "
                    f"sched_enqueue task: {_clip(detail, 140)}", step=idx,
                    action=action, instance=i)
                continue
            submitted += 1
            _STATS["steps_submitted"] += 1
            _mark("step.submitted", {"enrollment": eid, "plan": enr["plan"],
                                     "platform": plat, "account": acct,
                                     "day": day, "step": idx, "instance": i,
                                     "action": action,
                                     "run_at": str(sp["run_at"]),
                                     "require_approval": approval,
                                     "approval_defaulted": defaulted,
                                     "group": sp["group"],
                                     "detail": _clip(detail, 120)},
                  emit_as="step")
    summary["steps_submitted"] += submitted
    summary["steps_refused"] += refused
    summary["steps_planned"] += planned
    if not dry_run and (submitted or refused):
        summary["lines"].append(f"{tag} day {day}: submitted {submitted} step "
                                "task(s)" + (f", refused {refused}"
                                             if refused else ""))


def _mark_day_done(enr: dict, day: int, submitted: int) -> None:
    """Persist the materialized day; complete the enrollment when the
    final ladder day has run."""
    done_now = day >= int(enr.get("days") or 1)
    tail = (", status='done', paused_reason='', finished_ts=?" if done_now
            else "")
    with closing(_db()) as con, con:
        con.execute("UPDATE enrollments SET current_day=?, current_date=?, "
                    "day_materialized=1, steps_done=steps_done+?, "
                    "updated_ts=?" + tail + " WHERE id=? AND status='active'",
                    [day, _local_date(), submitted, _now_iso()]
                    + ([_now_iso()] if done_now else []) + [enr["id"]])
    if done_now:
        _finish(enr, day, enr["steps_done"] + submitted)


# --- the tick ---------------------------------------------------------------
def tick_impl(dry_run: bool, forced_dry_note: str = "") -> dict:
    """One warming heartbeat. In dry-run nothing in warm.db changes; in
    real mode each active enrollment advances at most ONE ladder day per
    LOCAL date (a missed tick materializes LATE, never skips)."""
    summary = {"dry_run": dry_run, "date": _local_date(),
               "enrollments_seen": 0, "already_today": 0, "steps_planned": 0,
               "steps_submitted": 0, "steps_refused": 0, "rest_days": 0,
               "done_now": 0, "lines": [], "note": forced_dry_note}
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM enrollments WHERE status='active' "
            "ORDER BY id").fetchall()]
    summary["enrollments_seen"] = len(rows)
    for enr in rows:
        day, days = int(enr.get("current_day") or 0), int(enr.get("days") or 1)
        materialized = bool(enr.get("day_materialized"))
        if day == 0:
            day, fresh = max(1, min(int(enr.get("start_day") or 1), days)), True
        elif enr.get("current_date") == summary["date"] and materialized:
            summary["already_today"] += 1
            continue
        elif materialized:
            if day >= days:
                # the final day ran on an earlier tick of an earlier day
                _set_status(enr["id"], "done", finished=True)
                _finish(enr, day, enr["steps_done"])
                summary["done_now"] += 1
                summary["lines"].append(f"enrollment #{enr['id']}: ladder "
                                        "complete -> done")
                continue
            day, fresh = day + 1, False
        else:
            fresh = False  # the previous tick never ran: materialize LATE
        steps = _load_ladder(enr)[0].get(day) or []
        if dry_run:
            label = "would start at day" if fresh else "day"
            summary["lines"].append(f"enrollment #{enr['id']} "
                                    f"({enr['platform']}/{enr['account']}): "
                                    f"{label} {day}/{days} — dry-run, no "
                                    "state changes")
            _submit_steps(enr, day, steps, summary, True)
            continue
        # real mode: advance + materialize + persist the day exactly once
        before = summary["steps_submitted"]
        _submit_steps(enr, day, steps, summary, False)
        _mark_day_done(enr, day, summary["steps_submitted"] - before)
    return summary


# --- cross-plugin seams: guard storms + scheduler failure bursts ------------
def _handle_storm(data: dict) -> None:
    connector = _clip((data or {}).get("connector"), 60)
    kind = _clip((data or {}).get("kind"), 40)
    platform = CONNECTOR_TO_PLATFORM.get(connector, "")
    _audit("storm.seen", connector=connector, kind=kind,
           platform=platform or "unmapped")
    if not platform:
        _log("warn", f"guard storm on '{connector or '?'}' does not map to a "
                     "warming platform — enrollments left running (audit has "
                     "the record)")
        return
    with closing(_db()) as con:
        rows = con.execute("SELECT * FROM enrollments WHERE platform=? AND "
                           "status='active' ORDER BY id",
                           [platform]).fetchall()
    reason = f"guard_storm: {connector} ({kind or 'storm'})"
    paused = _pause_rows(list(rows), reason, "guard_storm")
    _audit("storm.handled", connector=connector, platform=platform,
           paused=len(paused))
    if paused:
        _log("warn", f"guard storm on {connector} -> paused {len(paused)} "
                     f"warming enrollment(s) of {platform} "
                     "(reason=guard_storm)")


def _handle_sched_failed(data: dict) -> None:
    platform = _clip((data or {}).get("platform"), 30).lower()
    if not platform:
        _audit("sched_fail.seen_no_platform",
               detail=_clip(json.dumps(_clip_obj(data or {}, 400)), 200))
        return
    account = _clip((data or {}).get("account"), ACCOUNT_CAP)
    key = f"{platform}/{account}" if account else platform
    now = _now()
    with closing(_db()) as con, con:
        con.execute("DELETE FROM sched_fail WHERE ts<?",
                    [now - SCHED_FAIL_WINDOW_SEC])
        con.execute("INSERT INTO sched_fail(key, ts, detail) VALUES(?,?,?)",
                    [key, now, _clip((data or {}).get("error"), 160)])
        n = con.execute("SELECT COUNT(*) c FROM sched_fail WHERE key=? AND "
                        "ts>=?",
                        [key, now - SCHED_FAIL_WINDOW_SEC]).fetchone()["c"]
    if n < SCHED_FAIL_BURST:
        return
    with closing(_db()) as con:  # burst reached: match the enrollments
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM enrollments WHERE platform=? AND status='active' "
            "ORDER BY id", [platform]).fetchall()]
    if account:
        rows = [r for r in rows if r["account"] == account]
    reason = (f"sched_failures: {n} failed scheduler job(s) for {key} within "
              "1h")
    paused = _pause_rows(rows, reason, "sched_failures")
    with closing(_db()) as con, con:  # reset the window after the pause
        con.execute("DELETE FROM sched_fail WHERE key=?", [key])
    _audit("sched_fail.burst_handled", key=key, failures=n, paused=len(paused),
           reason=_clip(reason, REASON_CAP))
    if paused:
        _log("warn", f"scheduler failure burst for {key} -> paused "
                     f"{len(paused)} warming enrollment(s) "
                     "(reason=sched_failures)")


def handle_event(envelope) -> None:
    """The event-bus handler (the kernel calls it with the envelope).
    Bounded, fast, never raises — an observer must never be loud."""
    try:
        if not isinstance(envelope, dict):
            return
        event = str(envelope.get("event") or "")
        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {"value": data}
        if event not in SUBSCRIBED_EVENTS:
            return
        _STATS["events_seen"] += 1
        if event == "custom.connector.guard.storm":
            _handle_storm(data)
        else:
            _handle_sched_failed(data)
    except Exception:  # noqa: BLE001 — a broken event must never crash us
        _audit("event.error", info="handler swallowed an exception")


# --- dry-run flip journaling (the loud decision) ----------------------------
def _check_dry_run_flip() -> tuple[bool, str]:
    """Compare the configured warm_dry_run with the last journaled value.
    Flipping 1 -> 0 is a LOUD, journaled decision; 0 -> 1 is journaled as
    a return to safety. Returns (effective_dry_run, note)."""
    cfg_dry = _as_bool(_cfg("warm_dry_run", "1"), True)
    last = ""
    with closing(_db()) as con:
        row = con.execute("SELECT value FROM meta WHERE key='dry_run_last'"
                          ).fetchone()
        last = str(row["value"]) if row else ""
    if last != "" and (last == "1") == cfg_dry:
        return cfg_dry, ""  # unchanged
    with closing(_db()) as con, con:
        con.execute("INSERT INTO meta(key, value) VALUES('dry_run_last',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ["1" if cfg_dry else "0"])
    if last == "":  # first sighting of the config
        if not cfg_dry:
            _audit("dry_run.disabled", note="set at first load")
            _log("warn", "warm_dry_run=0 — REAL submissions are ON "
                         "(journaled decision)")
        return cfg_dry, ""
    if not cfg_dry:  # the loud flip 1 -> 0
        _audit("dry_run.disabled", note="warm_dry_run flipped 1 -> 0: real "
               "sched_enqueue submissions start on the next warm_tick")
        _log("warn", "warm_dry_run flipped 1 -> 0 — warming now submits REAL "
                     "sched_enqueue tasks (journaled)")
        return cfg_dry, "dry-run was switched OFF (journaled: dry_run.disabled)"
    _audit("dry_run.enabled", note="warm_dry_run flipped 0 -> 1: back to "
           "report-only")
    _log("info", "warm_dry_run flipped 0 -> 1 — back to report-only")
    return cfg_dry, ""


# --- kernel hooks -------------------------------------------------------------
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    _init_db()
    subscribed = 0
    for name in SUBSCRIBED_EVENTS:
        try:
            ctx.on_event(name, handle_event)
            subscribed += 1
        except Exception:  # noqa: BLE001 — a missing bus must not kill load
            pass
    _check_dry_run_flip()
    plans, code, _text = _plans_raw()
    dry = _as_bool(_cfg("warm_dry_run", "1"), True)
    _log("info", f"v{PLUGIN_VERSION} loaded — "
                 f"{0 if code else len(plans)} plan(s) in warm_plans_json"
                 + (f" ({code})" if code else "")
                 + ("; dry_run=ON (report only)" if dry
                    else "; dry_run=OFF (real submissions)")
                 + f"; cap {_cfg_int('warm_max_steps_per_day', 12, 1, 500)}/day"
                 + f"; window {_cfg_int('warm_window_minutes', 90, 1, 1440)} min"
                 + f"; {subscribed} cross-plugin subscription(s)")


def on_unload(ctx) -> None:
    _log("info", "unloaded — enrollments keep their state in warm.db")


def on_error(ctx, info) -> None:
    _audit("plugin.error", info=_clip(str(info), 300))


# --- actions ------------------------------------------------------------------
def action_warm_plans(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_plans`: list the configured plans + a full
    validation report into {warm.plans}. Refusals carry structured codes —
    an unschedulable action is a refusal, never a silent skip."""
    if CTX is None:
        return False, "plugin context is not initialized"
    plans, code, text = _plans_raw()
    dry_run = _as_bool(_cfg("warm_dry_run", "1"), True)
    if code:
        _refuse(code, text)
        _store(run_ctx, {"plans": {}, "error": code, "dry_run": dry_run,
                         "stamp": TARELGO_WARM_STAMP})
        return False, f"{code}: {text}"
    max_steps = _cfg_int("warm_max_steps_per_day", 12, 1, 500)
    report = {}
    for name in sorted(plans):
        errs, info = _validate_plan(name, plans[name], max_steps)
        report[name] = {"ok": info.get("ok", False), "errors": errs,
                        "platform": info.get("platform", ""),
                        "days": info.get("days", 0),
                        "steps_per_day": info.get("steps_per_day", {}),
                        "rest_days": info.get("rest_days", [])}
    ok_n = sum(1 for r in report.values() if r["ok"])
    bad_n = len(report) - ok_n
    codes = sorted({e.split()[0] for r in report.values() for e in r["errors"]})
    _audit("plans.validated", plans=len(report), ok=ok_n, bad=bad_n,
           codes=",".join(codes))
    if bad_n:
        _emit("refused", {"code": "WARM_PLAN_VALIDATION_FAILED",
                          "text": f"{bad_n} of {len(report)} plans failed "
                                  "validation", "codes": codes,
                          "plans": sorted(report)})
    _store(run_ctx, {"plans": report, "dry_run": dry_run,
                     "stamp": TARELGO_WARM_STAMP})
    if bad_n:
        return True, (f"{len(report)} plan(s): {ok_n} valid, {bad_n} INVALID "
                      f"— codes: {', '.join(codes) or 'see vars'}")
    return True, (f"{len(report)} plan(s) validated against the scheduler "
                  "1.1.0 working set — all ok")


def action_warm_apply(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_apply`: {plan, account, agent_id?, start_day?} —
    enroll one platform+account onto a validated plan (snapshot stored)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    plan_name = _clip(params.get("plan"), PLAN_NAME_CAP)
    account = _clip(params.get("account"), ACCOUNT_CAP)
    if not plan_name:
        return False, "WARM_PLAN_UNKNOWN: which plan? (see warm_plans)"
    if not account:
        return False, ("WARM_ACCOUNT_REQUIRED: which account should warm? "
                       "(the pool alias the connectors know, e.g. 'main')")
    snapshot, err = _plan_snapshot(plan_name)
    if err:
        code = err.split(":")[0]
        _refuse(code, err, plan=plan_name, account=account)
        return False, f"{code}: {err}"
    platform, days = str(snapshot["platform"]), int(snapshot["days"])
    if _active_exists(platform, account):
        text = (f"platform '{platform}' + account '{account}' already has an "
                "ACTIVE enrollment — one ladder per account at a time "
                "(warm_status to see it, warm_stop to end it)")
        _refuse("WARM_ALREADY_ACTIVE", text, plan=plan_name,
                platform=platform, account=account)
        return False, f"WARM_ALREADY_ACTIVE: {text}"
    start_day = _as_int(params.get("start_day", 1), 1, 1, days)
    agent_id = _clip(params.get("agent_id"), AGENT_CAP)
    try:
        plan_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        ladder_json = json.dumps(snapshot.get("ladder") or [],
                                 ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return False, "WARM_PLAN_INVALID: plan snapshot is not serializable"
    with closing(_db()) as con:
        active = con.execute("SELECT COUNT(*) c FROM enrollments WHERE "
                             "status='active'").fetchone()["c"]
    if active >= ACTIVE_ENROLLMENTS_CAP:
        text = (f"{active} active enrollments already (cap "
                f"{ACTIVE_ENROLLMENTS_CAP}) — stop finished ones first")
        _refuse("WARM_TOO_MANY_ACTIVE", text)
        return False, f"WARM_TOO_MANY_ACTIVE: {text}"
    now_iso = _now_iso()
    with closing(_db()) as con, con:
        cur = con.execute(
            "INSERT INTO enrollments(created_ts, updated_ts, plan, platform,"
            " account, days, start_day, ladder_json, plan_json, agent_id,"
            " status) VALUES(?,?,?,?,?,?,?,?,?,?,'active')",
            [now_iso, now_iso, plan_name, platform, account, days, start_day,
             ladder_json, plan_json, agent_id])
        enr_id = cur.lastrowid
    _STATS["applied"] += 1
    dry_run = _as_bool(_cfg("warm_dry_run", "1"), True)
    _mark("enrollment.applied", {"enrollment": enr_id, "plan": plan_name,
                                 "platform": platform, "account": account,
                                 "days": days, "start_day": start_day,
                                 "agent_id": agent_id, "dry_run": dry_run},
          emit_as="started")
    _store(run_ctx, {"applied": {"enrollment": enr_id, "plan": plan_name,
                                 "platform": platform, "account": account,
                                 "days": days, "start_day": start_day},
                     "dry_run": dry_run, "stamp": TARELGO_WARM_STAMP})
    _log("info", f"enrollment #{enr_id} applied: plan '{plan_name}' "
                 f"({platform}/{account}, {days} day(s) from day {start_day})")
    note = (" — dry-run is ON: warm_tick reports instead of submitting until "
            "you flip warm_dry_run to 0 (a journaled decision)"
            if dry_run else "")
    return True, (f"enrollment #{enr_id} active: plan '{plan_name}' on "
                  f"{platform}/{account}, days {start_day}-{days}{note}")


def action_warm_tick(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_tick`: the heartbeat. Patrol-friendly. Dry-run is
    the default (report only); real mode submits ONE sched_enqueue kernel
    task per step with jittered run_at inside warm_window_minutes."""
    if CTX is None:
        return False, "plugin context is not initialized"
    dry_run, note = _check_dry_run_flip()
    if not dry_run and _as_bool(params.get("dry_run"), False):
        dry_run = True
        note = (note + "; " if note else "") + (
            "param dry_run forced this tick dry — the real/dry switch lives "
            "in warm_dry_run, a tick cannot start real submissions")
    with _lock:
        summary = tick_impl(dry_run, note)
        _STATS["ticks"] += 1
        _audit("tick.dry_run" if dry_run else "tick.run", date=summary["date"],
               dry_run=dry_run, enrollments=summary["enrollments_seen"],
               planned=summary["steps_planned"],
               submitted=summary["steps_submitted"],
               refused=summary["steps_refused"],
               rest_days=summary["rest_days"],
               already_today=summary["already_today"])
    _store(run_ctx, {"tick": _clip_obj(summary, 6000),
                     "stamp": TARELGO_WARM_STAMP})
    if dry_run:
        text = (f"DRY-RUN tick: {summary['enrollments_seen']} active "
                f"enrollment(s), {summary['steps_planned']} step(s) would "
                f"submit today, {summary['already_today']} already "
                f"materialized today, {summary['rest_days']} rest day(s)")
    else:
        text = (f"tick: {summary['enrollments_seen']} active enrollment(s), "
                f"{summary['steps_submitted']} step task(s) submitted, "
                f"{summary['steps_refused']} refused, "
                f"{summary['already_today']} already today, "
                f"{summary['done_now']} finished")
    if summary["note"]:
        text += f" | {summary['note']}"
    if summary["lines"]:
        text += "; " + " | ".join(_clip(l, 160) for l in summary["lines"][:6])
    return True, _clip(text, 900)


def action_warm_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_status`: per-account day/steps/done/paused into
    {warm.status} — the truth, including WHY anything is paused."""
    if CTX is None:
        return False, "plugin context is not initialized"
    account = _clip(params.get("account"), ACCOUNT_CAP)
    platform = _clip(params.get("platform"), 30).lower()
    status = _clip(params.get("status"), 20).lower()
    conds, args = [], []
    for col, val, ok in (("account", account, bool(account)),
                         ("platform", platform, platform in PLATFORMS),
                         ("status", status, status in STATES)):
        if ok:
            conds.append(f"{col}=?")
            args.append(val)
    query = "SELECT * FROM enrollments"
    if conds:
        query += " WHERE " + " AND ".join(conds)
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(
            query + " ORDER BY id DESC LIMIT ?",
            args + [_as_int(params.get("limit"), 100, 1, 500)]).fetchall()]
        counts = {s: 0 for s in STATES}
        for row in con.execute("SELECT status, COUNT(*) c FROM enrollments "
                               "GROUP BY status").fetchall():
            counts[str(row["status"])] = int(row["c"])
    dry_run = _as_bool(_cfg("warm_dry_run", "1"), True)
    _store(run_ctx, {"status": rows, "counts": counts, "dry_run": dry_run,
                     "stamp": TARELGO_WARM_STAMP})
    parts = [f"{counts[s]} {s}" for s in STATES if counts[s]]
    text = ("dry-run ON — " if dry_run else "") + (
        "enrollments: " + (", ".join(parts) if parts else "none yet"))
    lines = []
    for row in rows[:8]:
        line = (f"#{row['id']} {row['plan']} {row['platform']}/"
                f"{row['account']}: {row['status']}, day "
                f"{row['current_day']}/{row['days']}, {row['steps_done']} "
                "step(s) done")
        if row["paused_reason"]:
            line += f", paused: {_clip(row['paused_reason'], 80)}"
        lines.append(_clip(line, 200))
    text += "; " + (" | ".join(lines) if lines else "no enrollments match")
    return True, _clip(text, 900)


def _select_enrollments(target: str, statuses: tuple) -> list:
    """Rows for warm_pause/resume/stop: target is an account name, a plan
    name, or 'all'."""
    conds = "status IN " + f"({','.join('?' * len(statuses))})"
    args: list = list(statuses)
    if target != "all":
        conds += " AND (account=? OR plan=?)"
        args += [target, target]
    with closing(_db()) as con:
        return [dict(r) for r in con.execute(
            f"SELECT * FROM enrollments WHERE {conds} ORDER BY id",
            args).fetchall()]


def action_warm_pause(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_pause`: {account?: name|'all', reason} — hold
    enrollments; the reason is KEPT and shown by warm_status."""
    if CTX is None:
        return False, "plugin context is not initialized"
    target = _clip(params.get("account") or params.get("target") or "all",
                   ACCOUNT_CAP)
    reason = _clip(params.get("reason") or "manual", REASON_CAP)
    rows = _select_enrollments(target, ("active",))
    if not rows:
        return True, (f"nothing to pause for '{_clip(target, 40)}' — no "
                      "active enrollment matches (warm_status for the truth)")
    paused = _pause_rows(rows, reason, "manual")
    _store(run_ctx, {"paused": paused, "target": target, "reason": reason,
                     "stamp": TARELGO_WARM_STAMP})
    return True, (f"paused {len(paused)} enrollment(s) for "
                  f"'{_clip(target, 40)}' — reason kept: '{reason}'; "
                  "already-enqueued scheduler jobs keep the scheduler's own "
                  "rules (sched_cancel {group: 'warm-<id>'} purges them)")


def action_warm_resume(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_resume`: {account?: name|'all'} — reactivate;
    refuses when another ACTIVE enrollment already owns the account."""
    if CTX is None:
        return False, "plugin context is not initialized"
    target = _clip(params.get("account") or params.get("target") or "all",
                   ACCOUNT_CAP)
    rows = _select_enrollments(target, ("paused",))
    if not rows:
        return True, (f"nothing to resume for '{_clip(target, 40)}' — no "
                      "paused enrollment matches (warm_status lists them)")
    resumed, blocked = [], []
    for enr in rows:
        if _active_exists(enr["platform"], enr["account"]):
            blocked.append(enr["id"])
            _refuse("WARM_ALREADY_ACTIVE", f"cannot resume enrollment "
                    f"#{enr['id']} ({enr['platform']}/{enr['account']}): "
                    "another ACTIVE enrollment owns this account",
                    enrollment=enr["id"])
            continue
        _set_status(enr["id"], "active", "")
        _STATS["resumed"] += 1
        _mark("enrollment.resumed", {"enrollment": enr["id"],
                                     "plan": enr["plan"],
                                     "platform": enr["platform"],
                                     "account": enr["account"],
                                     "day": enr["current_day"]})
        resumed.append(enr["id"])
    _store(run_ctx, {"resumed": resumed, "blocked": blocked,
                     "target": target, "stamp": TARELGO_WARM_STAMP})
    text = f"resumed {len(resumed)} enrollment(s)"
    if blocked:
        text += (f"; {len(blocked)} blocked (WARM_ALREADY_ACTIVE — another "
                 "active enrollment owns the account)")
    if resumed:
        text += "; the ladder continues where it paused — nothing was lost"
    return True, _clip(text, 400)


def action_warm_stop(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `warm_stop`: {account?: name|'all'} — end enrollments;
    history stays in warm.db and audit.jsonl."""
    if CTX is None:
        return False, "plugin context is not initialized"
    target = _clip(params.get("account") or params.get("target") or "all",
                   ACCOUNT_CAP)
    rows = _select_enrollments(target, ("active", "paused"))
    if not rows:
        return True, (f"nothing to stop for '{_clip(target, 40)}' — no active "
                      "or paused enrollment matches")
    stopped = []
    for enr in rows:
        _set_status(enr["id"], "stopped", "stopped by admin", finished=True)
        _STATS["stopped"] += 1
        _audit("enrollment.stopped", enrollment=enr["id"], plan=enr["plan"],
               platform=enr["platform"], account=enr["account"],
               day=enr["current_day"], steps_done=enr["steps_done"])
        stopped.append(enr["id"])
    _store(run_ctx, {"stopped": stopped, "target": target,
                     "stamp": TARELGO_WARM_STAMP})
    return True, (f"stopped {len(stopped)} enrollment(s) for "
                  f"'{_clip(target, 40)}' — history stays in warm.db and "
                  "audit.jsonl; the scheduler queue is untouched (use "
                  "sched_cancel {group: 'warm-<id>'} to purge queued steps)")


CTX = None
