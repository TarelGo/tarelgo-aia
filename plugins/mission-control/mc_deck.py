# Copyright (c) 2026 TarelGo. License: MIT.
"""mission-control sidecar deck — the Fleet Command Panel.

A loopback-only, dark single-page control panel served by a stdlib
http.server thread inside the plugin process (the tunnel-keeper pattern:
a sidecar that feeds the same SQLite ops deck as the plugin).

Design (matches the plugin's threat model):
  - binds 127.0.0.1 (or another loopback address) ONLY — a non-loopback
    bind is refused by construction; this panel is for the operator's
    own machine (SSH tunnel / local browser), never the internet;
  - every /api call requires the per-install token (secrets.token_urlsafe,
    stored in the plugin's kv table, shown once via mc_deck op=token /
    op=open); token comparison is constant-time;
  - the panel NEVER submits kernel tasks itself: every mutation is a
    whitelisted op POSTed to /api/op, validated, capped, queued into the
    deck_requests table and drained by the plugin's scheduler thread (the
    ONLY task submitter) within one tick;
  - no frameworks, no build step: one HTML file (ui/deck.html), vanilla
    JS that builds DOM with textContent — nothing the fleet writes is
    ever interpreted;
  - request bodies are capped, JSON-only, and every op is journaled by
    the plugin when it drains the queue.
"""
import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLUGIN = None          # the mission-control module (set via set_plugin)
_SERVER = None
_THREAD = None
_BIND = "127.0.0.1"
_PORT = 0
_LOCK = threading.Lock()

HERE = Path(__file__).resolve().parent
MAX_BODY = 16384
STATE_LIMITS = {"journal": 30, "requests": 30}

# The exact op whitelist the panel may queue (mirrors the plugin's
# _REQUEST_HANDLERS — the panel cannot invent new capabilities).
OPS = ("mission_add", "mission_run", "mission_set", "crew_add",
       "crew_remove", "say", "broadcast", "fleet")


def set_plugin(module) -> None:
    global PLUGIN
    PLUGIN = module


# ------------------------------------------------------------------ token
def _token_ensure() -> str:
    con = PLUGIN._con()
    try:
        row = con.execute("SELECT value FROM kv WHERE key='deck_token'"
                          ).fetchone()
        if row and row["value"]:
            return str(row["value"])
        tok = secrets.token_urlsafe(24)
        con.execute("INSERT INTO kv(key, value) VALUES('deck_token', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    [tok])
        con.commit()
        return tok
    finally:
        con.close()


def current_token() -> str:
    if PLUGIN is None:
        return ""
    try:
        return _token_ensure()
    except Exception:  # noqa: BLE001
        return ""


# -------------------------------------------------------------- lifecycle
def _loopback_or_refuse(bind: str) -> str:
    host = (bind or "").strip().lower() or "127.0.0.1"
    if host == "localhost":
        return "127.0.0.1"
    if host.startswith("127.") or host in ("::1", "[::1]"):
        return "127.0.0.1" if host == "localhost" else host
    raise ValueError("the deck binds LOOPBACK ONLY (127.0.0.1) — an "
                     "internet-facing control panel is a different "
                     "threat model and is not supported")


def start(bind: str = "127.0.0.1", port: int = 8788) -> str:
    """Start the sidecar HTTP thread. Returns the panel URL. Idempotent."""
    global _SERVER, _THREAD, _BIND, _PORT
    with _LOCK:
        if _SERVER is not None:
            return url()
        _token_ensure()
        bind_addr = _loopback_or_refuse(bind)
        srv = ThreadingHTTPServer((bind_addr, int(port)), DeckHandler)
        srv.daemon_threads = True
        _SERVER = srv
        _BIND = bind_addr
        _PORT = int(srv.server_address[1])
        _THREAD = threading.Thread(target=srv.serve_forever,
                                   name="mission-control-deck",
                                   daemon=True)
        _THREAD.start()
        return url()


def stop() -> bool:
    """Stop the sidecar. Returns True if it was running."""
    global _SERVER, _THREAD
    with _LOCK:
        srv, thr = _SERVER, _THREAD
        _SERVER, _THREAD = None, None
    if srv is None:
        return False
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:  # noqa: BLE001
        pass
    if thr is not None:
        thr.join(timeout=3)
    return True


def running() -> bool:
    return _SERVER is not None


def url() -> str:
    return f"http://{_BIND}:{_PORT}"


# ---------------------------------------------------------------- handler
class DeckHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TarelGoMCDeck/2.0"

    def log_message(self, fmt, *args):  # noqa: A002 - silence stderr noise
        return

    # -- helpers
    def _token_from_request(self) -> str:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        alt = self.headers.get("X-Deck-Token", "")
        if alt.strip():
            return alt.strip()
        try:
            qs = urllib_parse_qs(self.path)
            return str((qs.get("token") or [""])[0]).strip()
        except Exception:  # noqa: BLE001
            return ""

    def _authorized(self) -> bool:
        want = current_token()
        if not want:
            return False
        got = self._token_from_request()
        return bool(got) and hmac.compare_digest(got, want)

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _deny(self, code: int, what: str) -> None:
        self._send_json(code, {"ok": False, "error": what})

    # -- routes
    def do_GET(self):  # noqa: N802 - http.server contract
        path = self.path.split("?", 1)[0]
        if path == "/":
            page = _resolve_ui()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(page)
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "deck": "mission-control",
                                  "version": "2.0.0"})
            return
        if path == "/api/state":
            if not self._authorized():
                self._deny(403, "bad deck token")
                return
            self._send_json(200, _state_payload())
            return
        self._deny(404, "not found")

    def do_POST(self):  # noqa: N802 - http.server contract
        path = self.path.split("?", 1)[0]
        if path != "/api/op":
            self._deny(404, "not found")
            return
        if not self._authorized():
            self._deny(403, "bad deck token")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self._deny(413, f"body must be 1..{MAX_BODY} bytes")
            return
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            self._deny(400, f"bad JSON: {exc}")
            return
        op = str(data.get("op") or "").strip().lower()
        if op not in OPS:
            self._deny(400, f"op must be one of: {', '.join(OPS)}")
            return
        payload = data.get("payload") if isinstance(
            data.get("payload"), dict) else {}
        ok, detail = PLUGIN.enqueue_request(op, payload, actor="panel")
        self._send_json(200 if ok else 429,
                        {"ok": ok, "detail": detail, "op": op})

    def do_PUT(self):  # noqa: N802
        self._deny(405, "method not allowed")

    do_DELETE = do_PUT
    do_PATCH = do_PUT


