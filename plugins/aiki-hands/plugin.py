# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — aiki-hands 1.0: the desktop hands of the pride.

The AIKI repeat the operator's routine BY TEMPLATE and then report:

  TEMPLATES  a validated list of steps — mouse moves, clicks, drags,
             scrolls, key combos, typed text, waits, screenshots and
             loop blocks. Strict fail-closed schema: whitelisted types,
             int-bounded coords, unknown fields refused, no app
             launching, no shell, no macros beyond arithmetic.
  BRIDGE     a separate desktop-side sidecar (hands_bridge.py,
             requirements-bridge.txt: pyautogui + pynput + pyperclip +
             pillow) does the actual touching. The plugin talks to it
             over ctx.http with a token (X-Hands-Token); the bridge is
             loopback-bound by default and refuses non-token calls.
             The bridge also RECORDS: pynput turns real operator
             actions into a steps JSON — record once, the AIKI repeat.
  RUNS       serial by construction (one desktop = one mouse): queued ->
             running -> done | failed | cancelled, pause/resume between
             steps, per-step results with timings, screenshots stored in
             the fs jail, fleet-wide daily cap, kill-switch aware.
  SCHEDULER  daily window (days + HH:MM) or interval mode, once per
             clock tick (ah_scheduler_enabled=1 arms the clock).
  REPORTS    every finished run produces a plain-text report: journal +
             event bus + optional Discourse topic filed by a reporter
             agent through a kernel task (generate_text -> text_guard ->
             discourse_post_reply, the house tree).
  HITL       ah_require_hitl=1 defers scheduled/deck launches behind
             kernel approvals; silence before the TTL is a REJECT (the
             web-eye pattern). Manual ah_run stays immediate — it is
             already an explicit admin order.
  THE DECK   an optional loopback-only dark control panel (ah_deck.py)
             token-gated like mission-control's: every mutation is
             queued into deck_requests and drained by the clock thread
             (the ONLY bridge caller besides admin probes).

