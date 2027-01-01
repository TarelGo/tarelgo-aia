# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — connector-guard plugin v1.0.0 (Plugin API 2.x, free pack).

The fleet watchdog. One fail-safe sentinel over the whole connector family
(facebook / instagram / tiktok / reels / dolphin and any future *-connector):
it watches them go wrong and says so LOUDLY, while never being able to take
a run down itself.

What it watches, in three layers (from always-on to opt-in):

  1. PASSIVE (always on, zero cost) — the event bus. The guard subscribes to
     every fleet connector's failure vocabulary (custom.*.refused, webhook
     rejected_* events) and to the kernel's plugin.failed. Refusal storms
     (guard_refusal_storm events inside the sliding window) raise an alert.
  2. BRIDGE PROBES (cheap, loopback only) — optional GET requests to the
     local bridge sidecars (ports 8078-8081 for fb/ig/tt/reels) through
     ctx.http with a loopback-only policy: a non-loopback URL in
     guard_bridges_json is refused at load, not probed.
  3. POOL SWEEPS (opt-in, budgeted) — the connectors' own pool-status
     actions (fb_accounts, ig_accounts, tt_accounts, reels_accounts,
     dolphin_status) are submitted as REAL kernel tasks (ctx.tasks_submit,
     one single-action tree each) and collected asynchronously through
     ctx.tasks_status. This is the sanctioned plugin-to-plugin path on the
     current kernel — there is no direct action-call primitive, and the
     guard does not pretend otherwise. Submissions are budgeted per local
     day (guard_probe_daily_budget, default 30) to stay under the kernel's
     AIA_PLUGIN_TASKS_PER_DAY (default 50).

