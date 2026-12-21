#!/usr/bin/env python3
"""TarelGo AIA — task-composer board sidecar (official TarelGo Development pack).

A stdlib-only HTTP sidecar that serves the drag & drop planning board
(ui/board.html) and a tiny JSON API on top of the SAME board document the
plugin keeps in its data dir (board.json). The browser renders everything;
this process only applies delta ops — no templates, no database, no timers,
no background threads. One small JSON file is the whole server state.

    python3 board.py serve --data-dir /path/to/data/plugins/task-composer \
                           [--host 127.0.0.1] [--port 8747] [--token <secret>]

Endpoints:
  GET  /            the board page (static; ETag + Cache-Control, 304 aware)
  GET  /api/health  {"ok": true, "plugin": "task-composer", "version": ...}
  GET  /api/state   the board document; If-None-Match -> 304 (no body);
                    ?rev=<n>&wait=<s> long-poll (bounded, zero CPU while waiting)
  POST /api/op      apply ONE delta op {"op": "...", "rev": <n>, ...};
                    a stale rev -> 409 with the current document

Single source of truth: the op contract is imported from the plugin entry
module (plugin.py), so the plugin action `compose_board` and this sidecar
cannot drift apart. The data dir is passed via --data-dir (pinned through
TARELGO_BOARD_DATA_DIR) or defaults to ./data next to this file.

Security: bind 127.0.0.1 by default; set --token (or TARELGO_BOARD_TOKEN)
to require "Authorization: Bearer <token>" / "X-Board-Token: <token>" on
every /api/* call. The page asks for the token once and keeps it in
localStorage. Nothing outside the data dir is ever written.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_NAME = "task-composer"
BRAND = "tarelgo"
TARELGO_BOARD_STAMP = f"{BRAND}:{PLUGIN_NAME}:board"

MAX_BODY = 64 * 1024          # a delta op is a couple of hundred bytes
WAIT_MAX_S = 25               # long-poll ceiling
WAIT_TICK_S = 0.25

_OPTS: dict = {"data_dir": "", "token": ""}
_PLUGIN = None               # the imported plugin entry module


def _load_plugin_module():
    """Import the plugin entry module (plugin.py) from this directory so
    the board contract stays single-sourced."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    spec = importlib.util.spec_from_file_location(
        "tarelgo_task_composer_plugin", os.path.join(here, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tarelgo_task_composer_plugin"] = mod
    spec.loader.exec_module(mod)
    return mod


def _check_token(headers) -> bool:
    """True when no token is configured or the header matches."""
    token = _OPTS["token"]
    if not token:
        return True
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip() == token:
        return True
    return headers.get("X-Board-Token", "").strip() == token


BOARD_VERSION = "3.0.0"


class BoardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"tarelgo-board/{BOARD_VERSION}"

    # ------------------------------------------------------------- helpers
    def log_message(self, fmt, *args):  # noqa: N802 — quiet, greppable line
        sys.stderr.write(f"[{BRAND}:task-composer-board] "
                         f"{self.address_string()} {fmt % args}\n")

    def _send(self, code: int, body: bytes, ctype: str,
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code: int, payload, extra: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        extra = dict(extra or {})
        extra.setdefault("Cache-Control", "no-store")
        self._send(code, body, "application/json; charset=utf-8", extra)

    # ------------------------------------------------------------- routes
    def do_GET(self):  # noqa: N802 — http.server contract
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html", "/board.html"):
            return self._page()
        if path == "/favicon.ico":
            return self._send(204, b"", "text/plain")
        if path == "/api/health":
            return self._json(200, {
                "ok": True, "plugin": PLUGIN_NAME, "stamp": TARELGO_BOARD_STAMP,
                "version": getattr(_PLUGIN, "PLUGIN_VERSION", "3.0.0")})
        if path == "/api/state":
            return self._state(query)
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802 — http.server contract
        if not self.path.startswith("/api/op"):
            return self._json(404, {"error": "not found"})
        if not _check_token(self.headers):
            return self._json(401, {"error": "bad or missing board token"})
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self._json(400, {"error": "bad Content-Length"})
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"error": f"body must be 1..{MAX_BODY} bytes"})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "body is not JSON"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        op = payload.get("op", "")
        params = {k: v for k, v in payload.items() if k not in ("op",)}
        state, _err = _PLUGIN._board_load()
        client_rev = payload.get("rev")
        if client_rev is not None and str(client_rev) != str(state.get("rev", 0)):
            return self._json(409, {"error": "stale revision — reload and retry",
                                    "rev": state.get("rev", 0),
                                    "state": state})
        ok, detail, state = _PLUGIN.board_apply(op, params)
        if not ok:
            return self._json(422, {"error": detail, "rev": _rev()})
        return self._json(200, {"ok": True, "detail": detail,
                                "rev": state.get("rev", 0),
                                "state": state})

    # ------------------------------------------------------------- impl
    def _page(self) -> None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "ui", "board.html")
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._json(500, {"error": "ui/board.html is missing"})
        etag = '"tarelgo-board-page-' + hashlib.sha1(body, usedforsecurity=False).hexdigest()[:12] + '"'
        if self.headers.get("If-None-Match", "") == etag:
            return self._send(304, b"", "text/html",
                              {"ETag": etag,
                               "Cache-Control": "public, max-age=86400"})
        self._send(200, body, "text/html; charset=utf-8",
                   {"ETag": etag, "Cache-Control": "public, max-age=86400"})

    def _state(self, query: str) -> None:
        if not _check_token(self.headers):
            return self._json(401, {"error": "bad or missing board token"})
        params = dict(part.split("=", 1) for part in query.split("&")
                      if "=" in part)
        etag = f'"tarelgo-board-r{_rev()}"'
        if self.headers.get("If-None-Match", "") == etag:
            return self._send(304, b"", "application/json", {"ETag": etag})
        # optional bounded long-poll: sleep-wait while the revision stays
        # put; ~0 CPU (a stat() every 250 ms, no computation)
        try:
            want_rev = params.get("rev")
            wait_s = min(float(params.get("wait", 0)), WAIT_MAX_S)
        except ValueError:
            want_rev, wait_s = None, 0.0
        if wait_s > 0 and want_rev is not None \
                and str(want_rev) == str(_rev()):
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline and str(_rev()) == str(want_rev):
                time.sleep(WAIT_TICK_S)
            etag = f'"tarelgo-board-r{_rev()}"'
            if self.headers.get("If-None-Match", "") == etag:
                return self._send(304, b"", "application/json", {"ETag": etag})
        state, err = _PLUGIN._board_load()
        self._json(200, state, {"ETag": etag})