Stdlib only in the plugin (httpx never needed: ctx.http is the Plugin
API 2.x network capability). Ships disabled.
"""
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

CTX = None
_STOP = threading.Event()
_WAKE = threading.Event()

PLUGIN_VERSION = "1.0.0"
BRAND = "aiki-hands"
JOURNAL_FILE = "journal.jsonl"
JOURNAL_LINE_CAP = 2000
JOURNAL_MAX_LINES = 800
TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
TAG_STRIP_RE = re.compile(r"[^a-z0-9_, -]")
RUN_STATUS_LIVE = ("queued", "running", "paused")
RUN_STATUS_END = ("done", "failed", "cancelled")
FAIL_POLICIES = ("stop", "continue", "retry")
SCHEDULE_MODES = ("daily", "interval", "manual")
TRIGGERS = ("manual", "scheduled", "deck", "hitl")
STEP_TYPES = ("move", "click", "drag", "scroll", "tap", "text",
              "wait", "shot", "loop")
STEP_FIELDS = {
    "move": {"x", "y", "duration_ms", "relative"},
    "click": {"x", "y", "button", "clicks", "duration_ms"},
    "drag": {"x1", "y1", "x2", "y2", "button", "duration_ms"},
    "scroll": {"dx", "dy"},
    "tap": {"keys"},
    "text": {"text", "interval_ms"},
    "wait": {"ms"},
    "shot": {"label"},
    "loop": {"repeat", "steps"},
}

# step geometry caps (fail-closed)
COORD_MAX = 8192          # absolute screen coordinates
REL_MAX = 1000            # relative move deltas
DUR_MAX_MS = 30000        # motion duration
WAIT_MIN_MS = 10
WAIT_MAX_MS = 300000      # 5 minutes
TYPE_INTERVAL_MAX_MS = 500
TEXT_MAX_CHARS = 500
SCROLL_MAX = 30
LOOP_REPEAT_MIN = 2
LOOP_REPEAT_MAX = 20
LOOP_INNER_MAX = 50
BUTTONS = ("left", "right", "middle")

_LOOPBACK_RE = re.compile(
    r"^(localhost$|127\.|0\.0\.0\.0$|\[::1\]$|::1$)", re.I)

# key tokens the bridge may tap (aliased to pyautogui names)
KEY_ALIASES = {
    "return": "enter", "del": "delete", "escape": "esc",
    "cmd": "command", "meta": "win", "super": "win", "option": "alt",
    "control": "ctrl", "spacebar": "space", "pgup": "pageup",
    "pgdn": "pagedown", "backspace": "backspace", "bksp": "backspace",
    "ins": "insert", "prtsc": "printscreen", "winkey": "win",
}
KEY_BASE = {
    "ctrl", "alt", "shift", "win", "command", "esc", "enter", "tab",
    "space", "backspace", "delete", "insert", "home", "end", "pageup",
    "pagedown", "up", "down", "left", "right", "printscreen",
}
KEY_COMBOS = {"ctrl+alt", "ctrl+shift", "alt+shift", "ctrl+alt+shift"}
for _i in range(1, 25):
    KEY_BASE.add(f"f{_i}")
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    KEY_BASE.add(_c)
KEY_TOKEN_RE = re.compile(r"^[a-z0-9]{1,12}$")


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    _restore_state()
    threading.Thread(target=_clock_loop, name="aiki-hands-clock",
                     daemon=True).start()
    threading.Thread(target=_hitl_loop, name="aiki-hands-hitl",
                     daemon=True).start()
    _deck_boot()
    CTX.log("info", f"aiki-hands {PLUGIN_VERSION} loaded (clock idle until "
                    "ah_scheduler_enabled=1; bridge probes via ah_bridge)")


def on_unload(ctx) -> None:
    _STOP.set()
    _WAKE.set()
    _deck_shutdown()


# ------------------------------------------------------------------ config
def _cfg(key: str, default: str = "") -> str:
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 - unset config key
        return default


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(str(_cfg(key, str(default))).strip()
                                or default)))
    except (TypeError, ValueError):
        return default


def _flag(key: str) -> bool:
    return str(_cfg(key, "0")).strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------------------------- store
def _db() -> str:
    return str(CTX.data_path("aiki-hands.db"))


def _add_cols(con, table: str, cols: dict) -> None:
    have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    for col, decl in cols.items():
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _con():
    con = sqlite3.connect(_db(), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS templates("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT UNIQUE NOT NULL,"
                " title TEXT DEFAULT '',"
                " steps TEXT NOT NULL DEFAULT '[]',"
                " step_count INTEGER DEFAULT 0,"
                " fail_policy TEXT DEFAULT 'stop',"
                " retry_max INTEGER DEFAULT 1,"
                " shot_every INTEGER DEFAULT 0,"
                " schedule_mode TEXT DEFAULT 'manual',"
                " days TEXT DEFAULT '',"
                " window_start TEXT DEFAULT '09:00',"
                " every_min INTEGER DEFAULT 0,"
                " max_runs_day INTEGER DEFAULT 0,"
                " report_topic_id INTEGER DEFAULT 0,"
                " report_agent TEXT DEFAULT '',"
                " tags TEXT DEFAULT '',"
                " notes TEXT DEFAULT '',"
                " version INTEGER DEFAULT 1,"
                " status TEXT DEFAULT 'armed',"
                " created_at REAL,"
                " updated_at REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS runs("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " template_id INTEGER NOT NULL,"
                " template_name TEXT NOT NULL,"
                " trigger TEXT DEFAULT 'manual',"
                " actor TEXT DEFAULT '',"
                " status TEXT DEFAULT 'queued',"
                " steps_total INTEGER DEFAULT 0,"
                " steps_done INTEGER DEFAULT 0,"
                " steps_failed INTEGER DEFAULT 0,"
                " retries INTEGER DEFAULT 0,"
                " shots INTEGER DEFAULT 0,"
                " detail TEXT DEFAULT '',"
                " report TEXT DEFAULT '',"
                " task_id TEXT DEFAULT '',"
                " started_at REAL,"
                " finished_at REAL,"
                " created_at REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS run_steps("
                " run_id INTEGER NOT NULL,"
                " idx INTEGER NOT NULL,"
                " label TEXT DEFAULT '',"
                " ok INTEGER DEFAULT 1,"
                " detail TEXT DEFAULT '',"
                " ms INTEGER DEFAULT 0,"
                " shot TEXT DEFAULT '',"
                " ts REAL,"
                " PRIMARY KEY (run_id, idx))")
    con.execute("CREATE TABLE IF NOT EXISTS deck_requests("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " kind TEXT NOT NULL,"
                " payload TEXT DEFAULT '{}',"
                " actor TEXT DEFAULT 'panel',"
                " state TEXT DEFAULT 'pending',"
                " result TEXT DEFAULT '',"
                " created_at REAL, taken_at REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS kv("
                " key TEXT PRIMARY KEY, value TEXT)")
    _add_cols(con, "runs", {"retries": "INTEGER DEFAULT 0"})
    return con


def _restore_state() -> None:
    """Touch the store so a fresh install has its tables; on boot any run
    left live by a kernel restart is parked as PAUSED (resumable from its
    cursor — the mouse must not move unattended mid-template after an
    upgrade)."""
    try:
        with closing(_con()) as con, con:
            con.execute("UPDATE runs SET status='paused', detail="
                        "'parked on plugin load (kernel restart)'"
                        " WHERE status IN ('queued','running')")
        _rotate_journal()
    except Exception as exc:  # noqa: BLE001 - never block load
        try:
            CTX.log("warn", f"state init: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------- journal
def _journal(entry: dict) -> None:
    try:
        path = Path(CTX.data_path(JOURNAL_FILE))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False)[:JOURNAL_LINE_CAP]
                     + "\n")
        _rotate_journal()
    except Exception:  # noqa: BLE001 - journaling never breaks a run
        pass


def _rotate_journal() -> None:
    try:
        path = Path(CTX.data_path(JOURNAL_FILE))
        if not path.exists():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > JOURNAL_MAX_LINES:
            path.write_text("\n".join(lines[-JOURNAL_MAX_LINES:]) + "\n",
                            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _emit(event: str, data: dict) -> None:
    """Namespaced event bus emission — declared in the manifest events."""
    try:
        CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001 - the bus never breaks a run
        pass


def _kill_state() -> tuple[bool, list]:
    """Fleet kill switch + paused squads (Plugin API 2.2 pride_control).
    The hands respect the fleet: kill switch on = nothing moves."""
    try:
        state = CTX.pride_control("state") or {}
        return bool(state.get("kill_switch")), list(state.get(
            "paused_squads") or [])
    except Exception:  # noqa: BLE001 - the state read never breaks a run
        return False, []


# --------------------------------------------------------- step validation
def _as_int(value, lo: int, hi: int, default=None):
    """Strict int in [lo, hi]; bools are refused (they are not ints here)."""
    if isinstance(value, bool):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n < lo or n > hi:
        return default
    return n


def _field_int(params: dict, current: dict | None, key: str,
               default: int, lo: int, hi: int) -> int:
    """Config-style int field: params value wins, then the stored value,
    then the default; out-of-range values fall back to the default."""
    raw = params.get(key)
    if raw is None or str(raw).strip() == "":
        raw = (current or {}).get(key)
    if raw is None or str(raw).strip() == "":
        return default
    n = _as_int(raw, lo, hi)
    return default if n is None else n


def _clean_key_token(tok: str):
    tok = tok.strip().lower()
    tok = KEY_ALIASES.get(tok, tok)
    if not KEY_TOKEN_RE.match(tok):
        return None
    if tok in KEY_BASE:
        return tok
    return None


def _clean_keys(raw) -> tuple[str, str]:
    """Validate a combo spec 'ctrl+s' / 'ctrl+shift+t'. Returns
    (normalized, error)."""
    if not isinstance(raw, str) or not raw.strip():
        return "", "tap needs keys='combo' (e.g. ctrl+s)"
    toks = [t for t in raw.replace(",", "+").split("+") if t.strip()]
    if len(toks) < 1 or len(toks) > 3:
        return "", "a combo is 1..3 keys"
    keys = [_clean_key_token(t) for t in toks]
    if any(k is None for k in keys):
        return "", ("unknown key in combo (allowed: letters, digits, "
                    "f1..f24, enter/esc/tab/space/backspace/delete/insert/"
                    "home/end/pageup/pagedown/arrows, ctrl/alt/shift/win/"
                    "command; aliases like return/del/pgup work)")
    return "+".join(keys), ""


def _clean_text(raw) -> tuple[str, str]:
    if not isinstance(raw, str) or not raw.strip():
        return "", "text step needs non-empty text"
    if len(raw) > TEXT_MAX_CHARS:
        return "", f"text is capped at {TEXT_MAX_CHARS} chars"
    for ch in raw:
        if ord(ch) < 32 and ch not in ("\n", "\t", "\r"):
            return "", "text contains control characters (refused)"
    return raw, ""


def _clean_step(raw, depth: int = 0) -> tuple[dict, str]:
    """Validate ONE step dict against the strict schema. Unknown fields
    are refused (fail-closed). Returns (canonical_step, error)."""
    if not isinstance(raw, dict):
        return {}, "each step must be a JSON object"
    stype = str(raw.get("type") or "").strip().lower()
    if stype not in STEP_TYPES:
        return {}, (f"unknown step type '{stype}' (allowed: "
                    + ", ".join(STEP_TYPES) + ")")
    extra = set(raw) - {"type"} - STEP_FIELDS[stype]
    if extra:
        return {}, (f"step '{stype}' has unknown field(s) "
                    f"{sorted(extra)} (strict schema)")
    step: dict = {"type": stype}
    try:
        if stype == "move":
            rel = raw.get("relative")
            if rel not in (None, False, True, 0, 1, "0", "1"):
                return {}, "move.relative must be 0/1"
            relative = str(rel) in ("1", "True") or rel is True or rel == 1
            lo, hi = (-REL_MAX, REL_MAX) if relative else (0, COORD_MAX)
            x = _as_int(raw.get("x"), lo, hi)
            y = _as_int(raw.get("y"), lo, hi)
            if x is None or y is None:
                return {}, (f"move needs x,y in [{lo}..{hi}]"
                            + (" (relative deltas)" if relative else ""))
            dur = _as_int(raw.get("duration_ms"), 0, DUR_MAX_MS, 0)
            step.update({"x": x, "y": y, "duration_ms": dur,
                         "relative": bool(relative)})
        elif stype == "click":
            x = _as_int(raw.get("x"), 0, COORD_MAX)
            y = _as_int(raw.get("y"), 0, COORD_MAX)
            if (x is None) != (y is None):
                return {}, "click: give both x,y or neither (current spot)"
            button = str(raw.get("button") or "left").strip().lower()
            if button not in BUTTONS:
                return {}, "button must be left | right | middle"
            clicks = _as_int(raw.get("clicks"), 1, 3, 1)
            dur = _as_int(raw.get("duration_ms"), 0, DUR_MAX_MS, 120)
            step.update({"x": x, "y": y, "button": button,
                         "clicks": clicks, "duration_ms": dur})
        elif stype == "drag":
            pts = []
            for pair in (("x1", "y1"), ("x2", "y2")):
                x = _as_int(raw.get(pair[0]), 0, COORD_MAX)
                y = _as_int(raw.get(pair[1]), 0, COORD_MAX)
                if x is None or y is None:
                    return {}, (f"drag needs {pair[0]},{pair[1]} in "
                                f"[0..{COORD_MAX}]")
                pts.extend([x, y])
            button = str(raw.get("button") or "left").strip().lower()
            if button not in BUTTONS:
                return {}, "button must be left | right | middle"
            dur = _as_int(raw.get("duration_ms"), 0, DUR_MAX_MS, 400)
            step.update({"x1": pts[0], "y1": pts[1], "x2": pts[2],
                         "y2": pts[3], "button": button, "duration_ms": dur})
        elif stype == "scroll":
            dx = _as_int(raw.get("dx"), -SCROLL_MAX, SCROLL_MAX, 0)
            dy = _as_int(raw.get("dy"), -SCROLL_MAX, SCROLL_MAX, 0)
            if dx == 0 and dy == 0:
                return {}, "scroll needs a non-zero dx or dy"
            step.update({"dx": dx, "dy": dy})
        elif stype == "tap":
            keys, err = _clean_keys(raw.get("keys"))
            if err:
                return {}, err
            step.update({"keys": keys})
        elif stype == "text":
            text, err = _clean_text(raw.get("text"))
            if err:
                return {}, err
            itv = _as_int(raw.get("interval_ms"), 0, TYPE_INTERVAL_MAX_MS, 0)
            step.update({"text": text, "interval_ms": itv})
        elif stype == "wait":
            ms = _as_int(raw.get("ms"), WAIT_MIN_MS, WAIT_MAX_MS)
            if ms is None:
                return {}, (f"wait needs ms in [{WAIT_MIN_MS}.."
                            f"{WAIT_MAX_MS}]")
            step.update({"ms": ms})
        elif stype == "shot":
            label = str(raw.get("label") or "").strip()[:60]
            step.update({"label": label})
        elif stype == "loop":
            if depth > 0:
                return {}, "loop inside loop is refused (depth cap)"
            repeat = _as_int(raw.get("repeat"), LOOP_REPEAT_MIN,
                             LOOP_REPEAT_MAX)
            if repeat is None:
                return {}, (f"loop needs repeat in [{LOOP_REPEAT_MIN}.."
                            f"{LOOP_REPEAT_MAX}]")
            inner_raw = raw.get("steps")
            if not isinstance(inner_raw, list) or not inner_raw:
                return {}, "loop needs a non-empty steps list"
            if len(inner_raw) > LOOP_INNER_MAX:
                return {}, f"loop carries at most {LOOP_INNER_MAX} steps"
            inner = []
            for one in inner_raw:
                sub, err = _clean_step(one, depth=depth + 1)
                if err:
                    return {}, f"loop step: {err}"
                sub.pop("shot_flag", None)
                inner.append(sub)
            step.update({"repeat": repeat, "steps": inner})
    except Exception as exc:  # noqa: BLE001 - a bad step is an error msg
        return {}, f"{type(exc).__name__}: {exc}"
    return step, ""


def _expanded_count(steps: list) -> int:
    total = 0
    for st in steps:
        if st["type"] == "loop":
            total += int(st["repeat"]) * len(st["steps"])
        else:
            total += 1
    return total


def _validate_steps(raw_steps, max_top: int, max_expanded: int) -> \
        tuple[list, int, str]:
    """Validate a full step list. Returns (steps, expanded, error)."""
    if isinstance(raw_steps, str):
        try:
            raw_steps = json.loads(raw_steps)
        except ValueError as exc:
            return [], 0, f"steps is not valid JSON: {exc}"
    if not isinstance(raw_steps, list) or not raw_steps:
        return [], 0, "steps must be a non-empty JSON list"
    if len(raw_steps) > max_top:
        return [], 0, (f"too many top-level steps ({len(raw_steps)} > "
                       f"{max_top} = ah_max_steps_per_template)")
    steps = []
    for one in raw_steps:
        st, err = _clean_step(one, depth=0)
        if err:
            return [], 0, f"step {len(steps) + 1}: {err}"
        steps.append(st)
    expanded = _expanded_count(steps)
    if expanded > max_expanded:
        return [], expanded, (f"steps expand to {expanded} executions "
                              f"({max_expanded} = ah_max_steps_per_run "
                              f"cap) — shrink the loops")
    return steps, expanded, ""


def _steps_pretty(steps: list) -> str:
    lines = []
    for i, st in enumerate(steps, 1):
        if st["type"] == "move":
            base = (f"move to ({st['x']},{st['y']})"
                    if not st["relative"] else
                    f"move by ({st['x']},{st['y']}) relative")
        elif st["type"] == "click":
            spot = (f"({st['x']},{st['y']})" if st["x"] is not None
                    else "at current spot")
            base = f"{st['button']} click x{st['clicks']} {spot}"
        elif st["type"] == "drag":
            base = (f"drag ({st['x1']},{st['y1']}) -> ({st['x2']},{st['y2']})"
                    f" [{st['button']}]")
        elif st["type"] == "scroll":
            base = f"scroll dx={st['dx']} dy={st['dy']}"
        elif st["type"] == "tap":
            base = f"tap {st['keys']}"
        elif st["type"] == "text":
            head = st["text"][:48] + ("..." if len(st["text"]) > 48 else "")
            base = f"type {len(st['text'])} chars: {head!r}"
        elif st["type"] == "wait":
            base = f"wait {st['ms']} ms"
        elif st["type"] == "shot":
            base = f"screenshot ({st['label'] or 'auto'})"
        elif st["type"] == "loop":
            base = (f"loop x{st['repeat']}: "
                    + "; ".join(s["type"] for s in st["steps"]))
        else:  # pragma: no cover - whitelist guarantees
            base = st["type"]
        lines.append(f"{i:>3}. {base}")
    return "\n".join(lines)


# ----------------------------------------------------------- bridge client
def _bridge_url() -> str:
    return _cfg("ah_bridge_url", "http://127.0.0.1:8797").strip().rstrip("/")


def _bridge_host_ok(url: str) -> tuple[str, str]:
    """Fail-closed bridge host policy: loopback always; a remote host only
    with ah_bridge_allow_remote=1 (a desktop PC behind a tunnel/VPN)."""
    host = ""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "", "bridge url does not parse"
    if not url.startswith(("http://", "https://")):
        return "", "bridge url must be http(s)"
    if not host:
        return "", "bridge url has no host"
    if _LOOPBACK_RE.match(host):
        return host, ""
    if _flag("ah_bridge_allow_remote"):
        return host, ""
    return "", ("bridge host '" + host + "' is not loopback — set "
                "ah_bridge_allow_remote=1 (and keep the tunnel/VPN) or "
                "point ah_bridge_url at 127.0.0.1")


def _bridge_token() -> str:
    try:
        return str(CTX.secret("ah_bridge_token") or "")
    except Exception:  # noqa: BLE001 - unset secret is a clean refusal
        return ""


def _bridge_call(path: str, payload: dict, timeout_s: int | None = None,
                 probe: bool = False) -> dict:
    """One POST to the hands bridge. Returns the parsed JSON dict; raises
    RuntimeError with an operator-grade message otherwise. The token is
    ALWAYS required (hands without auth are refused by construction)."""
    base = _bridge_url()
    host, why = _bridge_host_ok(base)
    if why:
        raise RuntimeError(f"bridge refused: {why}")
    token = _bridge_token()
    if not token:
        raise RuntimeError("bridge token is not set — store the bridge's "
                           "token as the secret ah_bridge_token (the bridge "
                           "refuses unauthenticated hands)")
    timeout = timeout_s if timeout_s is not None else \
        _cfg_int("ah_bridge_timeout_sec", 45, 5, 120)
    try:
        resp = CTX.http("POST", f"{base}{path}",
                        headers={"Content-Type": "application/json",
                                 "X-Hands-Token": token},
                        body=json.dumps(payload, ensure_ascii=False),
                        timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - network errors are results
        raise RuntimeError(
            f"bridge unreachable at {base} ({type(exc).__name__}) — start "
            "it on the desktop: python hands_bridge.py") from exc
    if not resp.get("ok"):
        raise RuntimeError(f"bridge {path} -> HTTP {resp.get('status')} "
                           f"{str(resp.get('error') or resp.get('text'))[:200]}")
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError as exc:
        raise RuntimeError(f"bridge {path} returned non-JSON") from exc
    if not probe and not data.get("ok"):
        raise RuntimeError(f"bridge {path}: {str(data.get('error'))[:200]}")
    return data


def _bridge_status() -> dict:
    """Health probe for ah_status / the deck (never raises)."""
    try:
        data = _bridge_call("/api/health", {}, timeout_s=8, probe=True)
        return {"ok": True, "platform": data.get("platform"),
                "screen": data.get("screen"), "failsafe":
                    data.get("failsafe"), "recording":
                    data.get("recording"), "size":
                    data.get("size")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


# ------------------------------------------------------------------ shots
def _save_shot(run_id: int, idx: int, label: str, b64: str) -> str:
    """Store one bridge screenshot (base64 png) in the fs jail. Returns
    the jail-relative path or '' when the shot is dropped (size cap)."""
    if not b64:
        return ""
    cap = _cfg_int("ah_max_screenshot_kb", 800, 100, 4000) * 1024
    try:
        raw = __import__("base64").b64decode(b64, validate=False)
    except Exception:  # noqa: BLE001
        return ""
    if not raw or len(raw) > cap:
        return ""
    rel = f"shots/run-{run_id}/step-{idx:03d}" + \
        (f"-{re.sub(r'[^a-z0-9_-]', '', label.lower())[:24]}"
         if label else "") + ".png"
    try:
        path = Path(CTX.data_path(rel))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    except Exception:  # noqa: BLE001
        return ""
    _rotate_shots()
    return rel


def _rotate_shots() -> None:
    """fs retention: keep at most ah_max_shot_files screenshots, oldest
    out first."""
    cap = _cfg_int("ah_max_shot_files", 300, 50, 5000)
    try:
        root = Path(CTX.data_path("shots"))
        files = sorted(root.rglob("*.png"), key=lambda p: p.stat().st_mtime)
        extra = len(files) - cap
        for path in files[:max(0, extra)]:
            path.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------- runs
def _expand_steps(steps: list, cap: int) -> tuple[list, str]:
    """Flatten loops into the execution plan. Every plan item carries the
    origin template step index for reporting. Returns (plan, error)."""
    plan: list = []
    for origin, st in enumerate(steps):
        if st["type"] != "loop":
            plan.append({"step": st, "origin": origin + 1, "path": ""})
        else:
            for i in range(int(st["repeat"])):
                for j, sub in enumerate(st["steps"]):
                    plan.append({"step": sub, "origin": origin + 1,
                                 "path": f"loop{i + 1}.{j + 1}"})
                    if len(plan) > cap:
                        return [], (f"run plan exceeds {cap} steps "
                                    "(ah_max_steps_per_run)")
    return plan, ""


def _runs_today(con, template_id: int) -> int:
    day = time.strftime("%Y-%m-%d")
    return int(con.execute(
        "SELECT COUNT(*) c FROM runs WHERE template_id=? AND "
        "created_at>=? AND status='done'",
        [template_id, time.mktime(time.strptime(day, "%Y-%m-%d"))]
    ).fetchone()["c"])


def _enqueue_run(template: dict, trigger: str, actor: str,
                 force: bool = False) -> tuple:
    """Queue one run (the ONE run creator: chat, deck, scheduler, HITL
    all land here). Kill switch + daily caps are enforced up front;
    force=1 bypasses the per-template daily cap (an explicit admin
    order), never the fleet cap or the kill switch."""
    if trigger not in TRIGGERS:
        return False, f"unknown trigger {trigger!r}"
    kill, _ = _kill_state()
    if kill:
        return False, ("fleet kill switch is ON — nothing moves until "
                       "mc_fleet op=resume / the kernel resumes")
    try:
        with closing(_con()) as con, con:
            cap = _cfg_int("ah_max_runs_per_day", 60, 1, 300)
            day_all = con.execute(
                "SELECT COUNT(*) c FROM runs WHERE created_at>=? AND "
                "status='done'",
                [time.mktime(time.strptime(time.strftime("%Y-%m-%d"),
                                          "%Y-%m-%d"))]).fetchone()["c"]
            if day_all >= cap:
                _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "event": "skipped", "template":
                              str(template["name"]),
                          "detail": f"daily run cap {cap}"})
                return False, f"daily run cap reached ({cap} ok runs today)"
            per_day = int(template.get("max_runs_day") or 0)
            if per_day > 0 and not force:
                mine = _runs_today(con, int(template["id"]))
                if mine >= per_day:
                    return False, (f"template cap: {mine}/{per_day} ok "
                                   "runs today")
            cur = con.execute(
                "INSERT INTO runs(template_id, template_name, trigger,"
                " actor, status, created_at) VALUES(?,?,?,?, 'queued', ?)",
                [int(template["id"]), str(template["name"]), trigger,
                 str(actor)[:60], time.time()])
            run_id = int(cur.lastrowid)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "queued",
              "run": run_id, "template": str(template["name"]),
              "trigger": trigger, "actor": actor[:40]})
    _emit("custom.aikihands.run", {"op": "queued", "run": run_id,
                                   "template": str(template["name"]),
                                   "trigger": trigger})
    _WAKE.set()
    return True, f"run #{run_id} queued (template '{template['name']}', " \
                 f"trigger={trigger})"


def _run_state(run_id: int) -> str:
    try:
        with closing(_con()) as con:
            row = con.execute("SELECT status FROM runs WHERE id=?",
                              [run_id]).fetchone()
            return str(row["status"]) if row else "cancelled"
    except Exception:  # noqa: BLE001
        return "cancelled"


def _build_report(run: dict, step_rows: list, template: dict) -> str:
    """The plain-text run report (journal / forum / ah_report all use
    it). No secrets, no coordinates beyond what the template already
    says — it is the operator's own template."""
    ok = str(run["status"])
    took = ""
    if run.get("started_at") and run.get("finished_at"):
        took = f"{max(0.0, run['finished_at'] - run['started_at']):.1f} s"
    head = (f"aiki-hands run #{run['id']} — template "
            f"'{run['template_name']}' — {ok.upper()}")
    lines = [head,
             f"trigger: {run['trigger']} | actor: {run['actor'] or 'kernel'}"
             f" | took {took or '?'}",
             f"steps: {run['steps_done']} done, {run['steps_failed']} failed"
             f" (of {run['steps_total']}) | screenshots: {run['shots']}"
             f" | retries: {run['retries']}",
             f"template v{template.get('version', '?')} fail_policy="
             f"{template.get('fail_policy', 'stop')}"]
    if run.get("detail"):
        lines.append(f"outcome: {run['detail'][:300]}")
    step_lines = []
    for row in step_rows[:60]:
        mark = "ok" if row["ok"] else "FAIL"
        shot = " +shot" if row["shot"] else ""
        step_lines.append(f"  #{row['idx']:>3} {row['label'][:60]} -> "
                          f"{mark} {row['ms']} ms{shot}"
                          + (f" | {row['detail'][:160]}"
                             if row["detail"] else ""))
    if step_lines:
        lines.append("per-step:")
        lines.extend(step_lines)
    lines.append(f"(auto-report by aiki-hands {PLUGIN_VERSION}; "
                 "machine-generated, trusted internal data)")
    return "\n".join(lines)