Alerts go out through THREE doors at once, each optional in effect:
  - the event bus (custom.connector.guard.alert / .storm) — always;
  - notify-hub (a kernel task whose tree ends in notify_send) — when
    guard_alert_channel names a channel (Telegram / Discord / SMTP /
    Discourse DM are all notify-hub's business, not ours);
  - the audit journal (audit.jsonl in the fs jail) — always.

Anti-noise machinery, in the house fail-closed style:
  - alert keys are stable ("storm_refusals:facebook-connector", ...) and
    cool down for guard_alert_cooldown_min before they may fire again;
  - a connector can be MUTED for N minutes (guard_mute) while the admin
    fixes it — muted connectors still count events, they just stay quiet;
  - everything the watchdog decides lands in the audit journal.

Design boundaries (deliberate):
  - The guard takes NO part in decision hooks and blocks nothing: it is a
    pure observer (on_failure: fail-open, no hooks in the manifest).
  - The guard stores NO secrets: pool probes run inside the kernel, the
    connectors themselves own their tokens; probe results carry flags and
    summaries only, and are clipped before landing anywhere.
  - Everything is stdlib-only; the only network is loopback.

The intended Trail (see README):

    guard_watch  (Patrol, every 5-15 minutes)
    -> IF overall in (storm, degraded, down) -> guard_overview -> notify

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO              the brand hub (log tag, event namespace
                       custom.connector.guard.*, the JSONL audit trail)
  TARELGO_GUARD_STAMP  "tarelgo:connector-guard:v1" — the greppable stamp
                       on every audit line
"""
from __future__ import annotations

import json
import re
import threading
import time

PLUGIN_NAME = "connector-guard"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_GUARD_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"
EVENT_NS = "custom.connector.guard"          # custom.connector.guard.*
LOG_TAG = f"[{BRAND}:{PLUGIN_NAME}]"

STATE_FILE = "state.json"
AUDIT_FILE = "audit.jsonl"
STATE_MAX_BYTES = 262144        # keep the persisted state small and sane
AUDIT_LINE_CAP = 2000

# The fleet's pool-status probes (must match the connectors' manifests;
# unknown extra connectors keep working, they just have no dedicated probe).
FLEET_PROBES = {
    "facebook-connector": "fb_accounts",
    "instagram-connector": "ig_accounts",
    "tiktok-connector": "tt_accounts",
    "reels-connector": "reels_accounts",
    "dolphin-connector": "dolphin_status",
    "youtube-connector": "yt_accounts",
    "threads-connector": "th_accounts",
    "x-connector": "x_accounts",
    "pinterest-connector": "pin_accounts",
    "linkedin-connector": "li_accounts",
}
SUBSCRIBED_EVENTS = (
    "custom.facebook.refused",
    "custom.facebook.webhook.rejected_bad_hmac",
    "custom.facebook.webhook.rejected_no_secret",
    "custom.instagram.refused",
    "custom.instagram.webhook.rejected_bad_hmac",
    "custom.instagram.webhook.rejected_no_secret",
    "custom.tiktok.refused",
    "custom.tiktok.webhook.rejected_bad_hmac",
    "custom.tiktok.webhook.rejected_no_secret",
    "custom.reels.refused",
    "custom.reels.webhook.rejected_bad_hmac",
    "custom.reels.webhook.rejected_no_secret",
    "custom.dolphin.refused",
    "custom.youtube.refused",
    "custom.youtube.webhook.rejected",
    "custom.threads.refused",
    "custom.threads.webhook.rejected_bad_hmac",
    "custom.threads.webhook.rejected_no_secret",
    "custom.x.refused",
    "custom.x.webhook.rejected_bad_hmac",
    "custom.x.webhook.rejected_no_secret",
    "custom.pinterest.refused",
    "custom.linkedin.refused",
    "custom.linkedin.webhook.rejected_bad_hmac",
    "custom.linkedin.webhook.rejected_no_secret",
    "plugin.failed",
)
EVENT_NS_RE = re.compile(r"^custom\.([a-z0-9_-]+)\.(refused|webhook\.rejected_)")

ALERT_KINDS = ("storm_refusals", "storm_webhooks", "bridge_down",
               "sweep_fail", "token_expiry")

# Pool cards of the wave-4 connectors embed token_expires_at=<ISO> in their
# summaries; the guard parses that marker (1.1) and raises a token_expiry
# alert when the token dies inside the horizon (expired counts as "now").
TOKEN_HORIZON_RE = re.compile(r"token_expires_at=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")

_lock = threading.Lock()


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


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else ""


def _local_date(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts else _now()))


def _loopback_only(url: str) -> bool:
    """The guard probes loopback bridges ONLY — a non-loopback URL is a
    configuration error, not a target."""
    try:
        host = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://([^/:?#]+)", url or "")
        if not host:
            return False
        h = host.group(1).strip("[]").lower()
        return h in ("127.0.0.1", "localhost", "::1")
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """Tarelgo brand hub: kernel context, event counters, probe state, the
    alert machinery and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = EVENT_NS
        self.log_tag = LOG_TAG
        # in-memory sliding windows: {connector: {"refusals": [ts, ...],
        # "webhooks": [ts, ...]}} — bounded, pruned on access
        self.windows: dict[str, dict[str, list[float]]] = {}
        self.last_event: dict[str, float] = {}
        self.stats = {"events_seen": 0, "alerts": 0, "suppressed": 0,
                      "probes_submitted": 0, "probes_finalized": 0,
                      "bridge_probes": 0, "overviews": 0, "watches": 0}

    # ------------------------------------------------------------- plumbing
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

    def cfg_bool(self, key: str, default: bool = False) -> bool:
        return _as_bool(self.cfg(key, "true" if default else ""), default)

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_GUARD_STAMP, "event": event}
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
                self.ctx.event_emit(f"{self.event_ns}.{name}",
                                    _clip_obj(data, 4000))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass

    # ------------------------------------------------------------- state
    def load_state(self) -> dict:
        try:
            with open(self.ctx.data_path(STATE_FILE), "r",
                      encoding="utf-8") as fh:
                data = json.loads(fh.read()[:STATE_MAX_BYTES])
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001 — first run or damaged state
            pass
        return {}

    def save_state(self, state: dict) -> None:
        state["updated"] = _now_iso()
        try:
            with open(self.ctx.data_path(STATE_FILE), "w",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(state,
                                    ensure_ascii=False)[:STATE_MAX_BYTES])
        except Exception:  # noqa: BLE001 — state loss downgrades to memory
            pass

    # ------------------------------------------------------------- fleet
    def fleet(self) -> list[str]:
        raw = self.cfg("guard_fleet",
                       "facebook-connector,instagram-connector,"
                       "tiktok-connector,reels-connector,dolphin-connector")
        names = [n.strip() for n in raw.split(",") if n.strip()]
        return names or list(FLEET_PROBES)


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Sliding windows — the passive layer
# ---------------------------------------------------------------------------
def _window(connector: str, kind: str) -> list[float]:
    with _lock:
        win = TARELGO.windows.setdefault(connector, {})
        return win.setdefault(kind, [])