def urllib_parse_qs(path: str) -> dict:
    from urllib.parse import parse_qs, urlsplit
    return parse_qs(urlsplit(path).query)


def _resolve_ui() -> bytes:
    """The dark single-page panel (ui/deck.html), read fresh."""
    page = HERE / "ui" / "deck.html"
    if page.is_file():
        return page.read_bytes()
    return (b"<!doctype html><meta charset='utf-8'><title>mission-control"
            b" deck</title><body style='background:#0b0e14;color:#8aa'>"
            b"<p>ui/deck.html is missing from the plugin folder.</p>")


# ------------------------------------------------------------------ state
def _state_payload() -> dict:
    """Everything the panel renders, built through the plugin's own
    read-only actions (same code the chat sees)."""
    mc = PLUGIN
    state: dict = {"ok": True, "deck_url": url(), "now":
                   __import__("time").strftime("%Y-%m-%d %H:%M:%S")}
    out = {}
    ok, _ = mc.action_mc_status({}, out)
    state["status"] = out.get("vars", {}).get("mc", {}) if ok else {}
    out = {}
    ok, _ = mc.action_mc_mission_list({}, out)
    data = out.get("vars", {}).get("mc", {})
    state["missions"] = data.get("missions", [])
    state["missions_text"] = data.get("text", "")
    out = {}
    ok, _ = mc.action_mc_crew({"op": "list"}, out)
    state["crew"] = out.get("vars", {}).get("mc", {}).get("crew", [])
    out = {}
    ok, _ = mc.action_mc_log_tail({"limit": STATE_LIMITS["journal"]}, out)
    state["journal"] = out.get("vars", {}).get("mc", {}).get("log", [])
    try:
        con = mc._con()
        try:
            rows = con.execute(
                "SELECT id, kind, actor, state, result, created_at FROM"
                " deck_requests ORDER BY id DESC LIMIT ?",
                [STATE_LIMITS["requests"]]).fetchall()
            state["requests"] = [dict(r) for r in rows]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        state["requests"] = []
    try:
        state["fleet"] = mc.CTX.pride_control("state")
    except Exception:  # noqa: BLE001
        state["fleet"] = {}
    state["ops"] = OPS
    state["token_ok"] = True
    return state