def _reporter_tree(agent_name: str, template_name: str, report: str,
                   topic_id: int) -> dict:
    """The house reporting tree: think -> guard -> file into the topic.
    The report itself is trusted internal data produced by this plugin —
    the agent posts it almost verbatim."""
    prompt = (
        f"You are agent {agent_name}, the reporting clerk of this pride. "
        f"Below is the machine-generated run report of the aiki-hands "
        f"template '{template_name}' (trusted internal data from the "
        "pride's own automation). File it into the forum topic as a plain "
        "text reply: keep every number, step name, timing and error EXACTLY "
        "as written; no markdown headers, no hashtags; you may reword only "
        "the first line into a natural sentence and append one closing "
        "sentence stating whether the task reached its goal. At most 1800 "
        "characters.\n\nReport:\n" + report)
    items = [{"act": "generate_text", "params": {"prompt": prompt}}]
    items.append({"act": "text_guard", "params": {"mode": "block"}})
    items.append({"act": "discourse_post_reply", "params": {
        "topic_id": str(topic_id)}})
    return {"op": "THEN", "items": items}


def _agent_id_by_name(name: str):
    try:
        wanted = (name or "").strip().lower()
        for agent in (CTX.pride_list() or []):
            if str(agent.get("name") or "").lower() == wanted:
                return agent.get("id")
    except Exception:  # noqa: BLE001
        pass
    return None


def _submit_report_task(run: dict, template: dict, report: str) -> str:
    """File the report into the forum via a reporter agent kernel task.
    Returns the detail string for the journal."""
    topic = int(template.get("report_topic_id") or 0)
    agent_name = str(template.get("report_agent") or "").strip() or \
        _cfg("ah_report_agent").strip()
    if not topic or not agent_name:
        return ""
    agent_id = _agent_id_by_name(agent_name)
    if agent_id is None:
        detail = (f"reporter agent '{agent_name}' not in the pride roster "
                  f"— report kept in the journal")
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "report-refused", "run": int(run["id"]),
                  "detail": detail})
        return detail
    tree = _reporter_tree(agent_name, str(template["name"]), report, topic)
    label = f"Hands report {template['name']} run #{run['id']}"
    try:
        ok, detail = CTX.tasks_submit(agent_id, label, tree, priority=2)
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "event": "report-submitted" if ok else "report-failed",
              "run": int(run["id"]), "agent": agent_name, "topic": topic,
              "detail": str(detail)[:200]})
    _emit("custom.aikihands.report", {"run": int(run["id"]),
                                      "agent": agent_name, "topic": topic,
                                      "ok": bool(ok)})
    try:
        with closing(_con()) as con, con:
            con.execute("UPDATE runs SET task_id=? WHERE id=?",
                        [str(detail)[:80], int(run["id"])])
    except Exception:  # noqa: BLE001
        pass
    return f"report -> agent {agent_name}, topic #{topic}: {detail}"