def _prune_window(connector: str, kind: str, window_min: int) -> list[float]:
    cut = _now() - window_min * 60
    with _lock:
        win = TARELGO.windows.setdefault(connector, {})
        arr = [ts for ts in win.get(kind, []) if ts >= cut]
        win[kind] = arr[-500:]          # bounded even without a clock
        return arr


def _count_event(connector: str, kind: str, ts: float | None = None) -> None:
    arr = _window(connector, kind)
    with _lock:
        arr.append(ts if ts else _now())
        del arr[:-500]
    TARELGO.last_event[connector] = ts if ts else _now()


def _connector_from_event(event_name: str, data: dict) -> str | None:
    """custom.facebook.refused -> facebook-connector; plugin.failed ->
    the plugin named in the payload (fleet members only)."""
    m = EVENT_NS_RE.match(event_name or "")
    if m:
        return f"{m.group(1)}-connector"
    if event_name == "plugin.failed":
        name = str((data or {}).get("plugin") or (data or {}).get("name") or "")
        if name in FLEET_PROBES:
            return name
    return None


def _kind_from_event(event_name: str) -> str:
    return "webhooks" if ".webhook." in (event_name or "") else "refusals"


def handle_event(envelope: dict) -> None:
    """The event-bus handler. Runs INLINE on the emitting thread — bounded,
    fast, never raises. Storm evaluation happens here so Patrol lapses do
    not hide an ongoing storm."""
    try:
        event = str((envelope or {}).get("event") or "")
        data = (envelope or {}).get("data") or {}
        connector = _connector_from_event(event, data)
        if not connector:
            return
        TARELGO.stats["events_seen"] += 1
        kind = _kind_from_event(event)
        _count_event(connector, kind)
        _storm_check(connector)
    except Exception:  # noqa: BLE001 — an observer must never be loud
        pass


def _storm_check(connector: str) -> None:
    window_min = TARELGO.cfg_int("guard_storm_window_min", 60, 1, 1440)
    threshold = TARELGO.cfg_int("guard_refusal_storm", 10, 1, 10000)
    for kind, alert_kind in (("refusals", "storm_refusals"),
                             ("webhooks", "storm_webhooks")):
        n = len(_prune_window(connector, kind, window_min))
        if n >= threshold:
            fire_alert(alert_kind, connector,
                       f"{kind} storm on {connector}: {n} failure events "
                       f"in {window_min} min (threshold {threshold})",
                       {"count": n, "window_min": window_min})


# ---------------------------------------------------------------------------
# Alert machinery — cooldown + mute + three doors
# ---------------------------------------------------------------------------
def _alerts_map(state: dict) -> dict:
    return state.setdefault("alerts", {})


def _mutes_map(state: dict) -> dict:
    return state.setdefault("mutes", {})


def _muted_until(state: dict, connector: str) -> float:
    try:
        return float(_mutes_map(state).get(connector) or 0)
    except (TypeError, ValueError):
        return 0.0


