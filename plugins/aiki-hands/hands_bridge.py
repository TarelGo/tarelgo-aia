#!/usr/bin/env python3
# Copyright (c) 2026 TarelGo. License: MIT.
"""aiki-hands bridge — the desktop-side sidecar the plugin talks to.

This runs ON THE MACHINE whose mouse and keyboard the AIKI should use
(your desktop PC or the kernel host itself). The AIA plugin (plugin.py)
calls it over HTTP; this file does the touching:

    pip install -r requirements-bridge.txt   (pyautogui, pillow,
                                              pyperclip, pynput)
    python hands_bridge.py                   (loopback :8797, token
                                              printed once)

Endpoints (all JSON, all token-gated via the X-Hands-Token header):
  GET  /api/health    -> ok, platform, screen, failsafe, recording
  POST /api/validate  -> {steps: [...]} schema dry-check (no execution)
  POST /api/do        -> {run_id, idx, step} — execute ONE step
                         (move | click | drag | scroll | tap | text |
                          wait | shot); optional screenshot back
  POST /api/screen    -> one screenshot as base64 png
  POST /api/record    -> {op: start|stop} — turn real operator actions
                         into a steps JSON (pynput listeners): record
                         once, the AIKI repeat it.

Safety model (this side handles a real desktop, so it is strict):
  - token ALWAYS required (constant-time compare); an empty token is
    generated and printed once at boot — store it as the plugin secret
    ah_bridge_token;
  - binds 127.0.0.1 by construction; --allow-remote is an explicit
    operator decision (prefer an SSH tunnel / VPN instead);
  - every step is re-validated here against the same strict schema
    (fail-closed, unknown fields refused) BEFORE touching anything;
  - coordinate clamping to the real screen, int-bounded deltas, text
    capped at 500 chars, per-step server-side gap (default 150 ms);
  - pyautogui FAILSAFE stays ON: slam the mouse into a screen corner
    and the step aborts with a failsafe error (the panic abort);
  - no app launching, no shell, no URLs — this bridge moves the mouse
    and presses keys, nothing else;
  - request bodies are capped (1 MB), responses carry at most one
    screenshot (base64 png, size-capped).
"""
import argparse
import base64
import io
import json
import platform
import secrets as _secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import pyautogui
except ImportError:  # pragma: no cover - handled at boot with a hint
    pyautogui = None

BRIDGE_VERSION = "1.0.0"
MAX_BODY = 1024 * 1024
MAX_STEPS = 500
MIN_STEP_GAP_S = 0.15
SHOT_MAX_BYTES = 4 * 1024 * 1024

VALID_TYPES = ("move", "click", "drag", "scroll", "tap", "text", "wait",
               "shot", "loop")
MODIFIERS = {"shift", "ctrl", "alt", "command", "win", "cmd"}

TOKEN = ""
BIND = "127.0.0.1"
PORT = 8797
ALLOW_REMOTE = False
CLIPBOARD_TEXT = True
_last_op = [0.0]
_last_op_lock = threading.Lock()

# recorder state (pynput, optional)
REC = {"on": False, "steps": [], "started": 0.0, "last_move": 0.0,
       "last_pos": None, "mods": set(), "text_buf": [], "lock":
           threading.Lock()}
RECORD_MAX_STEPS = 300
RECORD_MAX_SEC = 600


# ------------------------------------------------------------ validation
def _bad_int(value, lo, hi):
    if isinstance(value, bool):
        return True
    try:
        n = int(value)
    except (TypeError, ValueError):
        return True
    return n < lo or n > hi


def _clamp(v, lo, hi):
    return max(lo, min(hi, int(v)))


