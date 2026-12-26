#!/usr/bin/env python3
"""TarelGo AIA — tunnel-keeper sidecar: the SSH tunnels panel (dark, one page).

A stdlib-only HTTP sidecar in the exact pattern of the task-composer board:
it serves ui/panel.html and a tiny JSON API on top of the SAME SQLite deck
the plugin keeps in its data dir (tunnels.db). The browser renders
everything; this process NEVER spawns ssh — it writes ops rows the plugin's
supervisor (inside the running AIA kernel) drains and executes. Single
spawner, zero cross-process races.

    python3 tunnel_board.py serve --data-dir /path/to/data/plugins/tunnel-keeper \
                                  [--host 127.0.0.1] [--port 8750] [--token <secret>]

Endpoints (all /api/* require the token: "Authorization: Bearer <token>"
or "X-Board-Token: <token>"):
  GET  /            the panel page (static; asks for the token once,
                    keeps it in localStorage)
  GET  /api/health  {"ok": true, "plugin": "tunnel-keeper", "version": ...}
  GET  /api/state   tunnels + mappings + live status + pending ops
  POST /api/tunnel  {"action": "add"|"edit"|"remove", ...spec or id+confirm}
  POST /api/op      {"op": "up"|"down"|"restart"|"check", "id": <tunnel id>}

Security: binds 127.0.0.1 by default; the token is required on every /api/*
call (auto-generated to data_dir/board-token.txt when not passed); bodies
are capped at 256 KB; every value the panel sends is validated by the
plugin's OWN argv gates (this module imports plugin.py — the single source
of truth, the same discipline as the task-composer board). Nothing outside
the data dir is ever written.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_NAME = "tunnel-keeper"
BRAND = "tarelgo"
TARELGO_BOARD_STAMP = f"{BRAND}:{PLUGIN_NAME}:board"
MAX_BODY = 256 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = None  # the imported plugin entry module (the contract), set in main


def _load_plugin_module():
    """Import plugin.py from this directory so the panel and the plugin
    cannot drift apart (same move as the task-composer board)."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    path = os.path.join(HERE, "plugin.py")
    spec = importlib.util.spec_from_file_location("tunnel_keeper_plugin", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    print(f"{stamp} INFO [tunnel-board] {message}", flush=True)


def _resolve_token(args) -> str:
    """--token wins, then TUNNEL_BOARD_TOKEN, then (auto) the persisted
    token file in the data dir — generated once, 32 url-safe bytes."""
    if args.token:
        return args.token
    env = os.environ.get("TUNNEL_BOARD_TOKEN", "").strip()
    if env:
        return env
    path = os.path.join(args.data_dir, "board-token.txt")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            stored = fh.read().strip()
        if stored:
            return stored
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    os.makedirs(args.data_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(token)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    _log(f"generated board token -> {path}")
    return token


def _resolve_ui() -> bytes:
    path = os.path.join(HERE, "ui", "panel.html")
    if os.path.isfile(path):
        with open(path, "rb") as fh:
            return fh.read()
    return (b"<html><body><h1>tunnel-keeper</h1>"
            b"<p>ui/panel.html is missing from the plugin folder.</p>"
            b"</body></html>")


class BoardHandler(BaseHTTPRequestHandler):
    server_version = "tunnel-board"  # refined to the plugin version in main()
    token = ""
    data_dir = ""

    # ------------------------------------------------------------ plumbing
    def log_message(self, fmt, *args):  # flat grep-first line
        _log(f"{self.address_string()} {fmt % args}")

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer ") and header[7:].strip() == self.token:
            return True
        alt = self.headers.get("X-Board-Token", "")
        return bool(alt) and alt.strip() == self.token

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    # ------------------------------------------------------------ routing
    def do_GET(self):  # noqa: N802 (http.server contract)
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = _resolve_ui()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Tarelgo-Board", TARELGO_BOARD_STAMP)
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/health":
            self._json(200, {"ok": True, "plugin": PLUGIN_NAME,
                             "version": PLUGIN.PLUGIN_VERSION})
            return
        if path == "/api/state":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "token required"})
                return
            conn = PLUGIN.deck_connect(data_dir=self.data_dir)
            try:
                payload = PLUGIN.state_payload(conn)
                payload["supervisor"] = _supervisor_hint(conn)
                payload["stamp"] = TARELGO_BOARD_STAMP
                self._json(200, payload)
            finally:
                conn.close()
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802 (http.server contract)
        path = self.path.split("?", 1)[0]
        if path not in ("/api/tunnel", "/api/op"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not self._authorized():
            self._json(401, {"ok": False, "error": "token required"})
            return
        try:
            data = self._read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"ok": False, "detail": f"bad body: {exc}"})
            return
        conn = PLUGIN.deck_connect(data_dir=self.data_dir)
        try:
            if path == "/api/tunnel":
                ok, detail = _handle_tunnel(conn, data)
            else:
                ok, detail = _handle_op(conn, data)
            self._json(200 if ok else 400, {"ok": ok, "detail": detail})
        except PLUGIN.GateError as exc:
            try:
                PLUGIN._deny(conn, "panel", "gate refusal: " + str(exc))
            except Exception:
                pass
            self._json(400, {"ok": False, "detail": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "detail": f"board error: {exc}"})
        finally:
            conn.close()