def fire_alert(kind: str, connector: str, text: str,
               data: dict | None = None) -> bool:
    """One alert through the doors: bus (always), notify-hub (when a
    channel is configured), audit (always). Cooldown + mute apply."""
    kind = kind if kind in ALERT_KINDS else "storm_refusals"
    state = TARELGO.load_state()
    if _now() < _muted_until(state, connector):
        TARELGO.stats["suppressed"] += 1
        return False
    key = f"{kind}:{connector}"
    cooldown_min = TARELGO.cfg_int("guard_alert_cooldown_min", 60, 0, 10080)
    last = 0.0
    try:
        last = float(_alerts_map(state).get(key) or 0)
    except (TypeError, ValueError):
        last = 0.0
    now = _now()
    if cooldown_min and (now - last) < cooldown_min * 60:
        TARELGO.stats["suppressed"] += 1
        return False
    _alerts_map(state)[key] = now
    TARELGO.save_state(state)
    payload = {"kind": kind, "connector": connector, "text": _clip(text, 300),
               "data": _clip_obj(data or {}, 1000), "at": _now_iso()}
    TARELGO.emit("alert", payload)
    if kind.startswith("storm"):
        TARELGO.emit("storm", payload)
    TARELGO.audit("alert", kind=kind, connector=connector, text=_clip(text, 200))
    TARELGO.log("warn", f"ALERT {kind} [{connector}]: {_clip(text, 160)}")
    channel = TARELGO.cfg("guard_alert_channel", "")
    if channel:
        _submit_notify(channel, kind, connector, text)
    TARELGO.stats["alerts"] += 1
    return True


def _submit_notify(channel: str, kind: str, connector: str, text: str) -> None:
    """Route one alert through notify-hub — as a REAL kernel task whose tree
    ends in notify_send (the sanctioned plugin-to-plugin path; the journal
    keeps the delivery evidence)."""
    agent_id, err = _pick_agent()
    if err:
        TARELGO.audit("alert.notify_refused", reason=_clip(err, 160))
        return
    title = f"[connector-guard] {kind}: {connector}"
    tree = {"act": "notify_send", "params": {
        "channel": channel[:60], "title": title[:120],
        "text": _clip(text, 900), "tag": "connector-guard"}}
    try:
        ok, detail = TARELGO.ctx.tasks_submit(agent_id, title[:120], tree)
    except Exception as exc:  # noqa: BLE001 — quota/kill switch are results
        ok, detail = False, f"{type(exc).__name__}: {_clip(exc, 150)}"
    TARELGO.audit("alert.notify", ok=bool(ok), channel=_clip(channel, 60),
                  detail=_clip(detail, 160))
    if not ok:
        TARELGO.log("warn", f"notify task refused: {_clip(detail, 140)}")


def _pick_agent() -> tuple[int | None, str]:
    """guard_agent_id config, else the first active AIKI worker, else the
    first active agent of any breed."""
    raw = TARELGO.cfg("guard_agent_id", "")
    if raw:
        try:
            return int(raw), ""
        except (TypeError, ValueError):
            pass
    try:
        rows = TARELGO.ctx.pride_list() or []
    except Exception as exc:  # noqa: BLE001 — no pride right is a result
        return None, f"pride_list unavailable: {type(exc).__name__}"
    active = [r for r in rows if str(r.get("status") or "") == "active"]
    workers = [r for r in active
               if str(r.get("breed") or "").lower() == "aiki"]
    for row in workers + active:
        try:
            return int(row["id"]), ""
        except (TypeError, ValueError, KeyError):
            continue
    return None, "no active agent in the pride — set guard_agent_id"


# ---------------------------------------------------------------------------
# Bridge probes — the cheap active layer (loopback only)
# ---------------------------------------------------------------------------
def _bridges() -> list[dict]:
    raw = TARELGO.cfg("guard_bridges_json", "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for entry in data[:20]:
        if not isinstance(entry, dict):
            continue
        name = _clip(entry.get("name") or "bridge", 40)
        url = str(entry.get("url") or "").strip()
        if url and _loopback_only(url):
            out.append({"name": name, "url": url})
    return out


def _probe_bridges(state: dict, force: bool = False) -> None:
    bridges = _bridges()
    if not bridges:
        return
    interval = TARELGO.cfg_int("guard_bridge_interval_sec", 300, 5, 86400)
    now = _now()
    cache = state.setdefault("bridges", {})
    for br in bridges:
        prev = cache.get(br["name"]) or {}
        try:
            fresh = now - float(prev.get("ts") or 0)
        except (TypeError, ValueError):
            fresh = interval + 1
        if not force and fresh < interval:
            continue
        try:
            res = TARELGO.ctx.http("GET", br["url"], timeout=6)
            ok = bool(res.get("ok")) and int(res.get("status") or 500) < 500
            cache[br["name"]] = {"ts": now, "ok": ok,
                                 "status": int(res.get("status") or 0),
                                 "error": _clip(res.get("error"), 120)}
        except Exception as exc:  # noqa: BLE001 — a dead bridge is data
            cache[br["name"]] = {"ts": now, "ok": False, "status": 0,
                                 "error": f"{type(exc).__name__}: "
                                          f"{_clip(exc, 120)}"}
        TARELGO.stats["bridge_probes"] += 1
        if not cache[br["name"]]["ok"]:
            fire_alert("bridge_down", br["name"],
                       f"bridge {br['name']} is DOWN "
                       f"({cache[br['name']].get('error') or 'HTTP '
                       + str(cache[br['name']].get('status'))})",
                       cache[br["name"]])


