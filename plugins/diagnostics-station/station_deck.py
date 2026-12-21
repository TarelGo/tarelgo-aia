#!/usr/bin/env python3
# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — diagnostics-station deck sidecar (the Manager console).

A stdlib-only HTTP sidecar in the task-composer board tradition: it serves
ui/deck.html and a tiny JSON API on top of the SAME SQLite document the
plugin keeps in its data dir (station_db). Read-mostly by design — the ONLY
write is the quick-switch pin (station_kv.pinned_route), everything else
(models, routes, prompts, bindings, limits) is managed through the plugin's
own actions on the Plugins page / Action Trees.

    python3 station_deck.py serve --data-dir /path/data/plugins/diagnostics-station \
        [--plugin-dir /path/plugins/diagnostics-station] \
        [--host 127.0.0.1] [--port 8761] [--token <secret>]

Endpoints:
  GET  /            the deck page (static, ETag + 304 aware)
  GET  /api/health  {"ok": true, "plugin": "diagnostics-station", ...}
  GET  /api/state   the Manager document (servers/models/routes/usage/prompts/
                    bindings/identities — NEVER a secret value, only refs)
  POST /api/pin     {"route_id": "..."}  — the quick switch
  POST /api/unpin   {}                    — release the quick switch

Security: bind 127.0.0.1 by default; set --token (or TARELGO_DECK_TOKEN) to
require "Authorization: Bearer <token>" / "X-Deck-Token: <token>" on every
/api/* call. Nothing outside the plugin data dir is ever written.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_OPTS: dict = {"data_dir": "", "plugin_dir": "", "token": ""}
_CORE: dict = {}          # lazy-loaded plugin entry module (schema + helpers)


def _load_plugin():
    """The single source of truth: the schema and the state builder are
    imported from the plugin entry module, so the deck can never drift."""
    if _CORE:
        return _CORE
    path = Path(_OPTS["plugin_dir"]) / "plugin.py"
    spec = importlib.util.spec_from_file_location("station_plugin_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CORE["plugin"] = module
    _CORE["manager"] = module._core()
    return _CORE


def _db():
    plugin = _load_plugin()["plugin"]
    path = Path(_OPTS["data_dir"]) / "station_db"
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(plugin._SCHEMA)
    con.commit()
    plugin._core().ensure_schema(con)
    return con


class _KV:
    """The minimal kv surface the manager state builder expects."""

    def __init__(self, con):
        self.con = con

    def q(self, sql, args=()):
        return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def ex(self, sql, args=()):
        self.con.execute(sql, args)
        self.con.commit()

    def kv(self, key, default=""):
        row = self.one("SELECT value FROM station_kv WHERE key=?", [key])
        return row["value"] if row else default

    def kv_set(self, key, value):
        self.ex("INSERT INTO station_kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", [key, value])


def _check_token(headers) -> bool:
    token = _OPTS["token"]
    if not token:
        return True
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip() == token:
        return True
    return headers.get("X-Deck-Token", "").strip() == token


def _etag(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()[:16]


class DeckHandler(BaseHTTPRequestHandler):
    server_version = "TarelGoDeck/2.0"

    def log_message(self, fmt, *args):  # noqa: N802 — quiet by default
        if os.environ.get("TARELGO_DECK_VERBOSE"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------ helpers
    def _json(self, code, payload):
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(blob)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except (ValueError, OSError):
            return {}

    def _guard(self) -> bool:
        if not _check_token(self.headers):
            self._json(403, {"ok": False, "error": "bad or missing token"})
            return False
        return True

    # --------------------------------------------------------------- GET
    def do_GET(self):  # noqa: N802 — http.server contract
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/deck.html"):
            page = Path(_OPTS["plugin_dir"]) / "ui" / "deck.html"
            if not page.is_file():
                self._json(500, {"ok": False, "error": "ui/deck.html is missing"})
                return
            blob = page.read_bytes()
            etag = _etag(blob)
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(blob)
            return
        if not self._guard():
            return
        if path == "/api/health":
            self._json(200, {"ok": True, "plugin": "diagnostics-station",
                             "version": _load_plugin()["plugin"].VERSION})
            return
        if path == "/api/state":
            con = _db()
            try:
                state = _load_plugin()["manager"].deck_state(_KV(con))
                self._json(200, {"ok": True, "state": state})
            finally:
                con.close()
            return
        self._json(404, {"ok": False, "error": "no such path"})

    # -------------------------------------------------------------- POST
    def do_POST(self):  # noqa: N802 — http.server contract
        path = self.path.split("?", 1)[0]
        if not self._guard():
            return
        if path not in ("/api/pin", "/api/unpin"):
            self._json(404, {"ok": False, "error": "no such path"})
            return
        body = self._body()
        con = _db()
        try:
            kv = _KV(con)
            if path == "/api/pin":
                rid = str(body.get("route_id") or "").strip()[:64]
                if not rid or not kv.one("SELECT 1 FROM station_routes WHERE id=?",
                                         [rid]):
                    self._json(400, {"ok": False, "error": "unknown route_id"})
                    return
                kv.kv_set("pinned_route", rid)
                self._json(200, {"ok": True, "pinned": rid})
            else:
                kv.kv_set("pinned_route", "")
                self._json(200, {"ok": True, "pinned": ""})
        finally:
            con.close()


def serve(argv=None) -> int:
    p = argparse.ArgumentParser(description="diagnostics-station deck sidecar")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--data-dir", required=True,
                   help="the plugin data dir (data/plugins/diagnostics-station)")
    s.add_argument("--plugin-dir", default=str(Path(__file__).resolve().parent),
                   help="the plugin folder (defaults to next to this file)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8761)
    s.add_argument("--token", default=os.environ.get("TARELGO_DECK_TOKEN", ""))
    args = p.parse_args(argv)
    _OPTS["data_dir"] = str(Path(args.data_dir).resolve())
    _OPTS["plugin_dir"] = str(Path(args.plugin_dir).resolve())
    _OPTS["token"] = args.token
    Path(_OPTS["data_dir"]).mkdir(parents=True, exist_ok=True)
    _load_plugin()   # fail fast on a missing plugin folder
    httpd = ThreadingHTTPServer((args.host, args.port), DeckHandler)
    print(f"deck: http://{args.host}:{args.port}/  "
          f"(data {_OPTS['data_dir']}, token "
          f"{'ON' if _OPTS['token'] else 'OFF — loopback only'})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(serve())