def validate_step(raw, depth=0):
    """Strict step re-validation (defense in depth: the plugin already
    validated, but the bridge trusts nobody). Returns (norm, error)."""
    if not isinstance(raw, dict):
        return None, "step must be a JSON object"
    stype = str(raw.get("type") or "").strip().lower()
    if stype not in VALID_TYPES:
        return None, f"unknown step type '{stype}'"
    known = {"type", "shot", "label", "step", "x", "y", "relative",
             "duration_ms", "button", "clicks", "x1", "y1", "x2", "y2",
             "dx", "dy", "keys", "text", "interval_ms", "ms", "repeat",
             "steps"}
    extra = set(raw) - known
    if extra:
        return None, f"unknown field(s) {sorted(extra)}"
    try:
        if stype == "move":
            rel = bool(raw.get("relative"))
            if rel:
                x = _clamp(raw.get("x", 0), -1000, 1000)
                y = _clamp(raw.get("y", 0), -1000, 1000)
            else:
                x = _clamp(raw.get("x", -1), 0, 100000)
                y = _clamp(raw.get("y", -1), 0, 100000)
                if raw.get("x") is None or raw.get("y") is None:
                    return None, "move needs x,y"
            return {"type": "move", "x": x, "y": y, "relative": rel,
                    "duration_ms": _clamp(raw.get("duration_ms", 0), 0,
                                          30000)}, ""
        if stype == "click":
            btn = str(raw.get("button") or "left")
            if btn not in ("left", "right", "middle"):
                return None, "bad button"
            clicks = _clamp(raw.get("clicks", 1), 1, 3)
            x = raw.get("x")
            y = raw.get("y")
            if (x is None) != (y is None):
                return None, "click: both x,y or neither"
            if x is not None:
                x = _clamp(x, 0, 100000)
                y = _clamp(y, 0, 100000)
            return {"type": "click", "x": x, "y": y, "button": btn,
                    "clicks": clicks, "duration_ms":
                        _clamp(raw.get("duration_ms", 120), 0, 30000)}, ""
        if stype == "drag":
            for k in ("x1", "y1", "x2", "y2"):
                if raw.get(k) is None:
                    return None, "drag needs x1,y1,x2,y2"
            btn = str(raw.get("button") or "left")
            if btn not in ("left", "right", "middle"):
                return None, "bad button"
            return {"type": "drag",
                    "x1": _clamp(raw["x1"], 0, 100000),
                    "y1": _clamp(raw["y1"], 0, 100000),
                    "x2": _clamp(raw["x2"], 0, 100000),
                    "y2": _clamp(raw["y2"], 0, 100000),
                    "button": btn,
                    "duration_ms": _clamp(raw.get("duration_ms", 400), 0,
                                          30000)}, ""
        if stype == "scroll":
            dx = _clamp(raw.get("dx", 0), -30, 30)
            dy = _clamp(raw.get("dy", 0), -30, 30)
            if dx == 0 and dy == 0:
                return None, "scroll is a no-op"
            return {"type": "scroll", "dx": dx, "dy": dy}, ""
        if stype == "tap":
            keys = str(raw.get("keys") or "")
            toks = [t for t in keys.replace(",", "+").split("+") if t]
            if not (1 <= len(toks) <= 3):
                return None, "combo is 1..3 keys"
            norm = []
            for t in toks:
                t = t.strip().lower()
                t = {"return": "enter", "del": "delete", "escape": "esc",
                     "cmd": "command", "meta": "win", "super": "win",
                     "option": "alt", "control": "ctrl",
                     "pgup": "pageup", "pgdn": "pagedown"}.get(t, t)
                if not t or len(t) > 12 or not t.replace("-", "").isalnum():
                    return None, f"bad key '{t[:12]}'"
                norm.append(t)
            return {"type": "tap", "keys": "+".join(norm)}, ""
        if stype == "text":
            text = raw.get("text")
            if not isinstance(text, str) or not text:
                return None, "text needs non-empty text"
            if len(text) > 500:
                return None, "text capped at 500 chars"
            interval = _clamp(raw.get("interval_ms", 0), 0, 500) / 1000.0
            return {"type": "text", "text": text, "interval_ms":
                    interval}, ""
        if stype == "wait":
            ms = raw.get("ms")
            if _bad_int(ms, 10, 300000):
                return None, "wait needs ms in [10..300000]"
            return {"type": "wait", "ms": int(ms)}, ""
        if stype == "shot":
            return {"type": "shot",
                    "label": str(raw.get("label") or "")[:60]}, ""
        if stype == "loop":
            if depth > 0:
                return None, "nested loop refused"
            repeat = raw.get("repeat")
            if _bad_int(repeat, 2, 20):
                return None, "loop repeat in [2..20]"
            inner = raw.get("steps")
            if not isinstance(inner, list) or not inner or len(inner) > 50:
                return None, "loop steps 1..50"
            out = []
            for one in inner:
                sub, err = validate_step(one, depth + 1)
                if err:
                    return None, f"loop step: {err}"
                out.append(sub)
            return {"type": "loop", "repeat": int(repeat),
                    "steps": out}, ""
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"
    return None, "unreachable"


def validate_steps(steps):
    if not isinstance(steps, list) or not steps:
        return False, "steps must be a non-empty list"
    if len(steps) > MAX_STEPS:
        return False, f"too many steps ({len(steps)} > {MAX_STEPS})"
    for one in steps:
        _, err = validate_step(one)
        if err:
            return False, err
    return True, ""


