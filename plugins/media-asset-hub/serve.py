"""TarelGo AIA — media-asset-hub serve.py sidecar v1.0.0 (stdlib only).

The PUBLIC face of the media-asset-hub store. nginx (or any reverse proxy)
terminates TLS and forwards /media/ here; this process answers ONLY:

    GET /{asset_id}/{token}/{exp}/{filename}   a signed, non-expired URL
    GET /health                                loopback liveness probe

Everything else is refused. The token is urlsafe base64 (no padding) of
HMAC-SHA256(secret, f"{asset_id}:{exp}") — the exact formula the plugin's
mh_sign uses. Verification is fail-closed on every axis:

  - no TARELGO_MH_SECRET / TARELGO_MH_JAIL env  -> refuse to start
  - structural violations (wrong segment count, traversal tricks, bad
    charsets, null bytes)                        -> 403
  - missing/foreign/tampered token              -> 403
  - expired token (exp <= now)                  -> 403
  - unknown asset_id, or a filename that does not match the record -> 404
  - non-GET methods                             -> 405
  - directory listing                           -> does not exist (404)

The asset row is read from the SAME SQLite assets.db (WAL) the plugin
writes — opened read-only, one connection per request. The blob filename
is built from the DATABASE row (sha256 + ext), never from the URL, so a
valid token can only ever resolve to the exact registered bytes.

The serve secret is never printed, never logged, never reflected in an
error body. The access log (JSONL, rotate-by-trim) records the path with
the token segment elided — a log reader cannot replay a URL from it.

Env:
    TARELGO_MH_SECRET   the serve secret (same value as the plugin's
                        mh_serve_secret) — REQUIRED, refuse to start without
    TARELGO_MH_JAIL     the plugin's data dir (where assets.db + blobs/ live)
                        — REQUIRED, refuse to start without

Usage:
    python3 serve.py serve --host 127.0.0.1 --port 8087

nginx (see the plugin README for the full block):
    location /media/ { proxy_pass http://127.0.0.1:8087/; }
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_TAG = "[tarelgo:media-asset-hub:serve]"
DB_NAME = "assets.db"
BLOBS_DIR = "blobs"
ACCESS_LOG = "serve-access.log"
ACCESS_LOG_CAP = 2000                      # lines, then rotate-by-trim to half
MAX_EXP_AHEAD_SEC = 30 * 86400             # serve-side backstop on token life
CHUNK = 64 * 1024

ASSET_ID_RE = re.compile(r"^[0-9a-f]{64}$|^ref[0-9a-f]{24}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")          # sha256 b64url, no pad
EXP_RE = re.compile(r"^[0-9]{10}$")                    # epoch seconds
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
HEALTH_HOSTS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")

# Content-Type resolution: the stored mime first, then the blob extension,
# then the kind. Everything unknown is application/octet-stream — honest
# bytes, no guessing presented as certainty.
EXT_MIME = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml",
    "heic": "image/heic", "mp4": "video/mp4", "webm": "video/webm",
    "mov": "video/quicktime", "avi": "video/x-msvideo", "mp3": "audio/mpeg",
    "ogg": "audio/ogg", "wav": "audio/wav", "m4a": "audio/mp4",
    "aac": "audio/aac", "flac": "audio/flac", "pdf": "application/pdf",
    "zip": "application/zip", "json": "application/json",
    "txt": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8",
    "html": "text/html; charset=utf-8", "gz": "application/gzip",
}
KIND_MIME = {"image": "image/*", "video": "video/*", "audio": "audio/*"}

_log_lock = threading.Lock()
SETTINGS = {"secret": "", "jail": "", "db": "", "blobs": "", "log": ""}


def _token(secret: str, asset_id: str, exp: str) -> str:
    """The one formula, identical to the plugin's mh_sign."""
    digest = hmac.new(secret.encode("utf-8"),
                      f"{asset_id}:{exp}".encode("utf-8"),
                      hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _log_line(record: dict) -> None:
    """JSONL access log, rotate-by-trim at ACCESS_LOG_CAP. The token segment
    is elided BEFORE this call — a log reader cannot replay a URL."""
    try:
        with _log_lock:
            path = SETTINGS["log"]
            if os.path.exists(path) and os.path.getsize(path) > ACCESS_LOG_CAP * 512:
                with open(path, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()[ACCESS_LOG_CAP // 2:]
                with open(path, "w", encoding="utf-8") as fh:
                    fh.writelines(lines)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False)[:600] + "\n")
    except OSError:
        pass  # logging must never take the server down


def _db_read():
    """Read-only connection to the SAME assets.db the plugin writes."""
    return sqlite3.connect(f"file:{SETTINGS['db']}?mode=ro", uri=True, timeout=5)


def _content_type(mime: str, ext: str, kind: str) -> str:
    mime = (mime or "").strip().lower()
    if mime and "/" in mime:
        return mime
    by_ext = EXT_MIME.get((ext or "").lower(), "")
    if by_ext:
        return by_ext
    return f"{KIND_MIME.get(kind, 'application')}/octet-stream"


class Handler(BaseHTTPRequestHandler):
    server_version = "tarelgo-media-asset-hub/1.0.0"
    protocol_version = "HTTP/1.0"          # one request per connection: simple, safe

    # ---- plumbing -------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        """Silence stderr chatter; the JSONL access log is the record."""
        pass

    def _reply(self, code: int, body: bytes, ctype: str,
               extra: dict | None = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _refuse(self, code: int, outcome: str, note: str) -> None:
        self._reply(code, f"{outcome}: {note}\n".encode("utf-8"),
                    "text/plain; charset=utf-8")
        self._access(outcome, code, 0)

    def _access(self, outcome: str, status: int, sent: int) -> None:
        _log_line({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "ip": self.client_address[0],
            "method": self.command,
            "path": self._scrubbed_path(),
            "status": status, "outcome": outcome, "bytes": sent,
        })

    def _scrubbed_path(self) -> str:
        """The request path with the token segment elided. The leading slash
        yields an empty first element: ['', asset_id, token, exp, filename]."""
        parts = urllib.parse.unquote(self.path).split("/")
        if len(parts) >= 5:
            parts[2] = "<tok>"
        return "/".join(parts)[:300]

    # ---- methods --------------------------------------------------------
    def do_GET(self) -> None:                  # noqa: N802 (http.server naming)
        self.route()

    def do_HEAD(self) -> None:                 # noqa: N802
        self._refuse(405, "METHOD_NOT_ALLOWED",
                     "only GET /{asset_id}/{token}/{exp}/{filename} and GET /health exist")

    def do_POST(self) -> None:                 # noqa: N802
        self.do_HEAD()

    def do_PUT(self) -> None:                  # noqa: N802
        self.do_HEAD()

    def do_DELETE(self) -> None:               # noqa: N802
        self.do_HEAD()

    # ---- routing --------------------------------------------------------
    def route(self) -> None:
        raw = urllib.parse.unquote(self.path)
        if "\x00" in raw:
            self._refuse(403, "BAD_REQUEST", "null byte in the path — refused")
            return
        parts = [p for p in raw.split("/") if p != ""]
        if parts == ["health"]:
            self._health()
            return
        if len(parts) != 4:
            # no directory listing, no welcome page, nothing else
            self._refuse(404, "NOT_FOUND",
                         "only GET /{asset_id}/{token}/{exp}/{filename} and /health exist")
            return
        self._serve_signed(parts)

    def _health(self) -> None:
        if self.client_address[0] not in HEALTH_HOSTS:
            self._refuse(403, "HEALTH_REMOTE",
                         "/health answers on loopback only")
            return
        self._reply(200, b"ok\n", "text/plain; charset=utf-8")
        self._access("health", 200, 0)

    def _serve_signed(self, parts: list) -> None:
        """The ONLY media path: asset_id / token / exp / filename.
        Order of checks is fail-closed by design: structure, auth, then data.
        Auth failures answer 403; unknown data answers 404 — a valid token
        is required before the server confirms anything about the store."""
        asset_id, token, exp, filename = parts
        # 1. structure: every segment must match its strict charset shape
        if ("\x00" in "".join(parts) or ".." in "".join(parts)
                or any(p.startswith(".") for p in parts)
                or any("\\" in p or "/" in p for p in parts)):
            self._refuse(403, "TRAVERSAL_REFUSED",
                         "path segments outside the strict URL shape are refused")
            return
        if not ASSET_ID_RE.match(asset_id):
            self._refuse(403, "BAD_ASSET_ID", "asset_id is not a registered shape")
            return
        if not EXP_RE.match(exp):
            self._refuse(403, "BAD_EXP", "exp must be epoch seconds")
            return
        if not FILENAME_RE.match(filename) or ".." in filename:
            self._refuse(403, "BAD_FILENAME", "filename is not a registered shape")
            return
        if not TOKEN_RE.match(token):
            self._refuse(403, "TOKEN_INVALID", "token shape is invalid")
            return
        # 2. expiry
        exp_i = int(exp)
        now = int(time.time())
        if exp_i <= now:
            self._refuse(403, "TOKEN_EXPIRED",
                         f"this signed URL expired at {exp_i}")
            return
        if exp_i - now > MAX_EXP_AHEAD_SEC:
            self._refuse(403, "TOKEN_TOO_LONG",
                         "exp is unreasonably far ahead — refused")
            return
        # 3. authenticity: HMAC over f"{asset_id}:{exp}" with OUR secret
        expected = _token(SETTINGS["secret"], asset_id, exp)
        if not hmac.compare_digest(token, expected):
            self._refuse(403, "TOKEN_INVALID",
                         "token does not match asset_id+exp under the serve secret")
            return
        # 4. the asset must exist in THIS jail, with the EXACT filename
        try:
            con = _db_read()
        except sqlite3.Error as exc:
            self._refuse(500, "STORE_ERROR",
                         f"asset store unreadable: {type(exc).__name__}")
            return
        try:
            row = con.execute(
                "SELECT id, kind, mime, sha256, ext, size, filename "
                "FROM assets WHERE id=?", [asset_id]).fetchone()
        except sqlite3.Error as exc:
            self._refuse(500, "STORE_ERROR", f"asset lookup failed: {type(exc).__name__}")
            return
        finally:
            con.close()
        if row is None or not row[3]:
            self._refuse(404, "NOT_FOUND", "no servable asset with this id")
            return
        asset_id_db, kind, mime, sha, ext, size, filename_db = row
        if filename != filename_db:
            self._refuse(404, "NOT_FOUND", "filename does not match the asset record")
            return
        # 5. the blob path is built from the DATABASE row, never the URL
        blob = os.path.join(SETTINGS["blobs"], f"{sha}.{ext}")
        real = os.path.realpath(blob)
        if not real.startswith(os.path.realpath(SETTINGS["blobs"]) + os.sep) \
                or not os.path.isfile(real):
            self._refuse(404, "NOT_FOUND", "the blob is gone from the store")
            return
        try:
            size = os.path.getsize(real)
            with open(real, "rb") as fh:
                self.send_response(200)
                self.send_header("Content-Type", _content_type(mime, ext, kind))
                self.send_header("Content-Length", str(size))
                self.send_header("Accept-Ranges", "none")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", f"private, max-age={exp_i - now}")
                if kind == "doc" or ext == "svg" or ext == "html":
                    # documents/svg/html served to a browser get a hard sandbox
                    self.send_header("Content-Security-Policy",
                                     "default-src 'none'; sandbox")
                self.send_header("Content-Disposition",
                                 f"inline; filename=\"{filename_db}\"")
                self.end_headers()
                sent = 0
                if self.command != "HEAD":
                    while True:
                        chunk = fh.read(CHUNK)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._access("io_error", 499, 0)
            return
        self._access("ok", 200, sent)


def _fail_start(reason: str) -> None:
    print(f"{LOG_TAG} refusing to start: {reason}", file=sys.stderr)
    raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="serve.py",
        description="media-asset-hub signed-URL sidecar (stdlib http.server)")
    sub = parser.add_subparsers(dest="command")
    serve_p = sub.add_parser("serve", help="serve signed asset URLs")
    serve_p.add_argument("--host", default="127.0.0.1",
                         help="bind address (default 127.0.0.1 — put nginx in front)")
    serve_p.add_argument("--port", type=int, default=8087,
                         help="bind port (default 8087)")
    args = parser.parse_args()
    if args.command != "serve":
        parser.print_help(sys.stderr)
        raise SystemExit(2)

    secret = os.environ.get("TARELGO_MH_SECRET", "").strip()
    jail = os.environ.get("TARELGO_MH_JAIL", "").strip()
    if not secret:
        _fail_start("TARELGO_MH_SECRET is not set — the sidecar is fail-closed")
    if not jail:
        _fail_start("TARELGO_MH_JAIL is not set — point it at the plugin data dir")
    if not os.path.isdir(jail):
        _fail_start(f"TARELGO_MH_JAIL '{jail}' is not a directory")
    db = os.path.join(jail, DB_NAME)
    if not os.path.exists(db):
        _fail_start(f"{db} does not exist — enable the plugin and register an asset")
    blobs = os.path.join(jail, BLOBS_DIR)
    os.makedirs(blobs, exist_ok=True)
    SETTINGS.update({"secret": secret, "jail": jail, "db": db,
                     "blobs": blobs, "log": os.path.join(jail, ACCESS_LOG)})

    # one read at boot proves the DB is readable and the schema is ours;
    # the secret is never echoed — only its presence and length class
    try:
        con = _db_read()
        con.execute("SELECT COUNT(*) FROM assets").fetchone()
        con.close()
    except sqlite3.Error as exc:
        _fail_start(f"assets.db is not readable read-only: {type(exc).__name__}: {exc}")
    print(f"{LOG_TAG} serving signed URLs for jail '{jail}' on "
          f"{args.host}:{args.port} (secret set: yes)", file=sys.stderr)
    print(f"{LOG_TAG} GET /{{asset_id}}/{{token}}/{{exp}}/{{filename}} — "
          "everything else is refused; access log: "
          f"{SETTINGS['log']}", file=sys.stderr)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"{LOG_TAG} shutting down", file=sys.stderr)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
