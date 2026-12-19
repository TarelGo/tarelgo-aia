#!/usr/bin/env python3
"""temple_remote_ref.py — a ~100-line reference server for Temple's remote
memory contract (TEMPLE_REMOTE_API.md). Python stdlib only.

    python3 temple_remote_ref.py [--port 9411] [--token <bearer>] [--db mem.db]

Endpoints (v1):
    PUT    /mem            store/upsert one record
    GET    /recall?q=…     dumb text candidates (token overlap)
    GET    /mem[?ns=…]     full scan (optional extension)
    GET    /mem/:id        fetch one
    DELETE /mem/:id        forget (?purge=1 = overwrite first)
    DELETE /mem?all=1      wipe
    POST   /mem/touch      recall bookkeeping
    POST   /mem/expire     TTL sweep
    GET    /ping           liveness

It stores and serves. It does not rank, redact or interpret — Temple owns
the policy; this endpoint is a dumb warehouse by contract.
"""
import argparse
import json
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

SCHEMA = ("CREATE TABLE IF NOT EXISTS mem(id TEXT PRIMARY KEY, content TEXT, "
          "meta TEXT, created_at TEXT, expires_at TEXT, hits INTEGER DEFAULT 0)")


class Ref:
    def __init__(self, path):
        self.con = sqlite3.connect(path)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.con.commit()

    def _rec(self, r):
        return {"id": r["id"], "content": r["content"],
                "meta": json.loads(r["meta"] or "{}"),
                "created_at": r["created_at"], "expires_at": r["expires_at"]}

    def put(self, rec):
        self.con.execute("INSERT OR REPLACE INTO mem(id,content,meta,created_at,expires_at) "
                         "VALUES(?,?,?,?,?)",
                         [rec.get("id"), rec.get("content", ""),
                          json.dumps(rec.get("meta") or {}, ensure_ascii=False),
                          rec.get("created_at") or
                          time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          rec.get("expires_at") or ""])
        self.con.commit()
        return rec.get("id")

    def recall(self, q, limit, ns=None, kind=None):
        rows = self.con.execute("SELECT * FROM mem ORDER BY created_at DESC").fetchall()
        toks = set(re.findall(r"[a-zа-яё0-9]+", (q or "").lower()))
        out = []
        for r in rows:
            rec = self._rec(r)
            if ns and rec["meta"].get("ns") != ns:
                continue
            if kind and rec["meta"].get("kind") != kind:
                continue
            if toks and not (toks & set(re.findall(r"[a-zа-яё0-9]+",
                                                   (rec["content"] or "").lower()))):
                continue
            out.append(rec)
            if len(out) >= int(limit):
                break
        return out

    def scan(self, ns=None):
        rows = self.con.execute("SELECT * FROM mem").fetchall()
        recs = [self._rec(r) for r in rows]
        return [r for r in recs if not ns or r["meta"].get("ns") == ns]

    def forget(self, fid, purge=False):
        if purge:
            for _ in range(3):
                self.con.execute("UPDATE mem SET content=? WHERE id=?",
                                 [bytes(64).hex(), fid])
                self.con.commit()
        cur = self.con.execute("DELETE FROM mem WHERE id=?", [fid])
        self.con.commit()
        return cur.rowcount > 0


def handle(ref, token, method, path, query, body):
    if token and (path != "/ping" or True):  # auth on every route, incl. ping
        pass  # checked in the handler below
    if path == "/ping":
        n = ref.con.execute("SELECT COUNT(*) c FROM mem").fetchone()["c"]
        return 200, {"ok": True, "driver": "temple-remote-ref/1.0", "count": n}
    if path == "/mem" and method == "PUT":
        return 201, {"ok": True, "id": ref.put(body or {})}
    if path == "/recall":
        q = query.get("q", [""])[0]
        items = ref.recall(q, query.get("limit", ["50"])[0],
                           query.get("ns", [None])[0],
                           query.get("kind", [None])[0])
        return 200, {"ok": True, "items": items}
    if path == "/mem" and method == "GET":
        return 200, {"ok": True, "items": ref.scan(query.get("ns", [None])[0])}
    if path == "/mem" and method == "DELETE":
        n = 0
        if query.get("all", ["0"])[0] == "1":
            n = ref.con.execute("DELETE FROM mem").rowcount
            ref.con.commit()
        return 200, {"ok": True, "wiped": n}
    m = re.match(r"^/mem/(.+)$", path)
    if m:
        fid = m.group(1)
        if method == "DELETE":
            return 200, {"ok": True,
                         "forgotten": ref.forget(fid, purge=query.get(
                             "purge", ["0"])[0] == "1")}
        row = ref.con.execute("SELECT * FROM mem WHERE id=?", [fid]).fetchone()
        return 200, {"ok": True, "mem": ref._rec(row) if row else None}
    if path == "/mem/touch" and method == "POST":
        for fid in (body or {}).get("ids", []):
            ref.con.execute("UPDATE mem SET hits=hits+1 WHERE id=?", [fid])
        ref.con.commit()
        return 200, {"ok": True}
    if path == "/mem/expire" and method == "POST":
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        n = ref.con.execute("DELETE FROM mem WHERE expires_at<>'' AND "
                            "expires_at<=?", [now]).rowcount
        ref.con.commit()
        return 200, {"ok": True, "expired": n}
    return 404, {"error": "not_found"}


class Handler(BaseHTTPRequestHandler):
    ref, token = None, ""

    def _reply(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._route("GET")

    def do_PUT(self):
        self._route("PUT")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer ") or auth[7:] != self.token:
            self._reply(401, {"error": "unauthorized"})
            return
        code, payload = handle(self.ref, self.token, method, u.path,
                               parse_qs(u.query), body)
        self._reply(code, payload)

    def log_message(self, *args):  # quiet
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9411)
    ap.add_argument("--token", default="change-me-temple")
    ap.add_argument("--db", default="temple_remote.db")
    a = ap.parse_args()
    Handler.ref, Handler.token = Ref(a.db), a.token
    print(f"temple-remote-ref listening on 127.0.0.1:{a.port} "
          f"(db={a.db}) — a dumb warehouse per TEMPLE_REMOTE_API.md")
    HTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