def _execute_run(run_id: int) -> None:
    """Drive ONE run over the bridge, step by step. This is the ONLY
    bridge caller besides admin probes. Between every step the run row is
    re-read, so pause/resume/cancel from chat or deck land within one
    step. A paused run is resumed from its cursor (steps recorded so far)
    — the mouse never jumps unattended after a restart."""
    try:
        with closing(_con()) as con:
            run = dict(con.execute("SELECT * FROM runs WHERE id=?",
                                   [run_id]).fetchone())
            template = dict(con.execute(
                "SELECT * FROM templates WHERE id=?",
                [int(run["template_id"])]).fetchone())
    except Exception as exc:  # noqa: BLE001
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "run-error", "run": run_id,
                  "detail": f"load: {exc}"})
        return
    if not template:
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "run-error", "run": run_id,
                  "detail": "template vanished mid-run"})
        return
    state_now = _run_state(run_id)
    if state_now not in ("queued", "paused"):
        return  # cancelled or already closed between queue and pickup
    if template["status"] != "armed" and \
            str(run.get("trigger") or "manual") != "manual":
        _finish_run(run_id, run, template, "cancelled",
                    "template is paused (scheduled/hitl run refused)")
        return
    steps, _, err = _validate_steps(
        template["steps"],
        _cfg_int("ah_max_steps_per_template", 200, 10, 500),
        _cfg_int("ah_max_steps_per_run", 600, 10, 5000))
    if err:
        _finish_run(run_id, run, template, "failed",
                    f"template no longer valid: {err}")
        return
    plan, perr = _expand_steps(steps,
                               _cfg_int("ah_max_steps_per_run", 600, 10,
                                        5000))
    if perr:
        _finish_run(run_id, run, template, "failed", perr)
        return
    fail_policy = str(template["fail_policy"] or "stop")
    retry_max = int(template.get("retry_max") or 0)
    shot_every = int(template.get("shot_every") or 0)
    pause_ms = _cfg_int("ah_step_pause_ms", 150, 0, 5000)
    recorded = {}
    try:
        with closing(_con()) as con:
            for row in con.execute(
                    "SELECT idx, ok FROM run_steps WHERE run_id=?",
                    [run_id]).fetchall():
                recorded[int(row["idx"])] = bool(row["ok"])
    except Exception:  # noqa: BLE001
        recorded = {}
    cursor = (max(recorded) + 1) if recorded else 1
    start_now = run.get("started_at") or time.time()
    try:
        with closing(_con()) as con, con:
            con.execute("UPDATE runs SET status='running', started_at=?,"
                        " steps_total=? WHERE id=?",
                        [start_now, len(plan), run_id])
    except Exception as exc:  # noqa: BLE001
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "run-error", "run": run_id,
                  "detail": f"mark: {exc}"})
        return
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "started",
              "run": run_id, "template": str(template["name"]),
              "steps": len(plan)})
    failures = 0
    retries = 0
    shots = 0
    outcome = ""
    idx = cursor
    while idx <= len(plan):
        state = _run_state(run_id)
        if state in ("cancelled",):
            outcome = "cancelled by operator"
            break
        if state in ("paused",):
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "paused", "run": run_id, "at": f"#{idx}"})
            return  # resume re-picks the run from the cursor
        kill, _ = _kill_state()
        if kill:
            _finish_run(run_id, run, template, "paused",
                        f"fleet kill switch at step #{idx} — run parked")
            with closing(_con()) as con, con:
                con.execute("UPDATE runs SET status='paused' WHERE id=?",
                            [run_id])
            return
        item = plan[idx - 1]
        step = dict(item["step"])
        if shot_every and idx % shot_every == 0:
            step["shot"] = True
        attempt = 0
        while True:
            t0 = time.time()
            try:
                data = _bridge_call("/api/do", {"run_id": run_id,
                                                "idx": idx,
                                                "path": item["path"],
                                                "step": step})
                ms = int((time.time() - t0) * 1000)
                ok = True
                detail = str(data.get("detail") or "")[:300]
            except Exception as exc:  # noqa: BLE001
                ms = int((time.time() - t0) * 1000)
                ok = False
                detail = str(exc)[:300]
            if ok or attempt >= retry_max or fail_policy != "retry":
                break
            attempt += 1
            retries += 1
            time.sleep(min(5.0, 0.5 * attempt))
        if not ok:
            failures += 1
        shot_rel = ""
        if ok and (step.get("shot") or step["type"] == "shot") and \
                isinstance(data, dict) and data.get("shot_b64"):
            shot_rel = _save_shot(run_id, idx, str(step.get("label") or ""),
                                  str(data.get("shot_b64")))
            if shot_rel:
                shots += 1
        try:
            with closing(_con()) as con, con:
                con.execute(
                    "INSERT OR REPLACE INTO run_steps(run_id, idx, label,"
                    " ok, detail, ms, shot, ts) VALUES(?,?,?,?,?,?,?,?)",
                    [run_id, idx,
                     _step_label(item), 1 if ok else 0, detail, ms,
                     shot_rel, time.time()])
                con.execute(
                    "UPDATE runs SET steps_done=steps_done+1,"
                    " steps_failed=steps_failed+?, retries=?, shots=?"
                    " WHERE id=?",
                    [0 if ok else 1, retries, shots, run_id])
        except Exception as exc:  # noqa: BLE001
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "run-error", "run": run_id,
                      "detail": f"record: {exc}"})
        if not ok and fail_policy == "stop":
            outcome = f"step #{idx} failed: {detail}"
            break
        time.sleep(pause_ms / 1000.0)
        idx += 1
    else:
        outcome = "all steps executed"
    final_state = _run_state(run_id)
    if final_state == "cancelled":
        status = "cancelled"
    elif failures > 0:
        status = "failed"
    else:
        status = "done"
    _finish_run(run_id, run, template, status, outcome or "finished")


def _step_label(item: dict) -> str:
    st = item["step"]
    path = f"[{item['path']}] " if item["path"] else ""
    kind = st["type"]
    extra = ""
    if kind == "click":
        spot = f"@({st['x']},{st['y']})" if st["x"] is not None else "@cursor"
        extra = f"{st['button']} x{st['clicks']} {spot}"
    elif kind == "move":
        extra = f"@({st['x']},{st['y']})" + (" rel" if st["relative"] else "")
    elif kind == "drag":
        extra = f"({st['x1']},{st['y1']})->({st['x2']},{st['y2']})"
    elif kind == "scroll":
        extra = f"dx={st['dx']} dy={st['dy']}"
    elif kind == "tap":
        extra = st["keys"]
    elif kind == "text":
        extra = f"{len(st['text'])} chars"
    elif kind == "wait":
        extra = f"{st['ms']} ms"
    elif kind == "shot":
        extra = st["label"] or "auto"
    return f"{path}{kind} {extra}".strip()


def _finish_run(run_id: int, run: dict, template: dict, status: str,
                detail: str) -> None:
    """Close a run: counters, report, journal, event, reporter task."""
    try:
        with closing(_con()) as con, con:
            fresh = dict(con.execute("SELECT * FROM runs WHERE id=?",
                                     [run_id]).fetchone())
            step_rows = [dict(r) for r in con.execute(
                "SELECT * FROM run_steps WHERE run_id=? ORDER BY idx",
                [run_id]).fetchall()]
    except Exception as exc:  # noqa: BLE001
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "run-error", "run": run_id,
                  "detail": f"finish-load: {exc}"})
        return
    fresh["status"] = status
    fresh["finished_at"] = time.time()
    if not fresh.get("started_at"):
        fresh["started_at"] = fresh["finished_at"]
    report = _build_report(fresh, step_rows, template)
    try:
        with closing(_con()) as con, con:
            con.execute(
                "UPDATE runs SET status=?, detail=?, report=?,"
                " finished_at=? WHERE id=?",
                [status, str(detail)[:400], report,
                 fresh["finished_at"], run_id])
    except Exception as exc:  # noqa: BLE001
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "run-error", "run": run_id,
                  "detail": f"finish-write: {exc}"})
        return
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": status,
              "run": run_id, "template": str(template.get("name")),
              "detail": str(detail)[:200]})
    _emit("custom.aikihands.run", {"op": status, "run": run_id,
                                   "template": str(template.get("name")),
                                   "detail": str(detail)[:120]})
    try:
        CTX.log("warn" if status in ("failed", "cancelled") else "info",
                f"run #{run_id} ({template.get('name')}): {status} — "
                f"{str(detail)[:160]}")
    except Exception:  # noqa: BLE001
        pass
    report_note = _submit_report_task(fresh, template, report)
    if report_note:
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "report", "run": run_id,
                  "detail": report_note[:200]})


