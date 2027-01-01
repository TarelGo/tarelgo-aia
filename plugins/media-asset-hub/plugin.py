# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — media-asset-hub plugin v1.0.0 (Plugin API 2.x, free pack).

The signed-URL seam for the connector fleet. Every URL-based media upload in
the pack wants a PUBLIC, expiring link: ig_publish takes image_url, pin_create
pulls image_url (PULL), li_post attaches a picture URL, YouTube thumbnails and
Threads carousels are no different. Handing those connectors a raw internal
path or a forever-link is either impossible or a leak. This plugin closes the
gap:

    mh_register (content lands in the fs jail)
        -> content-addressed store: blobs/<sha256>.<ext> + SQLite assets.db
        -> mh_sign -> {mh.url} = <mh_public_base>/<asset_id>/<token>/<exp>/<filename>
            -> the connector uses {mh.url} as its image_url / media_url
            -> serve.py (stdlib sidecar behind nginx) verifies the token and
               serves the bytes until exp, refusing everything else
        -> mh_forget / mh_gc keep the store honest and capped

Design, fail-closed:
  - Content-addressed bytes: "path"/"base64" hash the content with sha256;
    the blob filename IS the hash; identical content dedupes onto one record
    and bumps use_count instead of wasting the store.
  - Honest pointer mode: "url_ref" stores the URL verbatim, hash empty,
    verified=false — NO network permission, never fetched, never vouched
    for; pointer records cannot be signed.
  - Signing is fail-closed: no mh_serve_secret, no signature; the secret
    never appears in any output, log, journal line or event payload.
  - Token = urlsafe HMAC-SHA256(secret, f"{asset_id}:{exp}"); serve.py
    recomputes it and refuses foreign-secret, tampered, expired tokens.
  - The store is jailed and capped: register refuses past mh_max_store_mb;
    mh_gc removes blobs no live signed URL references past mh_gc_days.

assets.db is SQLite (WAL) in the fs-jailed data dir (the notify-hub /
connector-scheduler pattern). serve.py is a DEPENDENCY-FREE sidecar (stdlib
http.server) reading the same assets.db read-only; it serves nothing but
signed paths. No bridge, no Dolphin, no network permission.

Trail (see README): mh_register {...} -> mh_sign {name, ttl_minutes?} ->
{mh.url} -> ig_publish {media_type: "photo", image_url: "{mh.url}"}

Branding: TARELGO_MH_STAMP "tarelgo:media-asset-hub:v1" — the greppable stamp
on every audit line (audit.jsonl in the fs jail).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing

PLUGIN_NAME = "media-asset-hub"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_MH_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"
EVENT_NS = "custom.mediahub"                   # custom.mediahub.*
LOG_TAG = f"[{BRAND}:{PLUGIN_NAME}]"

DB_NAME = "assets.db"
BLOBS_DIR = "blobs"
AUDIT_FILE = "audit.jsonl"
AUDIT_LINE_CAP = 2000

KINDS = ("image", "video", "audio", "doc")
SOURCES = ("path", "base64", "url_ref")

B64_MAX_BYTES = 8 * 1024 * 1024                # inline cap per the spec (8 MB)
STORE_CAP_DEFAULT_MB = 512
GC_DAYS_DEFAULT = 30
TTL_DEFAULT_MIN = 60
TTL_MIN, TTL_MAX = 1, 10080                    # 1 minute .. 7 days
ASSET_ID_HEX_RE = re.compile(r"^[0-9a-f]{64}$")     # content-addressed ids
ASSET_ID_REF_RE = re.compile(r"^ref[0-9a-f]{24}$")  # pointer-only ids
NAME_CAP = 120
MIME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/"
                     r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$")
MIME_CAP = 100
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,29}$")
TAGS_MAX = 12
LIST_LIMIT_MAX = 200
PATH_REQUEST_CAP = 4096                        # a jail path longer than this is noise
DEFAULT_MIME = "application/octet-stream"

# mime -> canonical extension for blob filenames (best effort, honest)
MIME_EXT = {
    "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
    "image/webp": "webp", "image/svg+xml": "svg", "image/heic": "heic",
    "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
    "video/x-msvideo": "avi", "audio/mpeg": "mp3", "audio/ogg": "ogg",
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/mp4": "m4a",
    "audio/aac": "aac", "audio/flac": "flac", "application/pdf": "pdf",
    "application/zip": "zip", "application/json": "json", "text/plain": "txt",
    "text/markdown": "md", "text/html": "html",
}
# content magic -> (extension, mime): byte sniffing, not guessing. MP4-family
# boxes carry "ftyp" at offset 4 (after the size word) and RIFF containers
# resolve by their form type — both handled in _sniff.
MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ("png", "image/png")),
    (b"\xff\xd8\xff", ("jpg", "image/jpeg")),
    (b"GIF87a", ("gif", "image/gif")), (b"GIF89a", ("gif", "image/gif")),
    (b"%PDF-", ("pdf", "application/pdf")),
    (b"PK\x03\x04", ("zip", "application/zip")),
    (b"OggS", ("ogg", "audio/ogg")), (b"ID3", ("mp3", "audio/mpeg")),
    (b"\xff\xfb", ("mp3", "audio/mpeg")), (b"\xff\xf3", ("mp3", "audio/mpeg")),
    (b"RIFF", ("riff", "")),                   # resolved below (WEBP / WAV)
    (b"\x1a\x45\xdf\xa3", ("webm", "video/webm")),
    (b"\x1f\x8b", ("gz", "application/gzip")),
)