# ---------------------------------------------------------------------------
# Pool sweeps — the deep active layer (REAL kernel tasks, budgeted)
# ---------------------------------------------------------------------------
def _probe_budget(state: dict) -> tuple[int, int, bool]:
    budget = TARELGO.cfg_int("guard_probe_daily_budget", 30, 0, 200)
    day = state.setdefault("probe_day", {"date": _local_date(), "count": 0})
    if day.get("date") != _local_date():
        state["probe_day"] = {"date": _local_date(), "count": 0}
        day = state["probe_day"]
    try:
        used = int(day.get("count") or 0)
    except (TypeError, ValueError):
        used = 0
    return used, budget, used < budget


def _submit_sweep(state: dict, connector: str) -> tuple[bool, str]:
    """Submit ONE pool-status probe as a real kernel task. Budgeted,
    idempotent per connector (one in-flight probe at a time)."""
    action = FLEET_PROBES.get(connector)
    if not action:
        return False, f"no known pool probe for {connector}"
    sweeps = state.setdefault("sweeps", {})
    prev = sweeps.get(connector) or {}
    if prev.get("state") == "in_flight":
        return False, "probe already in flight"
    used, budget, allowed = _probe_budget(state)
    if not allowed:
        return False, (f"probe daily budget reached ({used}/{budget}) — "
                       "raise guard_probe_daily_budget or the kernel's "
                       "AIA_PLUGIN_TASKS_PER_DAY")
    agent_id, err = _pick_agent()
    if err:
        return False, err
    tree = {"act": action, "params": {}}
    name = f"connector-guard: {action} probe"
    try:
        ok, detail = TARELGO.ctx.tasks_submit(agent_id, name, tree)
    except Exception as exc:  # noqa: BLE001 — refusals are results
        ok, detail = False, f"{type(exc).__name__}: {_clip(exc, 150)}"
    TARELGO.audit("probe.submit", connector=connector, action=action,
                  ok=bool(ok), detail=_clip(detail, 160))
    if not ok:
        return False, _clip(detail, 200)
    # task id comes back inside the detail string ("task #12 ... accepted")
    m = re.search(r"task #(\d+)", str(detail))
    state["probe_day"]["count"] = used + 1
    sweeps[connector] = {"state": "in_flight",
                         "task_id": int(m.group(1)) if m else 0,
                         "submitted": _now(), "action": action}
    TARELGO.stats["probes_submitted"] += 1
    return True, "probe task submitted"


def _check_token_horizon(state: dict, connector: str, text: str) -> None:
    """connector-guard 1.1: parse the token_expires_at=<ISO> marker the
    wave-4 connectors embed in their pool cards and raise a token_expiry
    alert when the token dies inside the horizon. An already-expired
    marker alerts ONCE, labelled EXPIRED (the next green sweep with a
    fresh marker quiets it); an unparseable marker never alerts;
    guard_expiry_warn_days = 0 disables the watch entirely."""
    days = TARELGO.cfg_int("guard_expiry_warn_days", 7, 0, 365)
    if not days or not text:
        return
    match = TOKEN_HORIZON_RE.search(text)
    if not match:
        return
    expires = match.group(1)
    entry = (state.get("sweeps") or {}).get(connector) or {}
    entry["token_expires_at"] = expires
    try:
        exp_ts = time.mktime(time.strptime(expires, "%Y-%m-%dT%H:%M:%SZ")) \
            - time.timezone
        days_left = (exp_ts - _now()) / 86400.0
    except (ValueError, OverflowError, OSError):
        return
    if days_left > days:
        return
    left = ("EXPIRED" if days_left <= 0
            else f"{int(days_left) + (1 if days_left % 1 else 0)}d left")
    fire_alert("token_expiry", connector,
               f"{connector} token dies inside the {days}d horizon "
               f"({left}, expires_at={expires})",
               {"expires_at": expires, "days_left": round(days_left, 1)})