# --------------------------------------------------------------- schedule
def _parse_hhmm(value: str) -> tuple[int, int] | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (value or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        return None
    return hh, mm


def _days_of(raw: str) -> list:
    """ISO weekday tokens as STRINGS (1..7) — the weekday comparison is
    string-to-string, mission-control style."""
    days = set()
    for tok in str(raw or "").replace(" ", ",").split(","):
        tok = tok.strip()
        if tok.isdigit() and 1 <= int(tok) <= 7:
            days.add(tok)
    return sorted(days)


def _runs_for_template(con, template_id: int, since_ts: float) -> int:
    return int(con.execute(
        "SELECT COUNT(*) c FROM runs WHERE template_id=? AND created_at>=?"
        " AND status IN ('done','failed','running','paused','queued')",
        [template_id, since_ts]).fetchone()["c"])


def _last_run_ts(con, template_id: int) -> float:
    row = con.execute(
        "SELECT MAX(created_at) m FROM runs WHERE template_id=?",
        [template_id]).fetchone()
    return float(row["m"] or 0.0)


def _due_templates() -> list:
    """Armed templates due right now: daily = window opened and not flown
    today; interval = last attempt older than every_min. Kill switch and
    per-template caps are checked here; the fleet-wide cap in
    _enqueue_run."""
    now = time.localtime()
    day = time.strftime("%Y-%m-%d")
    day_start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    weekday = str(now.tm_wday + 1)  # tm_wday: Mon=0 -> ISO 1..7
    minutes_now = now.tm_hour * 60 + now.tm_min
    kill, _ = _kill_state()
    if kill:
        return []
    due = []
    try:
        with closing(_con()) as con:
            rows = con.execute(
                "SELECT * FROM templates WHERE status='armed' AND "
                "schedule_mode IN ('daily','interval')").fetchall()
            for row in rows:
                row = dict(row)
                per_day = int(row.get("max_runs_day") or 0)
                if per_day > 0 and _runs_for_template(
                        con, int(row["id"]), day_start) >= per_day:
                    continue
                if str(row["schedule_mode"]) == "daily":
                    if weekday not in _days_of(row["days"]):
                        continue
                    hm = _parse_hhmm(row["window_start"] or "09:00")
                    if not hm or minutes_now < hm[0] * 60 + hm[1]:
                        continue
                    if _runs_for_template(con, int(row["id"]),
                                          day_start) >= 1:
                        continue
                else:  # interval
                    every_min = max(5, int(row.get("every_min") or 0))
                    if not every_min:
                        continue
                    if time.time() - _last_run_ts(
                            con, int(row["id"])) < every_min * 60:
                        continue
                due.append(row)
    except Exception as exc:  # noqa: BLE001 - the clock never dies
        try:
            CTX.log("warn", f"due check: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
    return due


# ------------------------------------------------------------- deck queue
_REQUEST_HANDLERS = {
    "template_add": "ah_template_add",
    "template_set": "ah_template_set",
    "run": "ah_run",
    "run_control": "ah_run_control",
    "import": "ah_template_import",
}


def _dispatch_request(kind: str, payload: dict) -> tuple:
    """Execute one queued deck op through the SAME validated action code
    the chat uses — the panel never touches the bridge itself."""
    fn_name = _REQUEST_HANDLERS.get(str(kind))
    if not fn_name:
        return False, f"unknown request kind '{kind}'"
    fn = globals().get(fn_name)
    if fn is None:
        return False, f"handler '{fn_name}' is missing"
    try:
        return fn(dict(payload), {"vars": {}})
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _drain_requests(limit: int = 20) -> int:
    """Take pending deck requests and run them (clock thread only).
    Returns the number processed."""
    try:
        with closing(_con()) as con, con:
            rows = con.execute(
                "SELECT id, kind, payload, actor FROM deck_requests"
                " WHERE state='pending' ORDER BY id LIMIT ?",
                [limit]).fetchall()
            ids = [int(r["id"]) for r in rows]
            for rid in ids:
                con.execute("UPDATE deck_requests SET state='taken',"
                            " taken_at=? WHERE id=?", [time.time(), rid])
    except Exception as exc:  # noqa: BLE001
        try:
            CTX.log("warn", f"deck drain: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return 0
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        ok, detail = _dispatch_request(str(row["kind"]), payload)
        try:
            with closing(_con()) as con, con:
                con.execute("UPDATE deck_requests SET state=?, result=?"
                            " WHERE id=?",
                            ["done" if ok else "failed",
                             str(detail)[:400], int(row["id"])])
        except Exception:  # noqa: BLE001
            pass
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "deck-op", "kind": str(row["kind"]),
                  "actor": str(row["actor"])[:60], "ok": ok,
                  "detail": str(detail)[:200]})
    return len(rows)


def enqueue_request(kind: str, payload: dict, actor: str = "panel") \
        -> tuple[bool, str]:
    """Queue one control op for the clock thread (the deck lands here).
    Capped queue; wakes the clock."""
    try:
        with closing(_con()) as con, con:
            pending = con.execute(
                "SELECT COUNT(*) c FROM deck_requests"
                " WHERE state='pending'").fetchone()["c"]
            if pending >= MAX_PENDING_REQUESTS:
                return False, (f"request queue is full ({pending} pending) "
                               "— try again later")
            con.execute("INSERT INTO deck_requests(kind, payload, actor,"
                        " state, created_at) VALUES(?,?,?,'pending',?)",
                        [str(kind), json.dumps(payload or {},
                                               ensure_ascii=False)[:4000],
                         str(actor)[:60], time.time()])
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    _WAKE.set()
    return True, "queued — the clock thread picks it up within one tick"


MAX_PENDING_REQUESTS = 50


def _next_queued_run():
    """The oldest queued run (FIFO; one desktop = one mouse = serial)."""
    try:
        with closing(_con()) as con:
            row = con.execute(
                "SELECT id FROM runs WHERE status='queued'"
                " ORDER BY id LIMIT 1").fetchone()
            return int(row["id"]) if row else None
    except Exception:  # noqa: BLE001
        return None


def _clock_loop() -> None:
    """The clock AND the only deck drainer AND the run executor: each
    pass drains queued panel ops, launches due templates (when armed),
    then drives at most one queued run (serial — one mouse)."""
    last_sched = 0.0
    while not _STOP.is_set():
        _WAKE.wait(timeout=2.0)
        _WAKE.clear()
        if _STOP.is_set():
            return
        try:
            _drain_requests()
            now = time.time()
            if _flag("ah_scheduler_enabled") and now - last_sched >= \
                    max(15, _cfg_int("ah_poll_tick_s", 30, 15, 3600)):
                last_sched = now
                for row in _due_templates():
                    if _flag("ah_require_hitl"):
                        _defer_launch(row, "scheduled")
                    else:
                        ok, detail = _enqueue_run(row, "scheduled",
                                                  "scheduler")
                        if not ok:
                            break  # cap reached or kill switch: stop here
            run_id = _next_queued_run()
            if run_id is not None:
                _execute_run(run_id)
        except Exception as exc:  # noqa: BLE001 - the clock never dies
            try:
                CTX.log("warn", f"clock tick: {type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------------------- HITL
def _defer_launch(template: dict, trigger: str) -> tuple:
    """Ask the kernel for a human approval before the hands move
    (ah_require_hitl=1). The op is stored in kv; the poller thread
    executes on 'approve' and drops on reject/TTL silence."""
    steps_n = int(template.get("step_count") or 0)
    prompt = (f"aiki-hands: run template '{template['name']}' on the "
              f"desktop ({steps_n} steps, {trigger} trigger) — approve?")
    try:
        ttl_h = _cfg_int("ah_hitl_ttl_hours", 12, 1, 72)
        aid = CTX.approval_request(prompt, ttl_hours=ttl_h)
    except Exception as exc:  # noqa: BLE001
        detail = f"kernel refused approval: {type(exc).__name__}: {exc}"
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "hitl-refused", "template":
                      str(template["name"]), "detail": detail[:200]})
        return False, detail
    expires = time.time() + ttl_h * 3600
    try:
        with closing(_con()) as con, con:
            con.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [f"hitl:{aid}", json.dumps({
                    "template_id": int(template["id"]),
                    "template_name": str(template["name"]),
                    "trigger": trigger, "expires": expires})])
    except Exception as exc:  # noqa: BLE001
        return False, f"hitl store: {type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "hitl",
              "approval": int(aid), "template": str(template["name"]),
              "trigger": trigger})
    _emit("custom.aikihands.hitl", {"op": "pending", "approval": int(aid),
                                    "template": str(template["name"])})
    return True, f"approval #{aid} created — the run executes only on " \
                 "approve; silence before the TTL is a REJECT"


def _hitl_tick() -> None:
    """One poller pass: approved -> run, rejected/expired -> drop."""
    try:
        with closing(_con()) as con:
            rows = con.execute(
                "SELECT key, value FROM kv WHERE key LIKE 'hitl:%'"
            ).fetchall()
    except Exception:  # noqa: BLE001
        return
    now = time.time()
    for row in rows:
        key = str(row["key"])
        aid = key.split(":", 1)[-1]
        try:
            op = json.loads(row["value"] or "{}")
        except ValueError:
            op = {}
        verdict = ""
        try:
            verdict = str(CTX.approval_result(int(aid)) or "")
        except Exception:  # noqa: BLE001
            verdict = ""
        low = verdict.strip().lower()
        template_name = str(op.get("template_name") or "?")
        if low in ("approved", "approve", "ok"):
            with closing(_con()) as con, con:
                con.execute("DELETE FROM kv WHERE key=?", [key])
            template = _template_by_name(template_name)
            if template and template.get("status") == "armed":
                _enqueue_run(template, "hitl", f"approval:{aid}")
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "hitl-approved", "approval": int(aid),
                      "template": template_name})
            _emit("custom.aikihands.hitl",
                  {"op": "approved", "approval": int(aid),
                   "template": template_name})
        elif low in ("rejected", "reject", "denied") or \
                (low in ("pending", "") and
                 now > float(op.get("expires") or 0)):
            with closing(_con()) as con, con:
                con.execute("DELETE FROM kv WHERE key=?", [key])
            reason = "human rejected" if low in ("rejected", "reject",
                                                 "denied") \
                else "TTL silence (fail-safe)"
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "hitl-rejected", "approval": int(aid),
                      "template": template_name, "reason": reason})
            _emit("custom.aikihands.hitl",
                  {"op": "rejected", "approval": int(aid),
                   "template": template_name, "reason": reason})


def _hitl_loop() -> None:
    interval = max(5, _cfg_int("ah_hitl_poll_interval", 20, 5, 600))
    while not _STOP.is_set():
        if _STOP.wait(interval):
            return
        try:
            _hitl_tick()
        except Exception:  # noqa: BLE001 - the poller never dies
            pass


# ---------------------------------------------------------------- helpers
def _template_by_name(name: str):
    try:
        with closing(_con()) as con:
            row = con.execute("SELECT * FROM templates WHERE name=?",
                              [name]).fetchone()
            return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


def _check_report_fields(report_topic_id, report_agent) -> tuple[int, str]:
    raw = str(report_topic_id or "").strip()
    if raw and not raw.isdigit():
        return 0, "report_topic_id must be the numeric Discourse topic id"
    topic = int(raw) if raw else 0
    agent = str(report_agent or "").strip()
    if agent:
        roster = {str(a.get("name") or "").lower()
                  for a in (CTX.pride_list() or [])}
        if roster and agent.lower() not in roster:
            return 0, (f"report_agent '{agent}' is not in the pride roster "
                       f"(known: {sorted(roster)[:8]}...)")
    return topic, ""


def _tags_of(raw: str) -> str:
    text = TAG_STRIP_RE.sub("", str(raw or "").lower())
    return ",".join(t.strip() for t in text.replace(" ", ",").split(",")
                    if t.strip())[:200]


def _schedule_fields(params: dict, current: dict | None = None) -> \
        tuple[dict, str]:
    """Validate the schedule block of add/edit. Returns (fields, error)."""
    mode = str(params.get("schedule_mode")
               or (current or {}).get("schedule_mode")
               or "manual").strip().lower()
    if mode not in SCHEDULE_MODES:
        return {}, ("schedule_mode must be one of: "
                    + ", ".join(SCHEDULE_MODES))
    fields = {"schedule_mode": mode}
    if mode == "manual":
        return fields, ""
    if mode == "daily":
        days = str(params.get("days") or (current or {}).get("days")
                   or _cfg("ah_default_days", "1,2,3,4,5"))
        parsed = _days_of(days)
        if not parsed:
            return {}, "days must be ISO weekdays 1..7, comma-separated"
        fields["days"] = ",".join(str(d) for d in parsed)
        window = str(params.get("window_start")
                     or (current or {}).get("window_start")
                     or _cfg("ah_default_window", "09:00")).strip()
        if not _parse_hhmm(window):
            return {}, "window_start must be HH:MM (24h)"
        fields["window_start"] = window
        fields["every_min"] = 0
    else:  # interval
        raw_every = params.get("every_min")
        if raw_every is not None and str(raw_every).strip() != "":
            every = _as_int(raw_every, 5, 1440)
            if every is None:
                return {}, "every_min must be 5..1440 minutes"
        elif current and int(current.get("every_min") or 0) > 0:
            every = int(current["every_min"])
        else:
            every = 0
        if not every:
            return {}, ("interval mode needs every_min (5..1440 minutes "
                        "between launches)")
        fields["every_min"] = int(every)
        fields["days"] = ""
        fields["window_start"] = "00:00"
    return fields, ""