_lock = threading.RLock()                      # guards blob writes + register
STATS = {"registered": 0, "deduped": 0, "signed": 0, "forgotten": 0,
         "gc_runs": 0, "gc_blobs": 0, "tag_updates": 0}

# --- tiny helpers -----------------------------------------------------------
def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]

def _now() -> float:
    return time.time()

def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else ""

def _refuse(code: str, detail: str) -> tuple[bool, str, dict]:
    """Every refusal is a structured SCREAMING_SNAKE code plus honest text;
    impl-level refusals carry an empty vars payload."""
    return False, f"{code}: {detail}", {}

def _normalize_tags(raw) -> tuple[list[str], str]:
    """Accept a list or a comma string; return (tags, error). Lowercased,
    charset-checked, deduped, capped — a tag is a filter key, not prose."""
    if raw is None:
        return [], ""
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(t).strip() for t in raw]
    else:
        return [], "tags must be a list or a comma-separated string"
    out: list[str] = []
    for t in items:
        t = t.lower()
        if t and not TAG_RE.match(t):
            return [], (f"bad tag '{_clip(t, 40)}' — lowercase letters, digits, "
                        "dot, dash, underscore, max 30 chars")
        if t and t not in out:
            out.append(t)
    if len(out) > TAGS_MAX:
        return [], f"too many tags ({len(out)} > {TAGS_MAX})"
    return out, ""

# --- context hub (pack tradition: one brand hub) ----------------------------
class TarelgoHub:
    def __init__(self, plugin: str) -> None:
        self.ctx, self.brand, self.plugin, self.log_tag = None, BRAND, plugin, LOG_TAG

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

    def secret(self, key: str) -> str:
        """The serve secret, or '' — never logged, never echoed, never stored
        anywhere but inside the HMAC. Empty means refuse to sign."""
        getter = getattr(self.ctx, "secret", None) if self.ctx else None
        if getter is None:
            return ""
        try:
            value = getter(key)
        except Exception:  # noqa: BLE001 — a broken secret door refuses
            return ""
        return str(value).strip() if value else ""

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_MH_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path(AUDIT_FILE), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False)[:AUDIT_LINE_CAP] + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                # the bus is sugar, never the path; payloads are clipped
                self.ctx.event_emit(f"{EVENT_NS}.{name}",
                                    data if len(json.dumps(data, ensure_ascii=False)) <= 2000
                                    else {"clipped": True})
        except Exception:  # noqa: BLE001
            pass

TARELGO = TarelgoHub(PLUGIN_NAME)

# --- asset storage (SQLite WAL inside the fs jail — the notify-hub pattern) --
def _db() -> sqlite3.Connection:
    con = sqlite3.connect(TARELGO.ctx.data_path(DB_NAME), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con

def _init_db() -> None:
    with closing(_db()) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS assets("
            " id TEXT PRIMARY KEY,"
            " name TEXT DEFAULT '', kind TEXT DEFAULT 'doc',"
            " mime TEXT DEFAULT '', sha256 TEXT DEFAULT '',"
            " ext TEXT DEFAULT 'bin', size INTEGER DEFAULT 0,"
            " filename TEXT DEFAULT '', source TEXT DEFAULT '',"
            " url TEXT DEFAULT '', url_fingerprint TEXT DEFAULT '',"
            " verified INTEGER DEFAULT 0, tags TEXT DEFAULT '',"
            " use_count INTEGER DEFAULT 1, created_ts TEXT DEFAULT '',"
            " created_real REAL DEFAULT 0, last_used REAL DEFAULT 0,"
            " last_signed REAL DEFAULT 0,"
            " last_sign_ttl_min INTEGER DEFAULT 0)")
        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind)",
            "CREATE INDEX IF NOT EXISTS idx_assets_last_used ON assets(last_used)",
            "CREATE INDEX IF NOT EXISTS idx_assets_fingerprint ON assets(url_fingerprint)"):
            con.execute(stmt)

def _jail_root() -> str:
    """The plugin's fs-jailed data dir: data_path() hands out jail paths; the
    jail is where those paths live."""
    return os.path.dirname(os.path.realpath(TARELGO.ctx.data_path("_mh_jail_probe_")))

def _blobs_dir() -> str:
    path = TARELGO.ctx.data_path(BLOBS_DIR)
    os.makedirs(path, exist_ok=True)
    return path

def _blob_path(sha256_hex: str, ext: str) -> str:
    return os.path.join(_blobs_dir(), f"{sha256_hex}.{ext}")

def _store_bytes() -> int:
    total = 0
    try:
        for name in os.listdir(_blobs_dir()):
            fp = os.path.join(_blobs_dir(), name)
            try:
                total += os.path.getsize(fp) if os.path.isfile(fp) else 0
            except OSError:  # noqa: BLE001 — a vanishing file is not an error
                continue
    except OSError:
        return 0
    return total

# --- content addressing: sniffing, extensions, slugs, safe serve filename ---
def _sniff(data: bytes) -> tuple[str, str]:
    """Best-effort sniffing by magic bytes; ('', '') means 'no idea' — the caller
    falls back to the given mime/kind. Byte-level detection."""
    if len(data) >= 12 and data[4:8] == b"ftyp":      # ISO media family
        return ("mov", "video/quicktime") if data[8:12].startswith(b"qt") \
            else ("mp4", "video/mp4")
    for magic, pair in MAGIC:
        if data.startswith(magic):
            if magic == b"RIFF":                    # resolved by form type
                if data[8:12] == b"WEBP":
                    return "webp", "image/webp"
                if data[8:12] == b"WAVE":
                    return "wav", "audio/wav"
                return "", ""
            return pair
    return "", ""