def _finalize_sweeps(state: dict) -> None:
    """Poll the in-flight probes through ctx.tasks_status and record the
    outcomes. Run statuses: ok / fail / waiting / running (kernel)."""
    sweeps = state.setdefault("sweeps", {})
    for connector, entry in list(sweeps.items()):
        if entry.get("state") != "in_flight":
            continue
        task_id = entry.get("task_id") or 0
        if not task_id:
            entry["state"] = "failed"
            entry["summary"] = "probe task id missing"
            continue
        try:
            res = TARELGO.ctx.tasks_status(task_id, limit=1)
        except Exception as exc:  # noqa: BLE001 — kernel trouble is data
            entry["last_poll_error"] = f"{type(exc).__name__}: {_clip(exc, 100)}"
            continue
        if not isinstance(res, dict) or not res.get("ok"):
            entry["last_poll_error"] = _clip((res or {}).get("error"), 140)
            continue
        runs = res.get("runs") or []
        if not runs:
            # no run row yet — the kernel thread is still picking it up
            if _now() - float(entry.get("submitted") or 0) > 600:
                entry.update({"state": "failed",
                              "summary": "no run after 600 s"})
            continue
        run = runs[0]
        status = str(run.get("status") or "")
        if status == "ok":
            card_text = str(run.get("result") or run.get("detail") or "")
            entry.update({"state": "ok", "ts": _now(),
                          "finished": run.get("finished_at") or "",
                          "summary": (_clip(card_text, 200)
                                      or "pool status action ran clean"),
                          "last_poll_error": ""})
            TARELGO.stats["probes_finalized"] += 1
            _check_token_horizon(state, connector, card_text)
        elif status in ("fail", "error"):
            err_text = str(run.get("error") or "pool status action failed")
            entry.update({"state": "failed", "ts": _now(),
                          "summary": _clip(err_text, 200),
                          "last_poll_error": ""})
            TARELGO.stats["probes_finalized"] += 1
            _check_token_horizon(state, connector,
                                 str(run.get("result") or "") + " " + err_text)
            fire_alert("sweep_fail", connector,
                       f"pool probe failed on {connector}: "
                       f"{entry.get('summary')}", {"task_id": task_id})
        # 'waiting' / 'running' / anything else — keep polling


def _sweep_if_due(state: dict) -> list[str]:
    interval = TARELGO.cfg_int("guard_sweep_interval_sec", 3600, 0, 86400)
    submitted: list[str] = []
    if interval <= 0:
        return submitted
    now = _now()
    for connector in TARELGO.fleet():
        if connector not in FLEET_PROBES:
            continue
        entry = (state.setdefault("sweeps", {}).get(connector) or {})
        if entry.get("state") == "in_flight":
            continue
        try:
            age = now - float(entry.get("ts") or entry.get("submitted") or 0)
        except (TypeError, ValueError):
            age = interval + 1
        if age < interval:
            continue
        ok, _detail = _submit_sweep(state, connector)
        if ok:
            submitted.append(connector)
    return submitted