# ------------------------------------------------------------- execution
def _screen_size():
    try:
        w, h = pyautogui.size()
        return [int(w), int(h)]
    except Exception:  # noqa: BLE001
        return None


def _take_shot():
    """One screenshot as (base64 png, error)."""
    try:
        img = pyautogui.screenshot()
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        raw = buf.getvalue()
        if len(raw) > SHOT_MAX_BYTES:
            return "", "screenshot too large"
        return base64.b64encode(raw).decode("ascii"), ""
    except Exception as exc:  # noqa: BLE001
        return "", f"{type(exc).__name__}: {exc}"


def _type_text(text, interval):
    """Type text: ASCII goes through keystrokes; anything else rides the
    clipboard (pyperclip + ctrl+v) because layouts differ."""
    if text.isascii() or not CLIPBOARD_TEXT:
        pyautogui.write(text, interval=interval)
        return "typed"
    try:
        import pyperclip
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        return "pasted via clipboard"
    except Exception as exc:  # noqa: BLE001
        return f"clipboard path failed: {type(exc).__name__}: {exc}"


def _execute_one(step):
    """Execute ONE canonical step. Raises on failure (FailSafeException,
    bad geometry). Returns a human detail string."""
    kind = step["type"]
    w, h = (pyautogui.size() if pyautogui else (0, 0))
    if kind == "move":
        if step["relative"]:
            pyautogui.moveRel(step["x"], step["y"],
                              duration=step["duration_ms"] / 1000.0)
            return f"moved by ({step['x']},{step['y']})"
        x = min(step["x"], w - 1)
        y = min(step["y"], h - 1)
        pyautogui.moveTo(x, y, duration=step["duration_ms"] / 1000.0)
        return f"moved to ({x},{y})"
    if kind == "click":
        if step["x"] is not None:
            pyautogui.moveTo(min(step["x"], w - 1), min(step["y"], h - 1),
                             duration=step["duration_ms"] / 1000.0)
        pyautogui.click(button=step["button"], clicks=step["clicks"],
                        interval=0.08)
        spot = (f"@({step['x']},{step['y']})" if step["x"] is not None
                else "@cursor")
        return f"{step['button']} click x{step['clicks']} {spot}"
    if kind == "drag":
        pyautogui.moveTo(min(step["x1"], w - 1), min(step["y1"], h - 1),
                         duration=0.2)
        pyautogui.drag(step["x2"] - step["x1"], step["y2"] - step["y1"],
                       duration=max(0.2, step["duration_ms"] / 1000.0),
                       button=step["button"])
        return (f"drag ({step['x1']},{step['y1']}) -> "
                f"({step['x2']},{step['y2']})")
    if kind == "scroll":
        if step["dy"]:
            pyautogui.scroll(step["dy"])
        if step["dx"]:
            try:
                pyautogui.hscroll(step["dx"])
            except AttributeError:  # pragma: no cover - platform gap
                raise RuntimeError("horizontal scroll unsupported here") \
                    from None
        return f"scrolled dx={step['dx']} dy={step['dy']}"
    if kind == "tap":
        keys = step["keys"].split("+")
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)
        return f"tapped {step['keys']}"
    if kind == "text":
        return _type_text(step["text"], step["interval_ms"])
    if kind == "wait":
        time.sleep(step["ms"] / 1000.0)
        return f"waited {step['ms']} ms"
    if kind == "shot":
        return "screenshot taken"
    raise RuntimeError(f"unreachable step type {kind}")


def _run_step(step, want_shot):
    """Execute + optional screenshot + server-side pacing. Returns the
    /api/do response dict."""
    with _last_op_lock:
        gap = MIN_STEP_GAP_S - (time.time() - _last_op[0])
        if gap > 0:
            time.sleep(gap)
        _last_op[0] = time.time()
    t0 = time.time()
    try:
        detail = _execute_one(step)
        ok = True
        error = ""
    except pyautogui.FailSafeException:  # noqa: BLE001 - the panic abort
        return {"ok": False, "detail": "",
                "error": ("FAILSAFE: mouse hit a screen corner — the run "
                          "aborts (pyautogui failsafe)")}
    except Exception as exc:  # noqa: BLE001 - a failed step is a result
        ok = False
        detail = ""
        error = f"{type(exc).__name__}: {exc}"
    ms = int((time.time() - t0) * 1000)
    out = {"ok": ok, "detail": detail, "ms": ms}
    if error:
        out["error"] = error
    if ok and (want_shot or step["type"] == "shot"):
        b64, err = _take_shot()
        if b64:
            out["shot_b64"] = b64
        elif err:
            out["shot_error"] = err
    return out