def _ext_from_mime(mime: str) -> str:
    return MIME_EXT.get(mime.lower(), "")

def _ext_from_name(name: str) -> str:
    base = os.path.basename(str(name or "")).strip()
    if "." not in base:
        return ""
    tail = base.rsplit(".", 1)[1].lower()
    return tail if re.match(r"^[a-z0-9]{1,8}$", tail) else ""

def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower())
    return re.sub(r"-{2,}", "-", s).strip("-")[:40].strip("-") or "asset"

def _serve_filename(name: str, ext: str) -> str:
    """A URL-safe deterministic filename — the signed URL carries it and serve.py
    refuses anything else, so it must contain no tricks."""
    ext = re.sub(r"[^a-z0-9]", "", str(ext or ""))[:8] or "bin"
    return f"{_slug(name)}.{ext}"

def _write_blob(data: bytes, ext: str) -> tuple[str, bool]:
    """Write bytes into the content-addressed store; returns (sha256, existed).
    The blob filename IS the content hash — identical bytes land on the same
    file, so dedupe happens before we touch the disk."""
    sha = hashlib.sha256(data).hexdigest()
    final = _blob_path(sha, ext)
    if os.path.exists(final):
        return sha, True
    tmp = os.path.join(_blobs_dir(), f".tmp-{os.getpid()}-{sha[:12]}")
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, final)
    return sha, False

def _read_source_file(path: str) -> tuple[bytes, str]:
    """Read a 'path' mode source: the path MUST resolve inside the fs jail —
    realpath first, containment second, traversal refused loudly."""
    raw = str(path or "").strip()
    if not raw:
        return b"", "give path='<file inside the plugin data dir>'"
    if len(raw) > PATH_REQUEST_CAP:
        return b"", "path is absurdly long — refusing"
    if "\x00" in raw:
        return b"", "path contains a null byte — refusing"
    jail = _jail_root()
    real = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(jail, raw))
    if real != jail and not real.startswith(jail + os.sep):
        return b"", (f"path '{_clip(raw, 120)}' resolves OUTSIDE the fs jail "
                     f"({os.path.basename(jail)}) — traversal refused; place "
                     "the file inside the plugin data dir first")
    if real == jail or os.path.isdir(real):
        return b"", "path points at a directory — give the file itself"
    try:
        with open(real, "rb") as fh:
            return fh.read(), ""
    except OSError as exc:
        return b"", f"cannot read '{_clip(raw, 120)}': {type(exc).__name__}"