# ---------------------------------------------------------------------------
# The health card
# ---------------------------------------------------------------------------
def _connector_row(state: dict, connector: str) -> dict:
    window_min = TARELGO.cfg_int("guard_storm_window_min", 60, 1, 1440)
    threshold = TARELGO.cfg_int("guard_refusal_storm", 10, 1, 10000)
    refusals = len(_prune_window(connector, "refusals", window_min))
    webhooks = len(_prune_window(connector, "webhooks", window_min))
    last_ts = TARELGO.last_event.get(connector, 0.0)
    sweep = dict((state.get("sweeps") or {}).get(connector) or {})
    if sweep.get("state") == "ok":
        age = _now() - float(sweep.get("ts") or 0)
        if age > 3 * max(1, TARELGO.cfg_int("guard_sweep_interval_sec",
                                            3600, 0, 86400)):
            sweep["state"] = "stale"
    bridge_entry = None
    for name, b in (state.get("bridges") or {}).items():
        if name == connector.replace("-connector", ""):
            bridge_entry = {"name": name, **b}
            break
    muted = _muted_until(state, connector)
    storm = refusals >= threshold or webhooks >= threshold
    if sweep.get("state") == "failed":
        health = "down"
    elif storm:
        health = "storm"
    elif bridge_entry is not None and not bridge_entry.get("ok"):
        health = "degraded"
    elif sweep.get("state") == "ok":
        health = "ok"
    elif refusals or webhooks:
        health = "watch"
    else:
        health = "quiet"
    return {
        "connector": connector,
        "health": health,
        "events": {"refusals_1h": refusals, "webhook_rejects_1h": webhooks},
        "storm_window_min": window_min,
        "storm_threshold": threshold,
        "last_event": _iso(last_ts),
        "probe_action": FLEET_PROBES.get(connector),
        "sweep": {"state": sweep.get("state") or "none",
                  "ts": _iso(sweep.get("ts") or sweep.get("submitted") or 0),
                  "summary": _clip(sweep.get("summary"), 160)} if sweep
                  else {"state": "none", "ts": "", "summary": ""},
        "bridge": bridge_entry,
        "muted_until": _iso(muted) if muted > _now() else "",
    }


def build_card(state: dict, warnings: list[str] | None = None) -> dict:
    warnings = list(warnings or [])
    fleet = {}
    for connector in TARELGO.fleet():
        fleet[connector] = _connector_row(state, connector)
    used, budget, _ok = _probe_budget(state)
    statuses = {row["health"] for row in fleet.values()}
    if "down" in statuses:
        overall = "down"
    elif "storm" in statuses:
        overall = "storm"
    elif "degraded" in statuses:
        overall = "degraded"
    elif statuses <= {"quiet", "watch", "none"} and not any(
            row["sweep"]["state"] == "ok" for row in fleet.values()):
        overall = "quiet"
    else:
        overall = "ok"
    unknown = [c for c in TARELGO.fleet() if c not in FLEET_PROBES]
    if unknown:
        warnings.append("no known pool probe for: " + ", ".join(unknown)
                        + " (event counting still works)")
    if not _bridges():
        warnings.append("guard_bridges_json is empty — bridge health is "
                        "not probed")
    return {
        "overall": overall,
        "fleet": fleet,
        "probe_budget": {"date": _local_date(), "used": used, "budget": budget},
        "warnings": warnings,
        "stats": dict(TARELGO.stats),
        "generated_at": _now_iso(),
        "stamp": TARELGO_GUARD_STAMP,
    }


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    subscribed = 0
    for name in SUBSCRIBED_EVENTS:
        try:
            ctx.on_event(name, handle_event)
            subscribed += 1
        except Exception:  # noqa: BLE001 — a missing bus must not kill load
            pass
    for br in _bridges():
        TARELGO.audit("bridge.registered", name=br["name"], url=br["url"])
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — "
                    f"fleet: {', '.join(TARELGO.fleet())}; {subscribed} "
                    f"event subscriptions; {len(_bridges())} bridge(s); "
                    "sweep interval "
                    f"{TARELGO.cfg_int('guard_sweep_interval_sec', 3600, 0, 86400)}s; "
                    "probe budget "
                    f"{TARELGO.cfg_int('guard_probe_daily_budget', 30, 0, 200)}/day"
                    + (f"; alerts -> notify-hub "
                       f"'{TARELGO.cfg('guard_alert_channel', '')}'"
                       if TARELGO.cfg("guard_alert_channel", "") else
                       "; alerts -> event bus + audit only"))