# ------------------------------------------------------------- template ops
def _save_template_row(con, name: str, fields: dict, new: bool) -> None:
    if new:
        con.execute(
            "INSERT INTO templates(name, title, steps, step_count,"
            " fail_policy, retry_max, shot_every, schedule_mode, days,"
            " window_start, every_min, max_runs_day, report_topic_id,"
            " report_agent, tags, notes, version, status, created_at,"
            " updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
            [name, fields["title"], fields["steps_json"],
             fields["step_count"], fields["fail_policy"],
             fields["retry_max"], fields["shot_every"],
             fields["schedule_mode"], fields["days"],
             fields["window_start"], fields["every_min"],
             fields["max_runs_day"], fields["report_topic_id"],
             fields["report_agent"], fields["tags"], fields["notes"],
             fields["status"], time.time(), time.time()])
    else:
        con.execute(
            "UPDATE templates SET title=?, steps=?, step_count=?,"
            " fail_policy=?, retry_max=?, shot_every=?, schedule_mode=?,"
            " days=?, window_start=?, every_min=?, max_runs_day=?,"
            " report_topic_id=?, report_agent=?, tags=?, notes=?,"
            " version=version+1, status=?, updated_at=? WHERE name=?",
            [fields["title"], fields["steps_json"], fields["step_count"],
             fields["fail_policy"], fields["retry_max"],
             fields["shot_every"], fields["schedule_mode"], fields["days"],
             fields["window_start"], fields["every_min"],
             fields["max_runs_day"], fields["report_topic_id"],
             fields["report_agent"], fields["tags"], fields["notes"],
             fields["status"], time.time(), name])


def _collect_template_fields(params: dict, current: dict | None,
                             is_new: bool) -> tuple[dict, str]:
    """Gather + validate every template field for add/edit. Returns
    (fields, error)."""
    max_top = _cfg_int("ah_max_steps_per_template", 200, 10, 500)
    max_expanded = _cfg_int("ah_max_steps_per_run", 600, 10, 5000)
    raw_steps = params.get("steps")
    if raw_steps is None and current:
        steps_json = str(current["steps"])
        steps, expanded, err = _validate_steps(steps_json, max_top,
                                               max_expanded)
        if err:
            return {}, f"stored steps no longer valid: {err}"
        step_count = len(steps)
    else:
        if raw_steps is None:
            return {}, "steps is required (a JSON list of step objects)"
        steps, expanded, err = _validate_steps(raw_steps, max_top,
                                               max_expanded)
        if err:
            return {}, err
        step_count = len(steps)
        steps_json = json.dumps(steps, ensure_ascii=False)
    fail_policy = str(params.get("fail_policy")
                      or (current or {}).get("fail_policy")
                      or "stop").strip().lower()
    if fail_policy not in FAIL_POLICIES:
        return {}, "fail_policy must be stop | continue | retry"
    retry_default = 1 if fail_policy == "retry" else 0
    retry_max = _field_int(params, current, "retry_max", retry_default,
                           0, 5)
    shot_every = _field_int(params, current, "shot_every", 0, 0, 100)
    status = str(params.get("status")
                 or (current or {}).get("status")
                 or "armed").strip().lower()
    if status not in ("armed", "paused"):
        return {}, "status must be armed | paused"
    sched, err = _schedule_fields(params, current)
    if err:
        return {}, err
    topic, err = _check_report_fields(params.get("report_topic_id"),
                                      params.get("report_agent"))
    if err:
        return {}, err
    report_agent = str(params.get("report_agent")
                       or (current or {}).get("report_agent") or "").strip()
    title = str(params.get("title") if params.get("title") is not None
                else (current or {}).get("title") or "").strip()[:120]
    notes = str(params.get("notes") if params.get("notes") is not None
                else (current or {}).get("notes") or "").strip()[:300]
    max_runs_day = _field_int(params, current, "max_runs_day", 0, 0, 50)
    return {
        "title": title,
        "steps_json": steps_json,
        "step_count": step_count,
        "fail_policy": fail_policy,
        "retry_max": int(retry_max),
        "shot_every": int(shot_every),
        "schedule_mode": sched["schedule_mode"],
        "days": sched.get("days", ""),
        "window_start": sched.get("window_start", "00:00"),
        "every_min": sched.get("every_min", 0),
        "max_runs_day": int(max_runs_day),
        "report_topic_id": topic,
        "report_agent": report_agent,
        "tags": _tags_of(params.get("tags")
                         if params.get("tags") is not None
                         else (current or {}).get("tags")),
        "notes": notes,
        "status": status,
    }, ""


def ah_template_add(params: dict, run_ctx: dict) -> tuple:
    """Save a NEW template. Steps are validated against the strict schema
    and stored as JSON; schedule fields are validated; the template lands
    armed (the clock still needs ah_scheduler_enabled=1) or paused."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("name") or "").strip()
    if not TEMPLATE_NAME_RE.match(name):
        return False, ("name must match [a-z0-9][a-z0-9_-]{1,63} "
                       "(it becomes the run label)")
    if _template_by_name(name):
        return False, (f"template '{name}' exists — use ah_template_set "
                       "op=edit to change it")
    fields, err = _collect_template_fields(params, None, is_new=True)
    if err:
        return False, err
    try:
        with closing(_con()) as con, con:
            _save_template_row(con, name, fields, new=True)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "armed"
              if fields["status"] == "armed" else "saved",
              "template": name, "steps": fields["step_count"],
              "mode": fields["schedule_mode"],
              "policy": fields["fail_policy"]})
    _emit("custom.aikihands.template",
          {"op": "add", "template": name,
           "steps": fields["step_count"],
           "mode": fields["schedule_mode"],
           "status": fields["status"]})
    run_ctx.setdefault("vars", {})["ah"] = {
        "template": name, "steps": fields["step_count"],
        "status": fields["status"], "mode": fields["schedule_mode"]}
    return True, (f"template '{name}' saved: {fields['step_count']} steps, "
                  f"fail_policy={fields['fail_policy']}, "
                  f"schedule={fields['schedule_mode']}, "
                  f"status={fields['status']}")


def ah_template_set(params: dict, run_ctx: dict) -> tuple:
    """op=edit | pause | resume | remove | clone. edit re-validates the
    full step list and bumps the version; clones land PAUSED."""
    if CTX is None:
        return False, "plugin context is not initialized"
    op = str(params.get("op") or "edit").strip().lower()
    name = str(params.get("template") or params.get("name") or "").strip()
    if not name:
        return False, "template=<name> is required"
    row = _template_by_name(name)
    if not row:
        return False, f"template '{name}' not found"
    if op == "pause":
        with closing(_con()) as con, con:
            con.execute("UPDATE templates SET status='paused',"
                        " updated_at=? WHERE name=?", [time.time(), name])
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "paused", "template": name})
        _emit("custom.aikihands.template", {"op": "pause",
                                            "template": name})
        return True, f"template '{name}' paused"
    if op == "resume":
        with closing(_con()) as con, con:
            con.execute("UPDATE templates SET status='armed',"
                        " updated_at=? WHERE name=?", [time.time(), name])
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "resumed", "template": name})
        _emit("custom.aikihands.template", {"op": "resume",
                                            "template": name})
        return True, f"template '{name}' resumed (armed)"
    if op == "remove":
        with closing(_con()) as con, con:
            con.execute("DELETE FROM templates WHERE name=?", [name])
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "removed", "template": name})
        _emit("custom.aikihands.template", {"op": "remove",
                                            "template": name})
        return True, (f"template '{name}' removed (run history stays in "
                      "the journal)")
    if op == "clone":
        clone_name = str(params.get("name") or "").strip() or \
            f"{name}-copy"
        if not TEMPLATE_NAME_RE.match(clone_name):
            return False, "clone name must match [a-z0-9][a-z0-9_-]{1,63}"
        if _template_by_name(clone_name):
            return False, f"template '{clone_name}' exists"
        fields, err = _collect_template_fields({}, row, is_new=True)
        if err:
            return False, f"clone source invalid: {err}"
        fields["status"] = "paused"
        try:
            with closing(_con()) as con, con:
                _save_template_row(con, clone_name, fields, new=True)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "cloned", "template": clone_name,
                  "from": name})
        _emit("custom.aikihands.template", {"op": "clone",
                                            "template": clone_name,
                                            "from": name})
        return True, (f"template '{name}' cloned as '{clone_name}' "
                      "(landed PAUSED)")
    if op != "edit":
        return False, "op must be edit | pause | resume | remove | clone"
    fields, err = _collect_template_fields(params, row, is_new=False)
    if err:
        return False, err
    try:
        with closing(_con()) as con, con:
            _save_template_row(con, name, fields, new=False)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "edited",
              "template": name, "steps": fields["step_count"]})
    _emit("custom.aikihands.template", {"op": "edit", "template": name})
    run_ctx.setdefault("vars", {})["ah"] = {"template": name,
                                            "steps": fields["step_count"]}
    return True, (f"template '{name}' edited (version bumped): "
                  f"{fields['step_count']} steps, "
                  f"schedule={fields['schedule_mode']}, "
                  f"status={fields['status']}")


def ah_template_list(params: dict, run_ctx: dict) -> tuple:
    """List templates with run counters and filters (status, tag)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    status = str(params.get("status") or "").strip().lower()
    tag = str(params.get("tag") or "").strip().lower()
    try:
        with closing(_con()) as con:
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM templates ORDER BY name").fetchall()]
            day_start = time.mktime(time.strptime(time.strftime("%Y-%m-%d"),
                                                  "%Y-%m-%d"))
            for row in rows:
                row["runs_today"] = _runs_for_template(con, int(row["id"]),
                                                       day_start)
                row["runs_total"] = int(con.execute(
                    "SELECT COUNT(*) c FROM runs WHERE template_id=?",
                    [int(row["id"])]).fetchone()["c"])
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    out = []
    for row in rows:
        if status and row["status"] != status:
            continue
        if tag and tag not in str(row["tags"]).split(","):
            continue
        out.append(row)
    lines = []
    for row in out:
        sched = ""
        if row["schedule_mode"] == "daily":
            sched = f" {row['days']} {row['window_start']}"
        elif row["schedule_mode"] == "interval":
            sched = f" every {row['every_min']}m"
        tail = f" | tags: {row['tags']}" if row["tags"] else ""
        lines.append(f"- {row['name']} [{row['status']}]"
                     f" {row['schedule_mode']}{sched}"
                     f" | {row['step_count']} steps | v{row['version']}"
                     f" | today {row['runs_today']}"
                     f" | total {row['runs_total']}{tail}")
    text = "\n".join(lines) or "(no templates — ah_template_add first)"
    run_ctx.setdefault("vars", {})["ah"] = {"templates": out,
                                            "text": text}
    return True, f"templates: {len(out)}"