def _handle_tunnel(conn, data) -> "tuple[bool, str]":
    """add / edit / remove — straight through the plugin's own gates."""
    action = str(data.get("action", "")).strip()
    actor = "panel"
    max_tunnels = PLUGIN._cfg_int("max_tunnels", 1, 100)
    max_maps = PLUGIN._cfg_int("max_mappings", 1, 25)
    allow_any = PLUGIN._cfg("allow_remote_any") == "1"
    if action == "add":
        spec = {k: data.get(k) for k in
                ("name", "ssh_host", "ssh_port", "ssh_user", "identity_path",
                 "auto_up", "enabled", "note", "mappings")}
        return PLUGIN.add_tunnel(conn, spec, actor=actor,
                                 max_tunnels=max_tunnels,
                                 max_mappings=max_maps,
                                 allow_remote_any=allow_any)[:2]
    if action == "edit":
        tid = data.get("id")
        row = conn.execute("SELECT id FROM tunnels WHERE id=? OR name=?",
                           (tid, tid)).fetchone()
        if row is None:
            return False, f"tunnel {tid!r} not found"
        spec = {k: data.get(k) for k in
                ("name", "ssh_host", "ssh_port", "ssh_user", "identity_path",
                 "auto_up", "enabled", "note", "mappings")
                if k in data}
        return PLUGIN.edit_tunnel(conn, row["id"], spec, actor=actor,
                                  max_mappings=max_maps,
                                  allow_remote_any=allow_any)[:2]
    if action == "remove":
        tid = data.get("id")
        row = conn.execute("SELECT id FROM tunnels WHERE id=? OR name=?",
                           (tid, tid)).fetchone()
        if row is None:
            return False, f"tunnel {tid!r} not found"
        return PLUGIN.remove_tunnel(conn, row["id"],
                                    data.get("confirm"), actor=actor)[:2]
    return False, f"unknown tunnel action {action!r}"


def _handle_op(conn, data) -> "tuple[bool, str]":
    """Queue an op for the supervisor (the ONLY spawner, inside the kernel)."""
    op = str(data.get("op", "")).strip().lower()
    if op not in ("up", "down", "restart", "check"):
        return False, f"unknown op {op!r}"
    tid = data.get("id")
    row = conn.execute("SELECT id FROM tunnels WHERE id=? OR name=?",
                       (tid, tid)).fetchone()
    if row is None:
        return False, f"tunnel {tid!r} not found"
    conn.execute(
        "INSERT INTO ops (op, tunnel_id, actor, created_at) VALUES (?,?,?,?)",
        (op, row["id"], "panel", PLUGIN._now()))
    conn.commit()
    return True, (f"op '{op}' queued for tunnel #{row['id']} — the "
                  "supervisor inside AIA picks it up within ~1 s")


def _supervisor_hint(conn) -> dict:
    """A coarse liveness hint: fresh done ops mean the kernel is draining."""
    row = conn.execute(
        "SELECT done_at FROM ops WHERE status='done' "
        "ORDER BY id DESC LIMIT 1").fetchone()
    return {"last_done_op": row["done_at"] if row else None,
            "hint": "the supervisor runs INSIDE the AIA kernel process "
                    "(START-AIA.bat) — without AIA ops stay pending"}


def serve(args) -> int:
    token = _resolve_token(args)
    BoardHandler.token = token
    BoardHandler.data_dir = os.path.abspath(args.data_dir)
    os.makedirs(BoardHandler.data_dir, exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), BoardHandler)
    _log(f"panel on http://{args.host}:{args.port}/ "
         f"(data {BoardHandler.data_dir})")
    _log("token: --token / TUNNEL_BOARD_TOKEN / board-token.txt in the "
         "data dir")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _log("bye")
    return 0


def main(argv=None) -> int:
    global PLUGIN
    PLUGIN = _load_plugin_module()
    BoardHandler.server_version = f"tunnel-board/{PLUGIN.PLUGIN_VERSION}"
    parser = argparse.ArgumentParser(
        prog="tunnel_board.py",
        description=f"{BRAND} {PLUGIN_NAME} — SSH tunnels panel (sidecar)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_serve = sub.add_parser("serve", help="serve the panel")
    p_serve.add_argument("--data-dir", required=True,
                         help="the plugin data dir (holds tunnels.db)")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8750)
    p_serve.add_argument("--token", default="", help="board token (else "
                         "TUNNEL_BOARD_TOKEN or auto-generated token file)")
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return serve(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