def on_unload(ctx) -> None:
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def action_guard_overview(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `guard_overview`: the full fleet health card."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    state = TARELGO.load_state()
    _finalize_sweeps(state)
    card = build_card(state)
    _store(run_ctx, card)
    TARELGO.stats["overviews"] += 1
    TARELGO.audit("guard.overview", overall=card["overall"],
                  fleet=len(card["fleet"]))
    return True, card


def action_guard_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `guard_check`: fresh bridge probes now + optional
    immediate pool sweep (params.probe_pool), then the card."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    state = TARELGO.load_state()
    _probe_bridges(state, force=True)
    kicked: list[str] = []
    if _as_bool(params.get("probe_pool")):
        for connector in TARELGO.fleet():
            if connector not in FLEET_PROBES:
                continue
            ok, _err = _submit_sweep(state, connector)
            if ok:
                kicked.append(connector)
    _finalize_sweeps(state)
    TARELGO.save_state(state)
    card = build_card(state, warnings=(["pool sweep kicked: " +
                                        ", ".join(kicked)] if kicked else []))
    TARELGO.audit("guard.check", kicked=kicked)
    TARELGO.emit("sweep", {"kicked": kicked, "forced_bridges": True})
    _store(run_ctx, card)
    return True, card


def action_guard_watch(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `guard_watch`: the Patrol tick. Probes bridges when
    stale, sweeps pools when due and budgeted, finalizes in-flight probes,
    re-checks storms, returns a short status line a human can scan in the
    journal."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    state = TARELGO.load_state()
    _probe_bridges(state)
    kicked = _sweep_if_due(state)
    _finalize_sweeps(state)
    for connector in TARELGO.fleet():
        _storm_check(connector)
    card = build_card(state)
    TARELGO.stats["watches"] += 1
    TARELGO.save_state(state)
    TARELGO.audit("guard.watch", overall=card["overall"], kicked=kicked)
    TARELGO.emit("watch", {"overall": card["overall"], "kicked": kicked})
    text = (f"connector-guard: overall {card['overall']}"
            + (f", probes kicked: {', '.join(kicked)}" if kicked else "")
            + ", fleet: " + ", ".join(
                f"{c}={r['health']}" for c, r in card["fleet"].items()))
    _store(run_ctx, card)
    return True, text


def action_guard_history(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `guard_history`: the last audit records (alerts, sweeps,
    storms) — the watchdog's memory of what it saw."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(200, int(params.get("n") or 20)))
    except (TypeError, ValueError):
        n = 20
    rows = []
    try:
        with open(TARELGO.ctx.data_path(AUDIT_FILE), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    rows = rows[-n:]
    try:
        run_ctx.setdefault("vars", {})["guard"] = {"history": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('event')}] "
             f"{_clip(r.get('kind') or r.get('connector') or '', 40)} "
             f"{_clip(r.get('text') or r.get('detail') or '', 80)}"
             for r in rows]
    return True, "\n".join(lines) or "the audit journal is empty"


def action_guard_mute(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `guard_mute`: {connector, minutes?} — silence one
    connector (or 'all') for N minutes (default 60, 0 = unmute) while the
    admin fixes it. Events keep counting; alerts keep quiet."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    connector = str(params.get("connector") or "").strip()
    if not connector:
        return False, ("which connector? use the plugin name "
                       "(e.g. facebook-connector) or 'all'")
    try:
        raw = params.get("minutes")
        # NOTE: an explicit 0 means UNMUTE — never fall back to 60 on it
        minutes = (60 if raw is None or str(raw).strip() == ""
                   else max(0, min(10080, int(raw))))
    except (TypeError, ValueError):
        minutes = 60
    state = TARELGO.load_state()
    mutes = _mutes_map(state)
    targets = (TARELGO.fleet() if connector == "all" else [connector])
    for t in targets:
        if minutes:
            mutes[t] = _now() + minutes * 60
        else:
            mutes.pop(t, None)
    TARELGO.save_state(state)
    TARELGO.audit("guard.mute", connector=connector, minutes=minutes)
    TARELGO.emit("muted", {"connector": connector, "minutes": minutes})
    verb = f"muted for {minutes} min" if minutes else "unmuted"
    return True, f"{connector} {verb} — events keep counting, alerts stay quiet"


# --------------------------------------------------------------------- utils
def _store(run_ctx: dict, card: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["guard"] = _clip_obj(card, 6000)
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


CTX = None