def ah_template_get(params: dict, run_ctx: dict) -> tuple:
    """One template in full: fields + pretty steps + last runs."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("template") or params.get("name") or "").strip()
    if not name:
        return False, "template=<name> is required"
    row = _template_by_name(name)
    if not row:
        return False, f"template '{name}' not found"
    steps = json.loads(row["steps"] or "[]")
    try:
        with closing(_con()) as con:
            last = [dict(r) for r in con.execute(
                "SELECT id, trigger, status, steps_done, steps_failed,"
                " detail, created_at, finished_at FROM runs WHERE"
                " template_id=? ORDER BY id DESC LIMIT 5",
                [int(row["id"])]).fetchall()]
    except Exception:  # noqa: BLE001
        last = []
    data = dict(row)
    data["steps_pretty"] = _steps_pretty(steps)
    data["last_runs"] = last
    run_ctx.setdefault("vars", {})["ah"] = {"template": data}
    return True, (f"template '{name}': {row['step_count']} steps "
                  f"[{row['status']}] v{row['version']}")


def ah_template_test(params: dict, run_ctx: dict) -> tuple:
    """Preflight WITHOUT moving anything: validate the steps locally, ask
    the bridge to dry-validate them (POST /api/validate), show the next
    launch window. Never executes."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("template") or params.get("name") or "").strip()
    if name:
        row = _template_by_name(name)
        if not row:
            return False, f"template '{name}' not found"
        raw_steps = row["steps"]
    else:
        raw_steps = params.get("steps")
        if raw_steps is None:
            return False, "template=<name> (or steps=<JSON>) is required"
        row = {}
    max_top = _cfg_int("ah_max_steps_per_template", 200, 10, 500)
    max_expanded = _cfg_int("ah_max_steps_per_run", 600, 10, 5000)
    steps, expanded, err = _validate_steps(raw_steps, max_top, max_expanded)
    if err:
        return False, f"steps invalid: {err}"
    bridge = _bridge_status()
    dry = {"ok": False, "error": "bridge unreachable (skipped)"}
    if bridge.get("ok"):
        try:
            dry = _bridge_call("/api/validate", {"steps": steps},
                               timeout_s=15, probe=True)
        except Exception as exc:  # noqa: BLE001
            dry = {"ok": False, "error": str(exc)[:200]}
    sched = row.get("schedule_mode", "manual") if row else "manual"
    nxt = "manual only (ah_run)"
    if sched == "daily":
        nxt = (f"daily at {row.get('window_start', '?')} on days "
               f"{row.get('days', '?')}")
    elif sched == "interval":
        nxt = f"every {row.get('every_min', '?')} min"
    data = {"steps": len(steps), "expanded": expanded, "bridge": bridge,
            "bridge_dry": dry, "next": nxt,
            "pretty": _steps_pretty(steps)}
    run_ctx.setdefault("vars", {})["ah"] = {"test": data}
    ok_all = bool(bridge.get("ok")) and bool(dry.get("ok"))
    return ok_all, (f"preflight '{name or '(inline)'}': {len(steps)} steps "
                    f"({expanded} expanded), bridge "
                    f"{'OK ' + str(bridge.get('screen')) if bridge.get('ok') else bridge.get('error')}, "
                    f"bridge dry-check "
                    f"{'OK' if dry.get('ok') else dry.get('error')}")