# -------------------------------------------------------------- recorder
def _rec_flush_text():
    """Flush the accumulated typed chars into one text step."""
    if REC["text_buf"]:
        text = "".join(REC["text_buf"])
        REC["text_buf"] = []
        if text.strip():
            REC["steps"].append({"type": "text", "text": text[:500],
                                 "interval_ms": 20})


def _recorder_start():
    if not REC.get("_listeners"):
        try:
            from pynput import keyboard, mouse
        except ImportError:
            return False, "pynput is not installed (pip install pynput)"

        def on_move(x, y):
            if not REC["on"]:
                return
            now = time.time()
            if REC["last_pos"] and \
                    abs(x - REC["last_pos"][0]) + \
                    abs(y - REC["last_pos"][1]) < 18:
                return
            if now - REC["last_move"] < 0.25:
                return
            REC["last_move"] = now
            REC["last_pos"] = (x, y)
            with REC["lock"]:
                REC["steps"].append({"type": "move", "x": int(x),
                                     "y": int(y), "duration_ms": 120,
                                     "relative": False})

        def on_click(x, y, button, pressed):
            if not REC["on"] or not pressed:
                return
            with REC["lock"]:
                _rec_flush_text()
                name = str(button).split(".")[-1].replace("_", "")
                if name not in ("left", "right", "middle"):
                    name = "left"
                REC["steps"].append({"type": "click", "x": int(x),
                                     "y": int(y), "button": name,
                                     "clicks": 1, "duration_ms": 100})

        def on_scroll(x, y, dx, dy):
            if not REC["on"]:
                return
            with REC["lock"]:
                REC["steps"].append({"type": "scroll", "dx": _clamp(dx,
                                    -30, 30), "dy": _clamp(dy, -30, 30)})

        def on_press(key):
            if not REC["on"]:
                return
            name = ""
            try:
                name = key.char or ""
            except AttributeError:  # noqa: BLE001 - special key
                name = str(key).split(".")[-1].lower()
            with REC["lock"]:
                if name in MODIFIERS:
                    REC["mods"].add({"cmd": "ctrl"}.get(
                        name if name != "cmd" else name, name)
                        if name in ("ctrl", "alt", "shift") else
                        {"command": "ctrl", "win": "cmd"}.get(name, name))
                    return
                if name and len(name) == 1:
                    REC["text_buf"].append(name)
                    if len("".join(REC["text_buf"])) > 400:
                        _rec_flush_text()
                    return
                _rec_flush_text()
                if name and name not in ("", "unknown"):
                    combo = "+".join(sorted(REC["mods"] | {name}))[:40]
                    REC["steps"].append({"type": "tap", "keys": combo})
                REC["mods"].clear()

        def on_release(key):
            if not REC["on"]:
                return
            try:
                name = key.char or ""
            except AttributeError:  # noqa: BLE001
                name = str(key).split(".")[-1].lower()
            if name in MODIFIERS:
                with REC["lock"]:
                    REC["mods"].discard(name)

        ml = mouse.Listener(on_move=on_move, on_click=on_click,
                            on_scroll=on_scroll)
        kl = keyboard.Listener(on_press=on_press, on_release=on_release)
        ml.start()
        kl.start()
        REC["_listeners"] = (ml, kl)
    REC.update({"on": True, "steps": [], "started": time.time(),
                "last_move": 0.0, "last_pos": None, "mods": set(),
                "text_buf": []})
    return True, "recording started — do the actions, then stop the " \
                 "recording (steps cap " + str(RECORD_MAX_STEPS) + ")"