# --- token helpers (the same formula lives in serve.py — one contract) ------
def _sign_token(secret: str, asset_id: str, exp: int) -> str:
    """urlsafe HMAC-SHA256 of f"{asset_id}:{exp}" with the serve secret, base64url
    without padding — one URL path segment, no quoting needed."""
    digest = hmac.new(secret.encode("utf-8"),
                      f"{asset_id}:{exp}".encode("utf-8"),
                      hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

def mh_url_hint(url: str) -> str:
    """The URL shape with the token elided — the Journal can carry the shape."""
    parts = url.rstrip("/").split("/")
    if len(parts) >= 4:
        parts[-3] = "<token>"
        return "/".join(parts)
    return "<signed url>"

def _record_public(row: dict) -> dict:
    """A DB row for humans: booleans and ISO stamps, no internals leaked. Never
    contains the secret or a live token — tokens exist only in the signed URL."""
    return {
        "asset_id": row.get("id", ""), "name": row.get("name", ""),
        "kind": row.get("kind", ""),
        "mime": row.get("mime", "") or DEFAULT_MIME,
        "sha256": row.get("sha256", ""), "size": int(row.get("size") or 0),
        "filename": row.get("filename", ""), "source": row.get("source", ""),
        "url": row.get("url", ""), "verified": bool(row.get("verified")),
        "tags": [t for t in str(row.get("tags") or "").split(",") if t],
        "use_count": int(row.get("use_count") or 0),
        "created_at": row.get("created_ts", ""),
        "last_used_at": _iso(row.get("last_used") or 0),
        "last_signed_at": _iso(row.get("last_signed") or 0),
    }

def _insert_asset(con, asset_id: str, name: str, kind: str, mime: str,
                  sha: str, ext: str, size: int, filename: str, source: str,
                  url: str, fingerprint: str, verified: int, tags: str,
                  now: float) -> None:
    """One INSERT shared by the content and pointer branches (use_count 1)."""
    con.execute(
        "INSERT INTO assets(id, name, kind, mime, sha256, ext, size,"
        " filename, source, url, url_fingerprint, verified, tags,"
        " use_count, created_ts, created_real, last_used,"
        " last_signed, last_sign_ttl_min)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,0,0)",
        [asset_id, name, kind, mime, sha, ext, size, filename, source,
         url, fingerprint, verified, tags, _now_iso(), now, now])

def _bump_use(con, asset_id: str, now: float) -> None:
    """Dedupe: an identical registration re-points at the one record."""
    con.execute("UPDATE assets SET use_count=use_count+1, last_used=? WHERE id=?",
                [now, asset_id])

def _register_finish(rec: dict, name: str, kind: str, source: str,
                     deduped: bool, sha: str, size: int, mime: str,
                     tags_str: str, url: str) -> tuple[bool, str, dict]:
    """Shared tail of both register branches; payloads carry ids/booleans only."""
    STATS["deduped" if deduped else "registered"] += 1
    TARELGO.audit("asset.registered", asset_id=rec["id"], name=name, kind=kind,
                  source=source, size=size, sha256=sha, deduped=deduped,
                  mime=mime, tags=tags_str, url=_clip(url, 300))
    TARELGO.emit("registered", {"asset_id": rec["id"], "name": name,
                                "kind": kind, "source": source, "size": size,
                                "deduped": deduped, "verified": source != "url_ref",
                                "sha256": sha[:16],
                                "tags": [t for t in tags_str.split(",") if t]})
    if source == "url_ref":
        msg = (f"{'deduped onto existing pointer' if deduped else 'registered'} "
               f"pointer {rec['id']} '{name}' -> {_clip(url, 80)} (unverified: "
               "no network permission, hash empty — this record can NOT be "
               "signed; the connector fetches the URL itself)")
    else:
        msg = (f"{'deduped onto existing asset' if deduped else 'registered'} "
               f"{rec['id'][:12]}... '{name}' ({kind}/{mime}, {size} bytes, "
               f"use_count={rec['use_count']}) — sign it with mh_sign")
    return True, msg, _record_public(rec)

# --- registration (the honest modes) ----------------------------------------
def _register_impl(params: dict) -> tuple[bool, str, dict]:
    """The real mh_register: validate, take bytes (or a pointer), content-address,
    dedupe, audit, emit. Returns (ok, message, vars)."""
    name = _clip(params.get("name"), NAME_CAP).strip()
    if not name:
        return _refuse("MH_NAME_REQUIRED", "give the asset a name — it becomes "
                       "the serve filename and the lookup key")
    kind = str(params.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return _refuse("MH_BAD_KIND", f"kind must be one of "
                       f"{', '.join(KINDS)} (got '{_clip(kind, 20)}')")
    source = str(params.get("source") or "").strip().lower()
    if source not in SOURCES:
        return _refuse("MH_BAD_SOURCE", f"source must be one of "
                       f"{', '.join(SOURCES)} (got '{_clip(source, 20)}')")
    mime = str(params.get("mime") or "").strip().lower()
    if mime and (len(mime) > MIME_CAP or not MIME_RE.match(mime)):
        return _refuse("MH_BAD_MIME", f"'{_clip(mime, 60)}' is not a sane "
                       "type/subtype media type")
    tags, err = _normalize_tags(params.get("tags"))
    if err:
        return _refuse("MH_BAD_TAG", err)
    tags_str = ",".join(tags)
    now = _now()
    cap_bytes = TARELGO.cfg_int("mh_max_store_mb", STORE_CAP_DEFAULT_MB,
                                1, 1024 * 16) * 1024 * 1024

    data, url, ext, size = b"", "", "", 0
    if source == "path":
        data, err = _read_source_file(params.get("path"))
        if err:
            return _refuse("MH_PATH_REFUSED", err)
        if not data:
            return _refuse("MH_EMPTY_FILE", "the source file is empty — nothing to serve")
        if len(data) > B64_MAX_BYTES:
            return _refuse("MH_FILE_TOO_LARGE", f"{len(data)} bytes > the "
                           f"{B64_MAX_BYTES // (1024 * 1024)} MB inline cap "
                           "— single assets stay inside the 8 MB ceiling")
        ext = _ext_from_name(params.get("path"))
        size = len(data)
    elif source == "base64":
        raw_b64 = str(params.get("b64") or "").strip()
        if not raw_b64:
            return _refuse("MH_B64_REQUIRED", "source=base64 needs b64='<base64 bytes>'")
        if raw_b64.startswith("data:"):
            # tolerate data URLs: strip the header, adopt its mime if sane
            head, _, raw_b64 = raw_b64.partition(",")
            if not mime:
                mime = head[5:].split(";", 1)[0].strip().lower()
            if mime and not MIME_RE.match(mime):
                mime = ""
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception:  # noqa: BLE001 — bad padding/charset is a refusal
            return _refuse("MH_B64_INVALID", "b64 is not valid base64 — send "
                           "raw standard base64, no whitespace blobs")
        if not data:
            return _refuse("MH_EMPTY_FILE", "the decoded bytes are empty")
        if len(data) > B64_MAX_BYTES:
            return _refuse("MH_B64_TOO_LARGE", f"decoded {len(data)} bytes > "
                           f"the {B64_MAX_BYTES // (1024 * 1024)} MB inline cap")
        size = len(data)
    else:  # url_ref — pointer only, no fetch, no network, no vouching
        url = str(params.get("url") or "").strip()
        if not url:
            return _refuse("MH_URL_REQUIRED", "source=url_ref needs url='<public media URL>'")
        if len(url) > 2048 or not url.lower().startswith(("http://", "https://")):
            return _refuse("MH_URL_INVALID", "url must be an http(s) URL, max "
                           "2048 chars — stored verbatim, never fetched (no "
                           "network permission), verified=false")

    with _lock:
        if source == "url_ref":
            return _register_urlref(name, kind, mime, ext, tags_str, url, now)
        return _register_bytes(name, kind, mime, ext, tags_str, data, size,
                               source, cap_bytes, now)

def _register_bytes(name, kind, mime, ext, tags_str, data, size, source,
                    cap_bytes, now) -> tuple[bool, str, dict]:
    """The path/base64 branch: sniff, content-address, cap-check, dedupe."""
    sn_ext, sn_mime = _sniff(data)
    ext = ext or sn_ext or _ext_from_mime(mime) or "bin"
    mime = mime or sn_mime or DEFAULT_MIME
    store = _store_bytes()                     # measured BEFORE the new blob lands
    sha, existed = _write_blob(data, ext)
    if not existed and store + size > cap_bytes:
        # the blob file landed already — remove it and refuse cleanly
        try:
            os.remove(_blob_path(sha, ext))
        except OSError:  # noqa: BLE001 — gc will catch strays
            pass
        return _refuse("MH_STORE_CAP_EXCEEDED",
                       f"store is at {store} bytes and this asset needs "
                       f"{size} more — over the mh_max_store_mb cap "
                       f"({cap_bytes // (1024 * 1024)} MB); run mh_gc or raise the cap")
    with closing(_db()) as con, con:
        row = con.execute("SELECT * FROM assets WHERE id=?", [sha]).fetchone()
        if row is not None:
            _bump_use(con, sha, now)           # same hash -> same record
        else:
            _insert_asset(con, sha, name, kind, mime, sha, ext, size,
                          _serve_filename(name, ext), source, "", "", 1,
                          tags_str, now)
        rec = dict(con.execute("SELECT * FROM assets WHERE id=?", [sha]).fetchone())
    return _register_finish(rec, name, kind, source, row is not None, sha,
                            size, mime, tags_str, "")

def _register_urlref(name, kind, mime, ext, tags_str, url, now
                     ) -> tuple[bool, str, dict]:
    """The url_ref branch: verbatim pointer, empty hash, verified=false. A
    fingerprint of the URL powers dedupe — it is NOT a content hash."""
    fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()
    with closing(_db()) as con, con:
        sel = ("SELECT * FROM assets WHERE url_fingerprint=? AND "
               "source='url_ref'")
        row = con.execute(sel, [fingerprint]).fetchone()
        if row is not None:
            _bump_use(con, row["id"], now)
        else:
            asset_id = "ref" + hashlib.sha256(
                (url + str(now)).encode("utf-8")).hexdigest()[:24]
            _insert_asset(con, asset_id, name, kind, mime, "", ext, 0,
                          _serve_filename(name, _ext_from_name(url)),
                          "url_ref", url, fingerprint, 0, tags_str, now)
        rec = dict(con.execute(sel, [fingerprint]).fetchone())
    return _register_finish(rec, name, kind, "url_ref", row is not None, "",
                            0, mime, tags_str, url)

# --- signing -----------------------------------------------------------------
def _find_asset(con, params: dict) -> tuple[dict | None, str]:
    """Locate one asset by asset_id or name; a name collision picks the most
    recently used row — and says so honestly in the returned note."""
    asset_id = str(params.get("asset_id") or "").strip().lower()
    name = str(params.get("name") or "").strip()
    if not asset_id and not name:
        return None, "give asset_id='<hex>' or name='<registered name>'"
    if asset_id:
        if not (ASSET_ID_HEX_RE.match(asset_id) or ASSET_ID_REF_RE.match(asset_id)):
            return None, (f"'{_clip(asset_id, 80)}' is not an asset_id — "
                          "mh_list / mh_get show the ids")
        row = con.execute("SELECT * FROM assets WHERE id=?", [asset_id]).fetchone()
        if row is None:
            return None, f"no asset '{_clip(asset_id, 24)}' — forgotten or gc-ed"
        return dict(row), ""
    rows = con.execute("SELECT * FROM assets WHERE name=? ORDER BY "
                       "last_used DESC, created_real DESC LIMIT 2", [name]).fetchall()
    if not rows:
        return None, f"no asset named '{_clip(name, 60)}' — mh_list to see names"
    if len(rows) > 1:
        return dict(rows[0]), (f"several assets share the name "
                               f"'{_clip(name, 40)}' — using the most recent "
                               f"({rows[0]['id'][:12]}...); pass asset_id to be exact")
    return dict(rows[0]), ""

def _sign_impl(params: dict) -> tuple[bool, str, dict]:
    """The real mh_sign: fail-closed on missing secret/base, refuses pointer-only
    records, mints the expiring token, audits the mint. URL shape frozen by the
    spec: {mh_public_base}/{asset_id}/{token}/{exp}/{filename}."""
    secret = TARELGO.secret("mh_serve_secret")
    if not secret:
        return _refuse("MH_SIGN_NO_SECRET", "no mh_serve_secret configured — "
                       "set the plugin secret to the SAME value serve.py gets "
                       "via TARELGO_MH_SECRET; refusing to sign (fail-closed)")
    public_base = TARELGO.cfg("mh_public_base", "")
    if not public_base:
        return _refuse("MH_NO_PUBLIC_BASE", "mh_public_base is empty — set it "
                       "to the public prefix nginx maps to serve.py (e.g. "
                       "https://<your-host>/media); a signed URL without a "
                       "reachable base is a broken promise")
    try:
        ttl = int(float(params.get("ttl_minutes") or
                        TARELGO.cfg_int("mh_sign_ttl_default_minutes",
                                        TTL_DEFAULT_MIN, TTL_MIN, TTL_MAX)))
    except (TypeError, ValueError):
        return _refuse("MH_BAD_TTL", "ttl_minutes must be a number of minutes")
    ttl = max(TTL_MIN, min(TTL_MAX, ttl))
    with closing(_db()) as con:
        row, err = _find_asset(con, params)
    if row is None:
        return _refuse("MH_ASSET_NOT_FOUND", err)
    if not row.get("sha256"):
        return _refuse("MH_URL_REF_NOT_SERVABLE", f"'{row.get('name')}' is a "
                       "url_ref pointer (no local bytes) — it cannot be "
                       "signed; the connector fetches its URL directly, or "
                       "register the content as path/base64 to get servable bytes")
    if not os.path.exists(_blob_path(row["sha256"], row["ext"])):
        return _refuse("MH_BLOB_MISSING", f"the blob for {row['id'][:12]}... is "
                       "gone from the store (gc or manual deletion) — register "
                       "the content again")
    exp = int(_now()) + ttl * 60
    token = _sign_token(secret, row["id"], exp)
    url = f"{public_base.rstrip('/')}/{row['id']}/{token}/{exp}/{row['filename']}"
    with closing(_db()) as con, con:
        con.execute("UPDATE assets SET last_signed=?, last_sign_ttl_min=?, "
                    "last_used=? WHERE id=?", [_now(), ttl, _now(), row["id"]])
    STATS["signed"] += 1
    # The audit line carries ids and exp only — the secret and the live
    # token never land in any journal, log or event payload.
    TARELGO.audit("asset.signed", asset_id=row["id"], name=row.get("name"),
                  ttl_minutes=ttl, exp=exp, expires_at=_iso(exp))
    msg = (f"signed URL ready for '{row.get('name')}' — valid {ttl} min, "
           f"expires {_iso(exp)}; pass {mh_url_hint(url)} as image_url / "
           "media_url to the connector")
    out = _record_public(row)
    out.update({"url": url, "token": token, "exp": exp,
                "expires_at": _iso(exp), "ttl_minutes": ttl})
    return True, msg + (f" [{err}]" if err else ""), out

# --- GC: old unreferenced blobs out, cap enforced, everything audited --------
def _referenced_by_live_url(row: dict, now: float) -> bool:
    """A signed URL is 'live' while exp > now; we store the mint time and the
    TTL, so liveness is arithmetic — no token registry needed."""
    last = float(row.get("last_signed") or 0)
    return last > 0 and now < last + int(row.get("last_sign_ttl_min") or 0) * 60

def _gc_eligible(row: dict, now: float, horizon: float) -> bool:
    """Unreferenced by any live signed URL AND older than the horizon."""
    if _referenced_by_live_url(row, now):
        return False
    anchor = max(float(row.get("last_used") or 0), float(row.get("created_real") or 0))
    return now - anchor > horizon

def _delete_asset(con, row: dict) -> int:
    """Remove the record and its blob (if any). Returns freed bytes."""
    freed = 0
    if row.get("sha256"):
        path = _blob_path(row["sha256"], row.get("ext") or "bin")
        try:
            freed = os.path.getsize(path)
            os.remove(path)
        except OSError:  # noqa: BLE001 — already gone is fine
            freed = 0
    con.execute("DELETE FROM assets WHERE id=?", [row["id"]])
    return freed

def _gc_impl() -> tuple[bool, str, dict]:
    """mh_gc: two sweeps, both audited. 1) age sweep — content blobs no live
    signed URL references and older than mh_gc_days (from last use) go away,
    record + file. 2) cap sweep — while the store is over mh_max_store_mb, the
    oldest unreferenced blob goes, regardless of age. Referenced assets are
    never touched: a live signed URL is a promise. url_ref pointers have no
    blobs — they survive both sweeps."""
    now = _now()
    gc_days = TARELGO.cfg_int("mh_gc_days", GC_DAYS_DEFAULT, 1, 3650)
    cap_mb = TARELGO.cfg_int("mh_max_store_mb", STORE_CAP_DEFAULT_MB, 1, 1024 * 16)
    horizon, cap_bytes = gc_days * 86400, cap_mb * 1024 * 1024
    aged, cap_removed, freed_bytes, cap_stopped = [], [], 0, False
    with closing(_db()) as con, con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM assets WHERE sha256 != '' ORDER BY last_used ASC").fetchall()]
        for row in rows:                       # sweep 1: the age horizon
            if _gc_eligible(row, now, horizon):
                freed = _delete_asset(con, row)
                freed_bytes += freed
                aged.append({"asset_id": row["id"], "name": row.get("name"),
                             "freed_bytes": freed})
        while _store_bytes() > cap_bytes:      # sweep 2: the store cap
            row = con.execute("SELECT * FROM assets WHERE sha256 != '' "
                              "ORDER BY last_used ASC LIMIT 1").fetchone()
            if row is None:
                break
            row = dict(row)
            if _referenced_by_live_url(row, now):
                cap_stopped = True             # only live promises remain
                break
            freed = _delete_asset(con, row)
            freed_bytes += freed
            cap_removed.append({"asset_id": row["id"], "name": row.get("name"),
                                "freed_bytes": freed})
    STATS["gc_runs"] += 1
    STATS["gc_blobs"] += len(aged) + len(cap_removed)
    store_now = _store_bytes()
    TARELGO.audit("gc.run", gc_days=gc_days, cap_mb=cap_mb,
                  aged_removed=len(aged), cap_removed=len(cap_removed),
                  freed_bytes=freed_bytes, store_bytes=store_now)
    TARELGO.emit("gc", {"aged_removed": len(aged), "cap_removed": len(cap_removed),
                        "freed_bytes": freed_bytes, "store_bytes": store_now,
                        "cap_mb": cap_mb})
    msg = (f"gc done: removed {len(aged) + len(cap_removed)} blob(s) "
           f"({len(aged)} aged > {gc_days}d, {len(cap_removed)} for the "
           f"{cap_mb} MB cap), freed {freed_bytes} bytes, store now {store_now} bytes"
           + (" — stopped at referenced blobs" if cap_stopped else ""))
    summary = {"aged_removed": aged, "cap_removed": cap_removed,
               "cap_stopped_referenced": cap_stopped,
               "freed_bytes": freed_bytes, "store_bytes": store_now,
               "gc_days": gc_days, "cap_mb": cap_mb}
    return True, msg, summary

# --- read paths: list / get / tag / forget / stats ---------------------------
def _list_impl(params: dict) -> tuple[bool, str, list]:
    kind = str(params.get("kind") or "").strip().lower()
    if kind and kind not in KINDS:
        return False, f"kind must be one of: {', '.join(KINDS)}", []
    tag = str(params.get("tag") or "").strip().lower()
    try:
        limit = max(1, min(LIST_LIMIT_MAX, int(params.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    q = "SELECT * FROM assets"
    conds, args = [], []
    if kind:
        conds.append("kind=?")
        args.append(kind)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    # bounded window, tag filter in Python: LIKE treats '_' as a wildcard —
    # exact matching beats a SQL shortcut.
    q += " ORDER BY created_real DESC, id DESC LIMIT ?"
    args.append(LIST_LIMIT_MAX * 10)
    with closing(_db()) as con:
        rows = [dict(r) for r in con.execute(q, args).fetchall()]
    if tag:
        rows = [r for r in rows
                if tag in [t for t in str(r.get("tags") or "").split(",") if t]]
    return True, "", [_record_public(r) for r in rows[:limit]]

def _get_impl(params: dict) -> tuple[dict | None, str]:
    with closing(_db()) as con:
        row, err = _find_asset(con, params)
    return (None, err) if row is None else (_record_public(row), err)

def _tag_impl(params: dict) -> tuple[bool, str, dict]:
    add, err = _normalize_tags(params.get("add"))
    if err:
        return False, f"MH_BAD_TAG: {err}", {}
    remove, err = _normalize_tags(params.get("remove"))
    if err:
        return False, f"MH_BAD_TAG: {err}", {}
    if not add and not remove:
        return False, "MH_TAG_EMPTY: give add='<tags>' and/or remove='<tags>'", {}
    with closing(_db()) as con, con:
        row, err = _find_asset(con, params)
        if row is None:
            return False, f"MH_ASSET_NOT_FOUND: {err}", {}
        after = [t for t in [x for x in str(row.get("tags") or "").split(",") if x]
                 if t not in remove]
        for t in add:
            if t not in after:
                after.append(t)
        if len(after) > TAGS_MAX:
            return False, (f"MH_BAD_TAG: too many tags after the update "
                           f"({len(after)} > {TAGS_MAX})"), {}
        con.execute("UPDATE assets SET tags=?, last_used=? WHERE id=?",
                    [",".join(after), _now(), row["id"]])
    STATS["tag_updates"] += 1
    TARELGO.audit("asset.tagged", asset_id=row["id"], added=add, removed=remove,
                  tags=",".join(after))
    return True, (f"tags for '{row.get('name')}' ({row['id'][:12]}...): "
                  f"{', '.join(after) or '(none)'}"), {"asset_id": row["id"], "tags": after}

def _forget_impl(params: dict) -> tuple[bool, str, dict]:
    with _lock, closing(_db()) as con, con:
        row, err = _find_asset(con, params)
        if row is None:
            return False, err, {}
        freed = _delete_asset(con, row)
    had_blob = bool(row.get("sha256"))
    STATS["forgotten"] += 1
    TARELGO.audit("asset.forgotten", asset_id=row["id"], name=row.get("name"),
                  had_blob=had_blob, freed_bytes=freed, use_count=row.get("use_count"))
    TARELGO.emit("forgotten", {"asset_id": row["id"], "name": row.get("name"),
                               "had_blob": had_blob})
    note = "" if int(row.get("use_count") or 1) <= 1 else (
        f" — {row['use_count']} registrations pointed at this record; all of them "
        "are now forgotten (dedupe made them one record)")
    msg = (f"forgotten '{row.get('name')}' ({row['id'][:12]}...)"
           f"{' — blob removed' if had_blob else ''} ({freed} bytes freed); "
           "existing signed URLs die with it (serve.py answers 404)" + note)
    return True, msg, {"asset_id": row["id"], "had_blob": had_blob,
                       "freed_bytes": freed}

def _stats_impl() -> dict:
    now = _now()
    gc_days = TARELGO.cfg_int("mh_gc_days", GC_DAYS_DEFAULT, 1, 3650)
    cap_mb = TARELGO.cfg_int("mh_max_store_mb", STORE_CAP_DEFAULT_MB, 1, 1024 * 16)
    horizon = gc_days * 86400
    with closing(_db()) as con:
        by_kind = {k: con.execute("SELECT COUNT(*) c FROM assets WHERE kind=?",
                                  [k]).fetchone()["c"] for k in KINDS}
        total = con.execute("SELECT COUNT(*) c FROM assets").fetchone()["c"]
        url_refs = con.execute("SELECT COUNT(*) c FROM assets WHERE "
                               "source='url_ref'").fetchone()["c"]
        live_n = sum(1 for r in con.execute(
            "SELECT * FROM assets WHERE last_signed>0").fetchall()
            if _referenced_by_live_url(dict(r), now))
        eligible = sum(1 for r in con.execute(
            "SELECT * FROM assets WHERE sha256 != ''").fetchall()
            if _gc_eligible(dict(r), now, horizon))
        oldest = con.execute("SELECT MIN(created_real) o FROM assets").fetchone()["o"]
    store = _store_bytes()
    return {
        "assets_total": total, "by_kind": by_kind,
        "url_ref_pointers": url_refs, "content_backed": total - url_refs,
        "live_signed": live_n, "gc_eligible": eligible,
        "store_bytes": store, "store_cap_mb": cap_mb,
        "store_cap_bytes": cap_mb * 1024 * 1024,
        "store_free_bytes": max(0, cap_mb * 1024 * 1024 - store),
        "oldest_asset": _iso(oldest) if oldest else "",
        "gc_days": gc_days, "counters": dict(STATS), "stamp": TARELGO_MH_STAMP,
    }
# --- kernel hooks -------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    _init_db()
    _blobs_dir()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — store cap "
                    f"{TARELGO.cfg_int('mh_max_store_mb', 512, 1, 16384)} MB, gc horizon "
                    f"{TARELGO.cfg_int('mh_gc_days', 30, 1, 3650)} days, default TTL "
                    f"{TARELGO.cfg_int('mh_sign_ttl_default_minutes', 60, 1, 10080)} min, "
                    f"public base '{TARELGO.cfg('mh_public_base') or '(unset — mh_sign refuses)'}'; "
                    "serve.py sidecar carries the secret, this plugin never logs it")

def on_unload(ctx) -> None:
    ctx.log("info", f"{TARELGO.log_tag} unloaded — the store keeps its state; "
                    "signed URLs already in the wild stay valid until their exp "
                    "(serve.py keeps verifying them)")

def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))

# --- actions -------------------------------------------------------------------
def _finish(ok: bool, msg: str, out, run_ctx: dict) -> tuple[bool, str]:
    """Store the action's output into the {mh} run vars (house rule 8)."""
    if ok and out is not None:
        try:
            run_ctx.setdefault("vars", {})["mh"] = out
        except Exception:  # noqa: BLE001
            pass
    return ok, msg

def action_mh_register(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_register`: {name, kind image|video|audio|doc, source path|base64|
    url_ref, path?/b64?/url?, mime?, tags?} — content-addressed store or an
    honest pointer."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, msg, out = _register_impl(params)
    return _finish(ok, msg, out, run_ctx)

def action_mh_sign(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_sign`: {asset_id or name, ttl_minutes?} — mint the expiring
    urlsafe HMAC-SHA256 token, put the public URL into {mh.url}; fail-closed
    on missing secret or public base."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, msg, out = _sign_impl(params)
    return _finish(ok, msg, out, run_ctx)

def action_mh_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_list`: {kind?, tag?, limit?} — asset records into {mh.assets}
    (newest first, no tokens, no secret material)."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, err, rows = _list_impl(params)
    if not ok:
        return False, err
    _finish(True, "", {"assets": rows}, run_ctx)
    if not rows:
        return True, "no assets match (register one with mh_register)"
    lines = [f"{r['asset_id'][:12]}... {r['kind']:<5} {r['size']:>9} B  "
             f"{r['name']} [{r['source']}]"
             f"{' tags=' + ','.join(r['tags']) if r['tags'] else ''}"
             + (" [pointer]" if r["source"] == "url_ref" else "") for r in rows]
    return True, f"{len(rows)} asset(s):\n" + "\n".join(lines)

def action_mh_get(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_get`: {asset_id or name} — one record into {mh.asset}."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    rec, err = _get_impl(params)
    if rec is None:
        return False, f"MH_ASSET_NOT_FOUND: {err}"
    _finish(True, "", {"asset": rec}, run_ctx)
    text = (f"{rec['name']} [{rec['asset_id'][:12]}...] {rec['kind']} "
            f"{rec['size']} B sha256={rec['sha256'][:16]}... "
            f"source={rec['source']} use_count={rec['use_count']} "
            f"tags={','.join(rec['tags']) or '-'}")
    return True, text + (f" ({err})" if err else "")

def action_mh_tag(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_tag`: {asset_id or name, add?, remove?} — update the tag set used
    by mh_list filters."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, msg, out = _tag_impl(params)
    return _finish(ok, msg, out, run_ctx)

def action_mh_forget(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_forget`: {asset_id or name} — remove the record AND its blob;
    signed URLs in the wild start answering 404 immediately."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, msg, out = _forget_impl(params)
    return _finish(ok, msg, out, run_ctx)

def action_mh_gc(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_gc` (params ignored, kept for tree symmetry): age sweep + cap
    sweep, oldest first, always audited. Summary into {mh.gc}."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    ok, msg, out = _gc_impl()
    return _finish(ok, msg, {"gc": out} if ok else out, run_ctx)

def action_mh_stats(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`mh_stats`: store counters, cap state, gc horizon into {mh.stats};
    numbers and booleans only — no secret material."""
    if TARELGO.ctx is None:
        return False, "plugin context is not initialized"
    stats = _stats_impl()
    _finish(True, "", {"stats": stats}, run_ctx)
    return True, (f"assets {stats['assets_total']} ({stats['content_backed']} "
                  f"content-backed, {stats['url_ref_pointers']} pointers), "
                  f"live signed {stats['live_signed']}, gc-eligible "
                  f"{stats['gc_eligible']}, store {stats['store_bytes']}/"
                  f"{stats['store_cap_bytes']} bytes (cap "
                  f"{stats['store_cap_mb']} MB), gc horizon {stats['gc_days']} days")