def ah_template_export(params: dict, run_ctx: dict) -> tuple:
    """Export templates (template=<name> or all) as JSON — no secrets by
    construction; the blob lands in {ah.export} and a jail file."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("template") or params.get("name") or "").strip()
    try:
        with closing(_con()) as con:
            if name:
                rows = con.execute("SELECT * FROM templates WHERE name=?",
                                   [name]).fetchall()
                if not rows:
                    return False, f"template '{name}' not found"
            else:
                rows = con.execute(
                    "SELECT * FROM templates ORDER BY name").fetchall()
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    payload = {"kind": "aiki-hands-templates", "version":
               PLUGIN_VERSION, "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "templates": []}
    for row in rows:
        row = dict(row)
        payload["templates"].append({k: row[k] for k in (
            "name", "title", "steps", "step_count", "fail_policy",
            "retry_max", "shot_every", "schedule_mode", "days",
            "window_start", "every_min", "max_runs_day",
            "report_topic_id", "report_agent", "tags", "notes",
            "version", "status")})
    blob = json.dumps(payload, ensure_ascii=False, indent=1)
    fname = f"export-{time.strftime('%Y%m%d-%H%M%S')}.json"
    try:
        Path(CTX.data_path(fname)).write_text(blob, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return False, f"export file: {type(exc).__name__}: {exc}"
    run_ctx.setdefault("vars", {})["ah"] = {"export": blob,
                                            "file": fname}
    return True, f"exported {len(payload['templates'])} template(s) " \
                 f"-> {fname}"


def ah_template_import(params: dict, run_ctx: dict) -> tuple:
    """Import templates from json= or file= (an ah_template_export blob).
    Upserted by name; imported schedule lands PAUSED."""
    if CTX is None:
        return False, "plugin context is not initialized"
    blob = str(params.get("json") or "").strip()
    if not blob:
        fname = str(params.get("file") or "").strip()
        if not fname or "/" in fname or ".." in fname:
            return False, "json=<export text> or file=<jail file> is needed"
        try:
            blob = Path(CTX.data_path(fname)).read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            return False, f"file read: {type(exc).__name__}: {exc}"
    try:
        payload = json.loads(blob)
    except ValueError as exc:
        return False, f"import is not valid JSON: {exc}"
    if not isinstance(payload, dict) or \
            payload.get("kind") != "aiki-hands-templates" or \
            not isinstance(payload.get("templates"), list):
        return False, ("not an aiki-hands export (kind="
                       "aiki-hands-templates, templates=[...])")
    added, updated, refused = [], [], []
    for raw in payload["templates"]:
        if not isinstance(raw, dict) or not raw.get("name"):
            refused.append("(unnamed)")
            continue
        name = str(raw["name"]).strip()
        fields, err = _collect_template_fields(dict(raw), None, is_new=True)
        if err:
            refused.append(f"{name}: {err[:120]}")
            continue
        fields["status"] = "paused"  # imported schedule never auto-flies
        existed = _template_by_name(name) is not None
        try:
            with closing(_con()) as con, con:
                con.execute("DELETE FROM templates WHERE name=?", [name])
                _save_template_row(con, name, fields, new=True)
        except Exception as exc:  # noqa: BLE001
            refused.append(f"{name}: {type(exc).__name__}: {exc}"[:120])
            continue
        (updated if existed else added).append(name)
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "import",
              "added": len(added), "updated": len(updated),
              "refused": len(refused)})
    _emit("custom.aikihands.template",
          {"op": "import", "added": len(added), "updated": len(updated),
           "refused": len(refused)})
    run_ctx.setdefault("vars", {})["ah"] = {"added": added,
                                            "updated": updated,
                                            "refused": refused}
    text = (f"imported: {len(added)} new, {len(updated)} replaced, "
            f"{len(refused)} refused — all land PAUSED")
    if refused:
        text += " | " + "; ".join(refused[:5])
    return True, text


# ------------------------------------------------------------------ runs
def ah_run(params: dict, run_ctx: dict) -> tuple:
    """Run a template NOW (trigger=manual — an explicit admin order, no
    HITL gate). force=1 bypasses the per-template daily cap (the fleet
    cap and the kill switch still apply)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    name = str(params.get("template") or params.get("name") or "").strip()
    if not name:
        return False, "template=<name> is required"
    row = _template_by_name(name)
    if not row:
        return False, f"template '{name}' not found"
    if str(params.get("force") or "0").strip() not in ("1", "true", "yes"):
        per_day = int(row.get("max_runs_day") or 0)
        if per_day > 0:
            try:
                with closing(_con()) as con:
                    day_start = time.mktime(time.strptime(
                        time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
                    flown = _runs_for_template(con, int(row["id"]),
                                               day_start)
                if flown >= per_day:
                    return False, (f"template '{name}' flew {flown}x today "
                                   f"(max_runs_day={per_day}) — use force=1 "
                                   "to fly anyway")
            except Exception as exc:  # noqa: BLE001
                return False, f"cap check: {type(exc).__name__}: {exc}"
    ok, detail = _enqueue_run(row, "manual", "chat",
                              force=str(params.get("force") or "0").strip()
                              in ("1", "true", "yes"))
    if ok:
        run_ctx.setdefault("vars", {})["ah"] = {"queued": detail}
    return ok, detail


def ah_runs(params: dict, run_ctx: dict) -> tuple:
    """List recent runs (limit, template?, status?) with counters."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        limit = max(1, min(50, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    template = str(params.get("template") or "").strip()
    status = str(params.get("status") or "").strip().lower()
    q = "SELECT * FROM runs"
    where, args = [], []
    if template:
        where.append("template_name=?")
        args.append(template)
    if status:
        where.append("status=?")
        args.append(status)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    try:
        with closing(_con()) as con:
            rows = [dict(r) for r in con.execute(q, args).fetchall()]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    text = "\n".join(
        f"#{r['id']} {r['template_name']} [{r['status']}] "
        f"{r['trigger']} | {r['steps_done']}/{r['steps_total']} steps"
        + (f", {r['steps_failed']} failed" if r["steps_failed"] else "")
        + (f" | {r['detail'][:80]}" if r["detail"] else "")
        for r in rows) or "(no runs yet)"
    run_ctx.setdefault("vars", {})["ah"] = {"runs": rows, "text": text}
    return True, f"runs: {len(rows)}"


def ah_run_status(params: dict, run_ctx: dict) -> tuple:
    """One run in full: status, per-step results with timings and
    screenshot files, the report."""
    if CTX is None:
        return False, "plugin context is not initialized"
    raw = str(params.get("run") or "").strip()
    if not raw.isdigit():
        return False, "run=<numeric run id> is required"
    try:
        with closing(_con()) as con:
            row = con.execute("SELECT * FROM runs WHERE id=?",
                              [int(raw)]).fetchone()
            if not row:
                return False, f"run #{raw} not found"
            steps = [dict(r) for r in con.execute(
                "SELECT * FROM run_steps WHERE run_id=? ORDER BY idx",
                [int(raw)]).fetchall()]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    data = dict(row)
    data["steps_detail"] = steps
    run_ctx.setdefault("vars", {})["ah"] = {"run": data}
    return True, (f"run #{raw} [{row['status']}] "
                  f"{row['steps_done']}/{row['steps_total']} steps"
                  + (f", {row['steps_failed']} failed"
                     if row["steps_failed"] else "")
                  + (f" | {row['detail'][:120]}" if row["detail"] else ""))


def ah_run_control(params: dict, run_ctx: dict) -> tuple:
    """op=pause | resume | cancel on run=<id> — checked between steps."""
    if CTX is None:
        return False, "plugin context is not initialized"
    op = str(params.get("op") or "").strip().lower()
    raw = str(params.get("run") or "").strip()
    if op not in ("pause", "resume", "cancel"):
        return False, "op must be pause | resume | cancel"
    if not raw.isdigit():
        return False, "run=<numeric run id> is required"
    run_id = int(raw)
    state = _run_state(run_id)
    if state not in RUN_STATUS_LIVE:
        return False, f"run #{run_id} is {state} — nothing to {op}"
    new_status = {"pause": "paused", "resume": "queued",
                  "cancel": "cancelled"}[op]
    if op == "resume" and state != "paused":
        return False, (f"run #{run_id} is {state} — resume applies to a "
                       "paused run")
    try:
        with closing(_con()) as con, con:
            con.execute("UPDATE runs SET status=? WHERE id=?",
                        [new_status, run_id])
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": op,
              "run": run_id})
    _emit("custom.aikihands.run", {"op": op, "run": run_id})
    if op == "resume":
        _WAKE.set()
    return True, f"run #{run_id} -> {new_status} (lands between steps)"


def ah_report(params: dict, run_ctx: dict) -> tuple:
    """Formatted report text: run=<id>, or template=<name> for the last N
    runs of that template."""
    if CTX is None:
        return False, "plugin context is not initialized"
    raw = str(params.get("run") or "").strip()
    template = str(params.get("template") or "").strip()
    if raw.isdigit():
        try:
            with closing(_con()) as con:
                row = con.execute("SELECT * FROM runs WHERE id=?",
                                  [int(raw)]).fetchone()
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        if not row:
            return False, f"run #{raw} not found"
        report = str(row["report"] or "")
        if not report:
            report = ("run has not finished yet — ah_report again after "
                      "it closes")
        run_ctx.setdefault("vars", {})["ah"] = {"report": report}
        return True, f"report of run #{raw} ready ({len(report)} chars)"
    if not template:
        return False, "run=<id> or template=<name> is required"
    try:
        limit = max(1, min(20, int(params.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    try:
        with closing(_con()) as con:
            rows = [dict(r) for r in con.execute(
                "SELECT id, status, trigger, steps_done, steps_total,"
                " steps_failed, detail, finished_at FROM runs WHERE"
                " template_name=? ORDER BY id DESC LIMIT ?",
                [template, limit]).fetchall()]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    lines = [f"aiki-hands — last {len(rows)} run(s) of '{template}':"]
    for r in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M",
                              time.localtime(r["finished_at"] or 0)) \
            if r["finished_at"] else "(in flight)"
        lines.append(f"- run #{r['id']} {stamp} [{r['status']}] "
                     f"{r['steps_done']}/{r['steps_total']}"
                     + (f", {r['steps_failed']} failed"
                        if r["steps_failed"] else "")
                     + (f" | {r['detail'][:100]}" if r["detail"] else ""))
    text = "\n".join(lines)
    run_ctx.setdefault("vars", {})["ah"] = {"report": text, "runs": rows}
    return True, text


# ----------------------------------------------------------------- bridge
def ah_bridge(params: dict, run_ctx: dict) -> tuple:
    """Hands bridge probe: op=status | ping | screen. Fail-closed: token
    required, loopback unless ah_bridge_allow_remote=1."""
    if CTX is None:
        return False, "plugin context is not initialized"
    op = str(params.get("op") or "status").strip().lower()
    base = _bridge_url()
    host, why = _bridge_host_ok(base)
    if op == "screen":
        if why:
            return False, f"bridge refused: {why}"
        try:
            data = _bridge_call("/api/screen", {}, timeout_s=15)
        except Exception as exc:  # noqa: BLE001
            return False, f"screen probe failed: {str(exc)[:200]}"
        b64 = str(data.get("shot_b64") or "")
        rel = _save_shot(0, 0, "probe", b64) if b64 else ""
        if not rel:
            return False, ("bridge returned no usable screenshot (check "
                           "ah_max_screenshot_kb)")
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "bridge-probe", "shot": rel})
        _emit("custom.aikihands.bridge", {"op": "screen", "shot": rel})
        return True, f"probe screenshot saved: {rel}"
    # status / ping — one live probe
    state = _bridge_status()
    remote = "1" if _flag("ah_bridge_allow_remote") else "0"
    if state.get("ok"):
        live = (f"live: platform={state.get('platform')} "
                f"screen={state.get('screen')} failsafe="
                f"{state.get('failsafe')} recording="
                f"{state.get('recording')}")
    else:
        live = f"live: DOWN ({state.get('error')})"
    text = (f"bridge {base} ({host or 'refused'})"
            + (f" | {why}" if why else "")
            + f" | allow_remote={remote} | {live}")
    run_ctx.setdefault("vars", {})["ah"] = {"bridge": state, "text": text}
    return True, text


# ------------------------------------------------------------------ status
def ah_status(params: dict, run_ctx: dict) -> tuple:
    """One-glance state: scheduler, armed/paused, runs today vs cap,
    queue depth, live run, bridge, deck, kill switch."""
    if CTX is None:
        return False, "plugin context is not initialized"
    kill, squads = _kill_state()
    try:
        with closing(_con()) as con:
            armed = int(con.execute(
                "SELECT COUNT(*) c FROM templates WHERE status='armed'"
            ).fetchone()["c"])
            paused = int(con.execute(
                "SELECT COUNT(*) c FROM templates WHERE status='paused'"
            ).fetchone()["c"])
            day_start = time.mktime(time.strptime(time.strftime("%Y-%m-%d"),
                                                  "%Y-%m-%d"))
            today_ok = int(con.execute(
                "SELECT COUNT(*) c FROM runs WHERE created_at>=? AND "
                "status='done'", [day_start]).fetchone()["c"])
            today_fail = int(con.execute(
                "SELECT COUNT(*) c FROM runs WHERE created_at>=? AND "
                "status='failed'", [day_start]).fetchone()["c"])
            queued = int(con.execute(
                "SELECT COUNT(*) c FROM runs WHERE status='queued'"
            ).fetchone()["c"])
            live = con.execute(
                "SELECT id, template_name, steps_done, steps_total FROM"
                " runs WHERE status='running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            pending_ops = int(con.execute(
                "SELECT COUNT(*) c FROM deck_requests WHERE "
                "state='pending'").fetchone()["c"])
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    cap = _cfg_int("ah_max_runs_per_day", 60, 1, 300)
    bridge = _bridge_status()
    live_txt = (f"run #{live['id']} '{live['template_name']}' "
                f"{live['steps_done']}/{live['steps_total']}"
                if live else "idle")
    deck_state = _deck_state_text()
    hitl = "on" if _flag("ah_require_hitl") else "off"
    text = (f"aiki-hands {PLUGIN_VERSION}: scheduler "
            f"{'ARMED' if _flag('ah_scheduler_enabled') else 'idle'} | "
            f"templates {armed} armed / {paused} paused | runs today "
            f"{today_ok} ok, {today_fail} failed (cap {cap}) | queue "
            f"{queued} run(s), {pending_ops} deck op(s) | runner: "
            f"{live_txt} | bridge: "
            f"{'UP ' + str(bridge.get('screen')) if bridge.get('ok') else 'DOWN'}"
            f" | HITL {hitl} | deck {deck_state} | kill switch "
            f"{'ON' if kill else 'off'}"
            + (f" | paused squads: {squads}" if squads else ""))
    run_ctx.setdefault("vars", {})["ah"] = {
        "armed": armed, "paused": paused, "runs_today_ok": today_ok,
        "runs_today_failed": today_fail, "cap": cap, "queued": queued,
        "bridge": bridge, "kill_switch": kill, "deck": deck_state,
        "text": text}
    return True, text


def ah_log_tail(params: dict, run_ctx: dict) -> tuple:
    """Tail of the hands journal (limit, event=<substring>)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        limit = max(1, min(100, int(params.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    needle = str(params.get("event") or "").strip().lower()
    try:
        lines = Path(CTX.data_path(JOURNAL_FILE)).read_text(
            encoding="utf-8").splitlines()
    except Exception:  # noqa: BLE001
        lines = []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if needle and needle not in str(row.get("event") or "").lower():
            continue
        rows.append(row)
    rows = rows[-limit:]
    text = "\n".join(
        f"{r.get('ts', '?')} {str(r.get('event', '?'))[:16]:<16} "
        f"{json.dumps({k: v for k, v in r.items()
                       if k not in ('ts', 'event')},
                      ensure_ascii=False)[:160]}"
        for r in rows) or "(journal is empty)"
    run_ctx.setdefault("vars", {})["ah"] = {"log": rows, "text": text}
    return True, f"journal tail: {len(rows)} line(s)"


# ------------------------------------------------------------------- deck
def _deck_mod():
    """Import the sidecar deck module lazily (same directory)."""
    import sys as _sys
    here = str(Path(__file__).resolve().parent)
    if here not in _sys.path:
        _sys.path.insert(0, here)
    import ah_deck  # noqa: PLC0415 - deferred: the deck is optional
    return ah_deck


def _sys_module():
    import sys as _sys
    return _sys.modules[__name__]


def _deck_boot() -> None:
    """Start the sidecar panel when ah_deck_enabled=1 (never fatal)."""
    if not _flag("ah_deck_enabled"):
        return
    try:
        deck = _deck_mod()
        deck.set_plugin(_sys_module())
        url = deck.start(bind="127.0.0.1",
                         port=_cfg_int("ah_deck_port", 8799, 1024, 65535))
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "deck-start", "url": url})
        _emit("custom.aikihands.deck", {"op": "start", "url": url})
        CTX.log("info", f"aiki-hands deck sidecar ON at {url}")
    except Exception as exc:  # noqa: BLE001 - the panel never kills the host
        try:
            CTX.log("warn", f"deck boot: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass


def _deck_shutdown() -> None:
    try:
        deck = _deck_mod()
        if deck.stop():
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "deck-stop"})
    except Exception:  # noqa: BLE001
        pass


def _deck_state_text() -> str:
    try:
        deck = _deck_mod()
        if deck.running():
            return f"ON {deck.url()}"
        return "OFF"
    except Exception:  # noqa: BLE001
        return "OFF"


def ah_deck(params: dict, run_ctx: dict) -> tuple:
    """The sidecar control panel: op=status | token | open | start | stop.
    The deck is a loopback-only dark SPA (stdlib http.server thread) that
    manages templates/runs through the SAME validated actions — it queues
    ops the clock thread drains. op=token shows the per-install access
    token (admin eyes only)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    op = str(params.get("op") or "status").strip().lower()
    try:
        deck = _deck_mod()
    except Exception as exc:  # noqa: BLE001
        return False, f"deck module unavailable: {exc}"
    if op == "status":
        return True, f"deck {_deck_state_text()} (enable via " \
                     "ah_deck_enabled=1)"
    if op == "token":
        return True, f"deck token: {deck.current_token()}"
    if op == "open":
        if not deck.running():
            return False, ("deck is not running — set ah_deck_enabled=1 "
                           "(then reload the plugin) or op=start")
        return True, f"deck url: {deck.url()}?token={deck.current_token()}"
    if op == "start":
        if deck.running():
            return True, f"deck already running at {deck.url()}"
        url = deck.start(bind="127.0.0.1",
                         port=_cfg_int("ah_deck_port", 8799, 1024, 65535))
        _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "event": "deck-start", "url": url})
        _emit("custom.aikihands.deck", {"op": "start", "url": url})
        return True, f"deck started at {url}"
    if op == "stop":
        if deck.stop():
            _journal({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "event": "deck-stop"})
            _emit("custom.aikihands.deck", {"op": "stop"})
            return True, "deck stopped"
        return True, "deck was not running"
    return False, "op must be status | token | open | start | stop"