def _rev() -> int:
    state, _err = _PLUGIN._board_load()
    return int(state.get("rev", 0))


def serve(args) -> None:
    _OPTS["data_dir"] = os.path.abspath(args.data_dir)
    _OPTS["token"] = args.token or os.environ.get("TARELGO_BOARD_TOKEN", "")
    os.environ["TARELGO_BOARD_DATA_DIR"] = _OPTS["data_dir"]
    global _PLUGIN
    _PLUGIN = _load_plugin_module()
    os.makedirs(_OPTS["data_dir"], exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), BoardHandler)
    httpd.daemon_threads = True
    print(f"{TARELGO_BOARD_STAMP} v{getattr(_PLUGIN, 'PLUGIN_VERSION', '3.0.0')} "
          f"on http://{args.host}:{args.port}/ (data: {_OPTS['data_dir']}"
          f"{', token: ON' if _OPTS['token'] else ''}) — Ctrl+C to stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="task-composer planning board sidecar (stdlib only)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_serve = sub.add_parser("serve", help="serve the drag & drop board")
    p_serve.add_argument("--host", default="127.0.0.1",
                         help="bind address (default: 127.0.0.1 — local only)")
    p_serve.add_argument("--port", type=int, default=8747,
                         help="bind port (default: 8747)")
    p_serve.add_argument("--data-dir", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data"),
        help="the plugin data dir holding board.json (the AIA data jail "
             "path data/plugins/task-composer)")
    p_serve.add_argument("--token", default="",
                         help="require this token on /api/* (or set "
                              "TARELGO_BOARD_TOKEN)")
    args = parser.parse_args()
    if args.cmd == "serve":
        serve(args)


if __name__ == "__main__":
    main()