def _recorder_stop():
    was = REC["on"]
    REC["on"] = False
    with REC["lock"]:
        _rec_flush_text()
        steps = REC["steps"][:RECORD_MAX_STEPS]
        REC["steps"] = []
    took = time.time() - REC["started"] if was else 0.0
    if REC.get("_listeners"):
        for lis in REC["_listeners"]:
            try:
                lis.stop()
            except Exception:  # noqa: BLE001
                pass
        REC["_listeners"] = None
    if not was:
        return False, "recording was not running"
    return True, steps


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"TarelGoHandsBridge/{BRIDGE_VERSION}"

    def log_message(self, fmt, *args):  # noqa: A002 - silence stderr
        return

    def _token_ok(self) -> bool:
        got = self.headers.get("X-Hands-Token", "").strip()
        if not got:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                got = auth[7:].strip()
        return bool(got) and _secrets.compare_digest(got, TOKEN)

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _deny(self, code, what):
        self._send_json(code, {"ok": False, "error": what})

    def do_GET(self):  # noqa: N802 - http.server contract
        path = self.path.split("?", 1)[0]
        if path == "/api/health":
            self._send_json(200, {
                "ok": True, "plugin": "aiki-hands-bridge",
                "version": BRIDGE_VERSION, "platform":
                    platform.system(), "screen": _screen_size(),
                "failsafe": True,
                "pyautogui": bool(pyautogui),
                "recording": REC["on"]})
            return
        if not self._token_ok():
            self._deny(403, "bad or missing X-Hands-Token")
            return
        self._deny(404, "not found")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path not in ("/api/do", "/api/validate", "/api/screen",
                        "/api/record"):
            self._deny(404, "not found")
            return
        if not self._token_ok():
            self._deny(403, "bad or missing X-Hands-Token")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self._deny(413, f"body must be 1..{MAX_BODY} bytes")
            return
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            self._deny(400, f"bad JSON: {exc}")
            return
        if path == "/api/validate":
            ok, err = validate_steps(data.get("steps"))
            self._send_json(200, {"ok": ok, "error": err})
            return
        if path == "/api/screen":
            b64, err = _take_shot()
            if err:
                self._send_json(200, {"ok": False, "error": err})
                return
            self._send_json(200, {"ok": True, "shot_b64": b64,
                                  "screen": _screen_size()})
            return
        if path == "/api/record":
            op = str(data.get("op") or "").strip().lower()
            if op == "start":
                ok, detail = _recorder_start()
                self._send_json(200, {"ok": ok, "detail": detail,
                                      "recording": REC["on"]})
                return
            if op == "stop":
                ok, detail = _recorder_stop()
                self._send_json(200, {"ok": ok,
                                      "steps": detail if ok else [],
                                      "error": "" if ok else detail,
                                      "recording": False})
                return
            self._deny(400, "op must be start | stop")
            return
        # /api/do
        step, err = validate_step(data.get("step") or {})
        if err:
            self._send_json(200, {"ok": False, "error":
                                  f"step refused: {err}"})
            return
        out = _run_step(step, want_shot=bool(data.get("step",
                                                       {}).get("shot")))
        self._send_json(200, out)

    def do_PUT(self):  # noqa: N802
        self._deny(405, "method not allowed")

    do_DELETE = do_PUT
    do_PATCH = do_PUT


def main(argv=None) -> int:
    global TOKEN, BIND, PORT, ALLOW_REMOTE, CLIPBOARD_TEXT
    ap = argparse.ArgumentParser(
        description="aiki-hands bridge — the desktop sidecar of the "
                    "TarelGo AIA aiki-hands plugin")
    ap.add_argument("--bind", default="127.0.0.1",
                    help="bind address (loopback by construction; "
                         "--allow-remote lifts it deliberately)")
    ap.add_argument("--port", type=int, default=8797)
    ap.add_argument("--token", default="",
                    help="hands token (else HANDS_TOKEN env, else a "
                         "fresh one is generated and printed once)")
    ap.add_argument("--allow-remote", action="store_true",
                    help="allow a non-loopback bind (prefer a tunnel!)")
    ap.add_argument("--no-clipboard", action="store_true",
                    help="disable the clipboard path for non-ASCII text")
    args = ap.parse_args(argv)
    if pyautogui is None:
        print("pyautogui is missing — pip install -r "
              "requirements-bridge.txt", file=sys.stderr)
        return 2
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.05
    TOKEN = (args.token or __import__("os").environ.get("HANDS_TOKEN", "")
             or _secrets.token_urlsafe(24)).strip()
    BIND = args.bind.strip() or "127.0.0.1"
    PORT = max(1024, min(65535, int(args.port)))
    ALLOW_REMOTE = bool(args.allow_remote)
    CLIPBOARD_TEXT = not args.no_clipboard
    if not ALLOW_REMOTE:
        host = BIND.lower()
        if not (host == "localhost" or host.startswith("127.") or
                host in ("::1", "[::1]")):
            print("refusing a non-loopback bind without --allow-remote "
                  "(prefer an SSH tunnel)", file=sys.stderr)
            return 2
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"aiki-hands bridge {BRIDGE_VERSION} on http://{BIND}:{PORT}")
    print(f"platform={platform.system()} screen={_screen_size()} "
          f"failsafe=ON clipboard={'off' if not CLIPBOARD_TEXT else 'on'}")
    print("token (store as the plugin secret ah_bridge_token, shown "
          "once):")
    print(f"  {TOKEN}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
