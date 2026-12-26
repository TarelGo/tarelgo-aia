#!/usr/bin/env python3
# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tunnel-keeper (official TarelGo Development pack).

SSH port forwarding supervisor: the DOMAIN-FREE way to reach admin panels
that live on plain ports. Nest 1.1 already ships "port mode" (per-instance
admin panels on ports 8001-8099 of one local IP, explicitly designed for
`ssh -L 8001:127.0.0.1:8001 user@vps`); Tunnel Keeper turns that manual
command into a managed, journaled, self-healing setting.

One owner, one deck:
  - A supervisor daemon thread inside the kernel process is the ONLY
    owner of ssh children. Trees (tunnel_up/tunnel_down/...) and the
    sidecar panel (tunnel_board.py, a separate process) never spawn
    anything: they either call in-process helpers (trees, same process)
    or write rows into the `ops` queue of the shared SQLite deck in the
    fs jail (panel, separate process) and the supervisor drains them.
  - Every value that reaches an ssh argv passes a strict fullmatch gate
    (`_gate_host/_gate_port/_gate_user/_gate_identity`) — the same argv
    barrier discipline Nest 1.1 applied to systemctl (the fix for the
    CodeQL `py/command-line-injection` finding). ssh itself is ALWAYS
    spawned as an argv LIST, never through a shell.
  - ssh runs with `-o BatchMode=yes -o ExitOnForwardFailure=yes`:
    key auth only (no password ever enters the deck), a failed local
    bind is a failed tunnel (not a half-up process), and a dropped
    connection exits instead of hanging.
  - "up" is verified, not assumed: ExitOnForwardFailure keeps the ssh
    process alive only while the forwards hold, `tunnel_check` makes a
    real TCP probe against the local end, and the supervisor reconciles
    desired state with reality every `check_interval_sec`.

Lifecycle model (kept deliberately simple and predictable):
  - `auto_up` tunnel: the supervisor keeps it up; after a crash it
    restarts with a fixed backoff up to `max_restarts`, then marks it
    `failed` and waits for a human (silence never heals a broken key).
  - manual `tunnel_up` starts it for THIS session (state row `up`); it
    comes back after an AIA restart only when `auto_up=1`
    (`tunnel_up {persist: true}` flips that flag too).
  - after a hard AIA death on Windows an ssh child can survive the
    parent: on start the keeper ADOPTS surviving children by pid from
    the state deck (terminated properly on tunnel_down) instead of
    double-spawning a second ssh over the same port.

The sidecar `tunnel_board.py` (same directory) serves the dark single
page panel on 127.0.0.1 with a token — the task-composer board pattern:
it reads/writes the SAME deck, imports THIS module for every contract
function (validators, argv builder, snapshot codec), and shows one-click
open links like http://127.0.0.1:8001/<panel-path>/ for Nest port mode.

Kernel-free: this module imports NOTHING from `aia` — the sidecar and
the standalone test battery load it directly. The kernel glue (CTX,
config, events, journaling) is layered on top by on_load().

Ships disabled (default_on: false). See README.md in this folder.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

PLUGIN_NAME = "tunnel-keeper"
PLUGIN_VERSION = "1.0.0"
DECK_NAME = "tunnels.db"

CTX = None  # kernel PluginContext once on_load() ran (None = standalone)

# --------------------------------------------------------------------------
# Config defaults — the manifest repeats them; the sidecar (kernel-free)
# and the tests reuse THIS table as the single source of truth.
# --------------------------------------------------------------------------
CFG_DEFAULTS = {
    "ssh_binary": "",
    "supervisor_enabled": "1",
    "check_interval_sec": "15",
    "ops_poll_sec": "1.0",
    "bind_local": "127.0.0.1",
    "allow_remote_any": "0",
    "max_tunnels": "20",
    "max_mappings": "10",
    "restart_backoff_sec": "30",
    "max_restarts": "3",
}

WINDOWS = (os.name == "nt")

# --------------------------------------------------------------------------
# argv gates — the taint barrier CodeQL recognizes (nest 1.1 discipline).
# Every value that reaches an ssh argv MUST come back from one of these
# gates; the final composed target string is gated again before spawn.
# --------------------------------------------------------------------------
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?")
USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
OPENPATH_RE = re.compile(r"/[A-Za-z0-9/_.-]{0,120}")
TARGET_RE = re.compile(r"[A-Za-z0-9._@:-]+")   # the composed user@host barrier
FORWARD_RE = re.compile(
    r"[0-9A-Za-z._:-]+:[0-9]+:[0-9A-Za-z._:-]+:[0-9]+")  # the -L barrier

HOSTNAME_MAX = 255


class GateError(ValueError):
    """A value was refused by an argv gate (never reaches any argv)."""


def _gate_host(value, allow_loopback_only=False) -> str:
    """ssh host: DNS name, IPv4 or bare IPv6 — strict charset, no spaces,
    no metacharacters, no option-looking leading dash."""
    v = str(value or "").strip()
    if not v:
        raise GateError("host is required")
    if v.startswith("-"):
        raise GateError("host may not start with '-'")
    if ":" in v:  # bare IPv6
        try:
            socket.inet_pton(socket.AF_INET6, v)
        except OSError:
            raise GateError(f"host: not a valid IPv6 literal: {v!r}") from None
        return v
    if len(v) > HOSTNAME_MAX or not HOST_RE.fullmatch(v):
        raise GateError(f"host rejected by the argv gate: {v!r}")
    if allow_loopback_only and v not in ("127.0.0.1", "localhost", "::1"):
        raise GateError(
            f"remote host {v!r} refused: allow_remote_any=0 permits only "
            "127.0.0.1/localhost/::1 (loopback of the remote ssh server)")
    return v


def _gate_port(value, lo: int = 1, hi: int = 65535) -> int:
    """TCP port: strict digits, range-checked."""
    v = str(value or "").strip()
    if not v.isdigit():
        raise GateError(f"port rejected by the argv gate: {value!r}")
    p = int(v)
    if not (lo <= p <= hi):
        raise GateError(f"port {p} out of range {lo}..{hi}")
    return p


def _gate_user(value) -> str:
    """ssh user: optional, strict charset (no spaces, no options)."""
    v = str(value or "").strip()
    if not v:
        return ""
    if not USER_RE.fullmatch(v):
        raise GateError(f"user rejected by the argv gate: {v!r}")
    return v


def _gate_identity(value) -> str:
    """Path to an ssh key file: used ONLY as an argv element, so spaces are
    fine; control characters are refused. Existence is checked at spawn."""
    v = str(value or "").strip()
    if not v:
        return ""
    if len(v) > 500 or any(c in v for c in "\r\n\x00"):
        raise GateError(f"identity path rejected by the argv gate: {v!r}")
    return v


def _gate_bind(value) -> str:
    """Local bind address of the tunnel end: an IP literal (or 'localhost')."""
    v = str(value or "").strip() or "127.0.0.1"
    if v == "localhost":
        return "127.0.0.1"
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(fam, v)
            return v
        except OSError:
            continue
    raise GateError(f"bind address rejected: {v!r} is not an IP literal")


def _gate_openpath(value) -> str:
    """Optional URL path appended to an open link (/panel-path/ style)."""
    v = str(value or "").strip()
    if not v:
        return ""
    if not OPENPATH_RE.fullmatch(v):
        raise GateError(f"open_path rejected by the argv gate: {v!r}")
    return v


def _gate_name(value) -> str:
    v = str(value or "").strip().lower()
    if not NAME_RE.fullmatch(v):
        raise GateError(
            "tunnel name rejected: 1-40 chars of a-z0-9 and '-' "
            f"(got {value!r})")
    return v


def _gate_note(value) -> str:
    v = str(value or "").strip()
    if len(v) > 300:
        raise GateError("note too long (max 300 chars)")
    return "".join(ch for ch in v if ch >= " " and ch != "\x7f")


def _gate_label(value) -> str:
    v = str(value or "").strip()
    if len(v) > 120:
        raise GateError("label too long (max 120 chars)")
    return "".join(ch for ch in v if ch >= " " and ch != "\x7f")


# --------------------------------------------------------------------------
# Deck (SQLite in the fs jail) — the one shared state of everything.
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS tunnels (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,
  ssh_host TEXT NOT NULL,
  ssh_port INTEGER NOT NULL DEFAULT 22,
  ssh_user TEXT NOT NULL DEFAULT '',
  identity_path TEXT NOT NULL DEFAULT '',
  auto_up INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mappings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tunnel_id INTEGER NOT NULL REFERENCES tunnels(id) ON DELETE CASCADE,
  local_port INTEGER NOT NULL,
  remote_host TEXT NOT NULL DEFAULT '127.0.0.1',
  remote_port INTEGER NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  open_path TEXT NOT NULL DEFAULT '',
  UNIQUE(tunnel_id, local_port)
);
CREATE TABLE IF NOT EXISTS ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op TEXT NOT NULL,
  tunnel_id INTEGER,
  actor TEXT NOT NULL DEFAULT 'panel',
  status TEXT NOT NULL DEFAULT 'pending',
  detail TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE TABLE IF NOT EXISTS state (
  tunnel_id INTEGER PRIMARY KEY REFERENCES tunnels(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'stopped',
  pid INTEGER,
  since TEXT,
  retry_at REAL,
  last_error TEXT NOT NULL DEFAULT '',
  last_check TEXT,
  restarts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS journal (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  tunnel_id INTEGER,
  op TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def deck_connect(data_dir=None, ctx=None) -> sqlite3.Connection:
    """Open (and create) the deck. `data_dir` wins over ctx (the sidecar
    passes the panel data dir explicitly; tests pass tempdirs)."""
    if data_dir:
        base = os.path.abspath(str(data_dir))
    else:
        c = ctx or CTX
        if c is not None and hasattr(c, "data_path"):
            base = str(c.data_path(""))
        else:
            base = os.environ.get("TUNNEL_KEEPER_DATA_DIR") or \
                os.path.join("data", "plugins", PLUGIN_NAME)
    os.makedirs(base, exist_ok=True)
    conn = sqlite3.connect(os.path.join(base, DECK_NAME), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def _journal(conn, tunnel_id, op, actor, detail="") -> None:
    """Flat, grep-first journal line: `ts tunnel op actor detail`."""
    try:
        conn.execute(
            "INSERT INTO journal (ts, tunnel_id, op, actor, detail) "
            "VALUES (?,?,?,?,?)",
            (_now(), tunnel_id, op, actor, str(detail)[:300]))
        conn.commit()
    except sqlite3.Error:
        pass  # the journal never breaks a tunnel operation


def _log(level: str, message: str) -> None:
    if CTX is not None:
        try:
            CTX.log(level, message)
            return
        except Exception:
            pass
    print(f"{_now()} {level.upper()} [{PLUGIN_NAME}] {message}", flush=True)


def _event(name: str, data: dict) -> None:
    if CTX is not None:
        try:
            CTX.event_emit(name, data)
        except Exception:
            pass  # events are best-effort, never load-bearing


def _deny(conn, actor, reason, tunnel_id=None) -> None:
    _journal(conn, tunnel_id, "denied", actor, reason)
    _event("custom.tunnel.denied",
           {"actor": actor, "reason": reason[:200], "tunnel_id": tunnel_id})


# --------------------------------------------------------------------------
# Config access (kernel config with manifest defaults; standalone fallback).
# --------------------------------------------------------------------------
def _cfg(key: str) -> str:
    raw = ""
    if CTX is not None:
        try:
            raw = str(CTX.config(key) or "")
        except Exception:
            raw = ""
    if not raw:
        try:
            raw = str(os.environ.get(f"TUNNEL_KEEPER_{key.upper()}", "")) \
                or CFG_DEFAULTS.get(key, "")
        except Exception:
            raw = CFG_DEFAULTS.get(key, "")
    return raw.strip() or CFG_DEFAULTS.get(key, "")


def _cfg_int(key: str, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(float(_cfg(key)))))
    except (ValueError, TypeError):
        return max(lo, min(hi, int(float(CFG_DEFAULTS.get(key, lo)))))


def _cfg_float(key: str, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(_cfg(key))))
    except (ValueError, TypeError):
        return max(lo, min(hi, float(CFG_DEFAULTS.get(key, lo))))


def resolve_ssh_binary() -> str:
    """The ssh binary: config override, else shutil.which, else the
    standard Windows 10 OpenSSH install dir (built into Win10 1809+)."""
    custom = _cfg("ssh_binary")
    if custom:
        if os.path.isfile(custom) or shutil.which(custom):
            return custom
        raise GateError(f"ssh_binary '{custom}' not found on this machine")
    found = shutil.which("ssh")
    if found:
        return found
    for cand in (r"C:\Windows\System32\OpenSSH\ssh.exe",
                 r"C:\Program Files\OpenSSH\ssh.exe"):
        if os.path.isfile(cand):
            return cand
    raise GateError(
        "no ssh binary found (set config ssh_binary; on Windows 10 the "
        "built-in OpenSSH client is C:\\Windows\\System32\\OpenSSH\\ssh.exe)")


# --------------------------------------------------------------------------
# Validation + persistence of tunnel specs (pure layer, no CTX needed).
# --------------------------------------------------------------------------
def _parse_mappings(raw, max_mappings: int, allow_remote_any: bool):
    """Validate a mappings list [{local_port, remote_host, remote_port,
    label, open_path}] -> normalized dicts. Raises GateError on any bad
    value (nothing is written on a refused spec)."""
    if raw in (None, "", []):
        raise GateError("a tunnel needs at least one port mapping")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise GateError("mappings: not valid JSON") from None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise GateError("mappings must be a list")
    if len(raw) > max_mappings:
        raise GateError(f"too many mappings ({len(raw)} > cap {max_mappings})")
    out = []
    for i, m in enumerate(raw):
        if not isinstance(m, dict):
            raise GateError(f"mapping #{i + 1}: must be an object")
        out.append({
            "local_port": _gate_port(m.get("local_port"), 1024, 65535),
            "remote_host": _gate_host(m.get("remote_host") or "127.0.0.1",
                                      allow_loopback_only=not allow_remote_any),
            "remote_port": _gate_port(m.get("remote_port")),
            "label": _gate_label(m.get("label")),
            "open_path": _gate_openpath(m.get("open_path")),
        })
    ports = [m["local_port"] for m in out]
    if len(set(ports)) != len(ports):
        raise GateError("duplicate local_port inside one tunnel")
    return out


def _tunnel_row(conn, tid) -> "sqlite3.Row | None":
    return conn.execute(
        "SELECT * FROM tunnels WHERE id=? OR name=?", (tid, tid)).fetchone()


def _mappings_of(conn, tunnel_id) -> list:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM mappings WHERE tunnel_id=? ORDER BY local_port",
        (tunnel_id,)).fetchall()]


def _local_port_taken(conn, local_port, exclude_tunnel=None) -> bool:
    q = ("SELECT 1 FROM mappings m JOIN tunnels t ON t.id=m.tunnel_id "
         "WHERE m.local_port=?")
    args = [local_port]
    if exclude_tunnel is not None:
        q += " AND t.id<>?"
        args.append(exclude_tunnel)
    return conn.execute(q, args).fetchone() is not None


def add_tunnel(conn, spec: dict, *, actor="trail", max_tunnels=20,
               max_mappings=10, allow_remote_any=False):
    """Validate + insert one tunnel. Returns (ok, detail, id)."""
    name = _gate_name(spec.get("name"))
    if conn.execute("SELECT 1 FROM tunnels WHERE name=?", (name,)).fetchone():
        _deny(conn, actor, f"tunnel name '{name}' already exists")
        return False, f"tunnel '{name}' already exists", None
    count = conn.execute("SELECT COUNT(*) c FROM tunnels").fetchone()["c"]
    if count >= max_tunnels:
        _deny(conn, actor, f"tunnel cap reached ({max_tunnels})")
        return False, f"tunnel cap reached ({max_tunnels})", None
    host = _gate_host(spec.get("ssh_host"))
    port = _gate_port(spec.get("ssh_port") or 22)
    user = _gate_user(spec.get("ssh_user"))
    identity = _gate_identity(spec.get("identity_path"))
    note = _gate_note(spec.get("note"))
    auto_up = 1 if str(spec.get("auto_up", "0")).lower() in ("1", "true", "yes") else 0
    enabled = 0 if str(spec.get("enabled", "1")).lower() in ("0", "false", "no") else 1
    maps = _parse_mappings(spec.get("mappings"), max_mappings, allow_remote_any)
    for m in maps:
        if _local_port_taken(conn, m["local_port"]):
            _deny(conn, actor,
                  f"local port {m['local_port']} is already mapped by "
                  "another tunnel")
            return False, (f"local port {m['local_port']} is already mapped "
                           "by another tunnel"), None
    ts = _now()
    cur = conn.execute(
        "INSERT INTO tunnels (name, ssh_host, ssh_port, ssh_user, "
        "identity_path, auto_up, enabled, note, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (name, host, port, user, identity, auto_up, enabled, note, ts, ts))
    tid = cur.lastrowid
    for m in maps:
        conn.execute(
            "INSERT INTO mappings (tunnel_id, local_port, remote_host, "
            "remote_port, label, open_path) VALUES (?,?,?,?,?,?)",
            (tid, m["local_port"], m["remote_host"], m["remote_port"],
             m["label"], m["open_path"]))
    conn.execute(
        "INSERT INTO state (tunnel_id, status) VALUES (?, 'stopped')", (tid,))
    conn.commit()
    _journal(conn, tid, "added", actor,
             f"{name} {user + '@' if user else ''}{host}:{port} "
             f"mappings={len(maps)} auto_up={auto_up}")
    return True, f"tunnel '{name}' added (id {tid}, {len(maps)} mappings)", tid


def edit_tunnel(conn, tid, spec: dict, *, actor="trail", max_mappings=10,
                allow_remote_any=False):
    """Partial edit of one tunnel; `mappings` replaces the whole list."""
    row = _tunnel_row(conn, tid)
    if row is None:
        return False, f"tunnel {tid!r} not found", None
    fields, args = [], []
    for key, gate in (("name", _gate_name), ("ssh_host", lambda v: _gate_host(v)),
                      ("ssh_user", _gate_user), ("identity_path", _gate_identity),
                      ("note", _gate_note)):
        if key in spec:
            fields.append(f"{key}=?")
            args.append(gate(spec.get(key)))
    if "ssh_port" in spec:
        fields.append("ssh_port=?")
        args.append(_gate_port(spec.get("ssh_port")))
    for key in ("auto_up", "enabled"):
        if key in spec:
            fields.append(f"{key}=?")
            args.append(1 if str(spec.get(key)).lower() in ("1", "true", "yes") else 0)
    if fields:
        if "name" in spec:
            dup = conn.execute("SELECT id FROM tunnels WHERE name=? AND id<>?",
                               (_gate_name(spec.get("name")), row["id"])).fetchone()
            if dup:
                _deny(conn, actor, "tunnel name already exists")
                return False, "tunnel name already exists", row["id"]
        conn.execute(f"UPDATE tunnels SET {', '.join(fields)}, "
                     f"updated_at=? WHERE id=?", (*args, _now(), row["id"]))
    if "mappings" in spec and spec.get("mappings") is not None:
        maps = _parse_mappings(spec.get("mappings"), max_mappings,
                               allow_remote_any)
        for m in maps:
            if _local_port_taken(conn, m["local_port"], exclude_tunnel=row["id"]):
                _deny(conn, actor,
                      f"local port {m['local_port']} already mapped elsewhere")
                return False, (f"local port {m['local_port']} is already "
                               "mapped by another tunnel"), row["id"]
        conn.execute("DELETE FROM mappings WHERE tunnel_id=?", (row["id"],))
        for m in maps:
            conn.execute(
                "INSERT INTO mappings (tunnel_id, local_port, remote_host, "
                "remote_port, label, open_path) VALUES (?,?,?,?,?,?)",
                (row["id"], m["local_port"], m["remote_host"],
                 m["remote_port"], m["label"], m["open_path"]))
    conn.commit()
    _journal(conn, row["id"], "edited", actor,
             "fields=" + ",".join(list(spec.keys()))[:200])
    return True, f"tunnel '{row['name']}' edited", row["id"]


def remove_tunnel(conn, tid, confirm, *, actor="trail"):
    """Delete one tunnel (double-confirm, like nexus_delete)."""
    if str(confirm or "").strip() != "DELETE":
        _deny(conn, actor, "remove refused: confirm='DELETE' required")
        return False, "refused: pass confirm='DELETE' to remove a tunnel", None
    row = _tunnel_row(conn, tid)
    if row is None:
        return False, f"tunnel {tid!r} not found", None
    conn.execute("DELETE FROM mappings WHERE tunnel_id=?", (row["id"],))
    conn.execute("DELETE FROM state WHERE tunnel_id=?", (row["id"],))
    conn.execute("DELETE FROM tunnels WHERE id=?", (row["id"],))
    conn.commit()
    _journal(conn, row["id"], "removed", actor, row["name"])
    return True, f"tunnel '{row['name']}' removed", row["id"]


# --------------------------------------------------------------------------
# The argv builder — the ONE place ssh command lines are born.
# --------------------------------------------------------------------------
SSH_BASE_OPTS = (
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=accept-new",
)


def build_ssh_argv(t, maps, bind_local, ssh_binary,
                   allow_remote_any=False) -> list:
    """The exact argv for one tunnel. Every component is gated BEFORE it
    lands here; the composed strings are gated again (the barrier). The
    allow_remote_any restriction is re-enforced at spawn time — a spec
    hand-edited behind the plugin's back cannot smuggle a foreign remote
    host into an argv."""
    t = dict(t)  # accept dict OR sqlite3.Row
    host = _gate_host(t["ssh_host"])
    user = _gate_user(t.get("ssh_user"))
    ssh_port = _gate_port(t.get("ssh_port") or 22)
    bind_local = _gate_bind(bind_local)
    target = f"{user}@{host}" if user else host
    if not TARGET_RE.fullmatch(target):
        raise GateError(f"composed target rejected by the argv barrier: {target!r}")
    argv = [ssh_binary, "-N", *SSH_BASE_OPTS, "-p", str(ssh_port)]
    identity = _gate_identity(t.get("identity_path"))
    if identity:
        argv += ["-i", identity]
    for m in maps:
        fwd = f"{bind_local}:{_gate_port(m['local_port'], 1024, 65535)}:" \
              f"{_gate_host(m['remote_host'], allow_loopback_only=not allow_remote_any)}:" \
              f"{_gate_port(m['remote_port'])}"
        if not FORWARD_RE.fullmatch(fwd):
            raise GateError(f"forward spec rejected by the argv barrier: {fwd!r}")
        argv += ["-L", fwd]
    argv.append(target)
    return argv


def command_line(t, maps, bind_local=None, ssh_binary=None,
                 allow_remote_any=False) -> str:
    """The copy-paste command for a human (phone, other machine)."""
    bind_local = bind_local or _cfg("bind_local")
    ssh_binary = ssh_binary or resolve_ssh_binary()
    argv = build_ssh_argv(t, maps, bind_local, ssh_binary,
                          allow_remote_any=allow_remote_any)
    if WINDOWS:
        return subprocess.list2cmdline(argv)
    import shlex
    return shlex.join(argv)


# --------------------------------------------------------------------------
# Process ownership — the supervisor is the ONLY spawner.
# --------------------------------------------------------------------------
_LOCK = threading.RLock()
_PROCS: dict = {}          # tunnel_id -> Popen | _AdoptedProc
_STDERR_READERS: dict = {}  # tunnel_id -> Thread
_THREAD = None             # the supervisor thread
_STOP = threading.Event()


class _AdoptedProc:
    """A surviving ssh child adopted by pid after a hard AIA restart
    (Windows children survive the parent). terminate() is platform-honest."""

    def __init__(self, pid: int):
        self.pid = int(pid)
        self.returncode = None

    def poll(self):
        return None if _pid_alive(self.pid) else 1

    def terminate(self):
        try:
            if WINDOWS:
                import ctypes
                k32 = ctypes.windll.kernel32  # noqa: no argv — pure pid kill
                h = k32.OpenProcess(0x0001, False, self.pid)  # PROCESS_TERMINATE
                if h:
                    k32.TerminateProcess(h, 1)
                    k32.CloseHandle(h)
            else:
                import signal as _signal
                os.kill(self.pid, _signal.SIGTERM)
        except Exception:
            pass


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        if WINDOWS:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
            if not h:
                return False
            k32.CloseHandle(h)
            return True
        os.kill(pid, 0)
        return True
    except (OSError, PermissionError):
        return False


def _state_set(conn, tid, **fields) -> None:
    keys = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE state SET {keys} WHERE tunnel_id=?",
                 (*fields.values(), tid))
    conn.commit()


def _state_get(conn, tid):
    return conn.execute("SELECT * FROM state WHERE tunnel_id=?",
                        (tid,)).fetchone()


def _spawn(conn, tid, *, actor="supervisor") -> "tuple[bool, str]":
    """Start ONE ssh child for tunnel `tid`. The lock protects the registry;
    the deck holds the verdict so the sidecar sees the same truth."""
    row = _tunnel_row(conn, tid)
    if row is None:
        return False, f"tunnel {tid!r} not found"
    if not row["enabled"]:
        return False, f"tunnel '{row['name']}' is disabled"
    with _LOCK:
        proc = _PROCS.get(row["id"])
        if proc is not None and proc.poll() is None:
            return True, f"tunnel '{row['name']}' already up (pid {proc.pid})"
        try:
            maps = _mappings_of(conn, row["id"])
            if not maps:
                return False, f"tunnel '{row['name']}' has no mappings"
            bind_local = _cfg("bind_local")
            allow_any = _cfg("allow_remote_any") == "1"
            if bind_local in ("0.0.0.0", "::"):
                _journal(conn, row["id"], "warn-bind", actor,
                         "bind_local exposes forwarded ports to the LAN")
            ssh_binary = resolve_ssh_binary()
            argv = build_ssh_argv(row, maps, bind_local, ssh_binary,
                                  allow_remote_any=allow_any)
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
        except GateError as exc:
            _state_set(conn, row["id"], status="failed",
                       last_error=str(exc)[:300], since=_now())
            _journal(conn, row["id"], "failed", actor, str(exc))
            _event("custom.tunnel.failed",
                   {"tunnel_id": row["id"], "name": row["name"],
                    "reason": str(exc)[:200]})
            return False, str(exc)
        except FileNotFoundError as exc:
            msg = f"ssh binary not found: {exc}"
            _state_set(conn, row["id"], status="failed", last_error=msg,
                       since=_now())
            _journal(conn, row["id"], "failed", actor, msg)
            return False, msg
        except OSError as exc:
            msg = f"ssh could not be started: {exc}"
            _state_set(conn, row["id"], status="failed", last_error=msg,
                       since=_now())
            _journal(conn, row["id"], "failed", actor, msg)
            return False, msg

        with _LOCK:
            _PROCS[row["id"]] = proc
        # NOTE: the restart counter is NOT reset here on purpose — a tunnel
        # that dies instantly would otherwise retry forever (every spawn
        # looked "successful"). The counter only resets on a MANUAL start
        # (action_tunnel_up / tunnel_down): a human decided it is worth it.
        _state_set(conn, row["id"], status="up", pid=proc.pid, since=_now(),
                   last_error="", retry_at=None)
        _journal(conn, row["id"], "up", actor,
                 f"pid={proc.pid} argv_bytes={sum(len(a) for a in argv)}")
        _event("custom.tunnel.up",
               {"tunnel_id": row["id"], "name": row["name"], "pid": proc.pid})
        # the reader gets its OWN deck connection: sqlite3 connections are
        # not thread-safe and the spawner's conn belongs to another thread
        t = threading.Thread(target=_stderr_drain, args=(row["id"], proc),
                             daemon=True, name=f"tunnel-{row['id']}-stderr")
        with _LOCK:
            _STDERR_READERS[row["id"]] = t
        t.start()
        return True, f"tunnel '{row['name']}' up (pid {proc.pid})"


def _stderr_drain(tid, proc) -> None:
    """Keep the LAST stderr line as last_error — ssh's diagnostics are the
    single most useful troubleshooting artifact (bad key, refused host...).
    Runs on its own thread with its OWN deck connection."""
    try:
        conn = deck_connect(ctx=CTX)
    except Exception:
        return
    try:
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                try:
                    _state_set(conn, tid, last_error=line[-300:])
                except sqlite3.Error:
                    pass
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _stop(conn, tid, *, actor="supervisor", mark="stopped") -> "tuple[bool, str]":
    row = _tunnel_row(conn, tid)
    if row is None:
        return False, f"tunnel {tid!r} not found"
    with _LOCK:
        proc = _PROCS.pop(row["id"], None)
    pid = None
    if proc is not None:
        pid = proc.pid
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        except Exception:
            pass
    else:
        # a stale pid from a previous hard-killed run (adoption failed etc.)
        st = _state_get(conn, row["id"])
        pid = st["pid"] if st else None
        if pid and _pid_alive(pid):
            _AdoptedProc(pid).terminate()
    _state_set(conn, row["id"], status=mark, pid=None, since=_now(),
               retry_at=None, restarts=0)
    _journal(conn, row["id"], mark, actor, f"was pid={pid}")
    _event("custom.tunnel.down", {"tunnel_id": row["id"],
                                  "name": row["name"], "pid": pid})
    return True, f"tunnel '{row['name']}' {mark}"


# --------------------------------------------------------------------------
# The supervisor — reconcile desired state with reality; drain panel ops.
# --------------------------------------------------------------------------
def _desired_up(row) -> bool:
    return bool(row["enabled"]) and bool(row["auto_up"])


def _reconcile_once(conn) -> None:
    """One reconciliation pass: dead children -> failed; desired -> spawn."""
    interval = _cfg_float("check_interval_sec", 5, 600)
    backoff = _cfg_float("restart_backoff_sec", 10, 3600)
    max_restarts = _cfg_int("max_restarts", 0, 20)
    now = time.time()
    for row in conn.execute("SELECT * FROM tunnels ORDER BY id").fetchall():
        tid = row["id"]
        with _LOCK:
            proc = _PROCS.get(tid)
        st = _state_get(conn, tid)
        if proc is not None:
            rc = proc.poll()
            if rc is None:
                if st and st["status"] != "up":
                    _state_set(conn, tid, status="up", pid=proc.pid)
                continue  # healthy
            # child exited: ExitOnForwardFailure means the forwards are dead
            err = (st["last_error"] if st else "") or f"ssh exited rc={rc}"
            _journal(conn, tid, "failed", "supervisor", err[:300])
            _event("custom.tunnel.failed",
                   {"tunnel_id": tid, "name": row["name"], "rc": rc,
                    "error": err[:200]})
            with _LOCK:
                _PROCS.pop(tid, None)
            if _desired_up(row):
                restarts = (st["restarts"] if st else 0) + 1
                if restarts < max_restarts:
                    _state_set(conn, tid, status="waiting", pid=None,
                               last_error=err[:300], restarts=restarts,
                               retry_at=now + backoff)
                    _journal(conn, tid, "retry-scheduled", "supervisor",
                             f"attempt {restarts}/{max_restarts}")
                else:
                    _state_set(conn, tid, status="failed", pid=None,
                               last_error=err[:300], restarts=restarts,
                               retry_at=None)
                    _journal(conn, tid, "give-up", "supervisor",
                             f"{restarts} failed attempts — manual tunnel_up needed")
            else:
                _state_set(conn, tid, status="failed", pid=None,
                           last_error=err[:300], retry_at=None)
            continue
        # no live child:
        if st and st["status"] == "up":
            # stale state after OUR restart: adopt a surviving child (pid)
            if st["pid"] and _pid_alive(st["pid"]):
                adopted = _AdoptedProc(st["pid"])
                with _LOCK:
                    _PROCS[tid] = adopted
                _journal(conn, tid, "adopted", "supervisor",
                         f"pid={st['pid']} survived the kernel restart")
                continue
            _state_set(conn, tid, status="stopped", pid=None)
        if not _desired_up(row):
            continue
        if st and st["status"] == "waiting":
            retry_at = st["retry_at"] or 0
            if now < retry_at:
                continue
        _spawn(conn, tid, actor="supervisor(auto_up)")


def _drain_ops(conn, limit: int = 25) -> None:
    """Execute pending panel ops (FIFO). The sidecar writes rows; THIS
    process executes — single spawner, no cross-process races."""
    rows = conn.execute(
        "SELECT * FROM ops WHERE status='pending' ORDER BY id LIMIT ?",
        (limit,)).fetchall()
    if not rows:
        return
    for op_row in rows:
        op = str(op_row["op"] or "").strip()
        tid = op_row["tunnel_id"]
        actor = op_row["actor"] or "panel"
        ok, detail = False, f"unknown op {op!r}"
        if op in ("up", "down", "restart", "check", "stop_all"):
            if op == "stop_all":
                for row in conn.execute("SELECT id FROM tunnels").fetchall():
                    _stop(conn, row["id"], actor=actor)
                ok, detail = True, "all tunnels stopped"
            elif _tunnel_row(conn, tid) is None:
                ok, detail = False, f"tunnel {tid!r} not found"
            elif op == "up":
                ok, detail = _spawn(conn, tid, actor=actor)
            elif op == "down":
                ok, detail = _stop(conn, tid, actor=actor)
            elif op == "restart":
                _stop(conn, tid, actor=actor)
                ok, detail = _spawn(conn, tid, actor=actor)
            elif op == "check":
                ok, detail = check_ports(conn, tid, actor=actor)
        try:
            conn.execute(
                "UPDATE ops SET status=?, detail=?, done_at=? WHERE id=?",
                ("done" if ok else "error", detail[:300], _now(), op_row["id"]))
            conn.commit()
        except sqlite3.Error:
            pass


def _supervisor_loop(conn) -> None:
    last_reconcile = 0.0
    while not _STOP.is_set():
        try:
            _drain_ops(conn)
            if time.time() - last_reconcile >= \
                    _cfg_float("check_interval_sec", 5, 600):
                _reconcile_once(conn)
                last_reconcile = time.time()
        except Exception as exc:  # noqa: BLE001 — the loop never dies
            _log("warn", f"supervisor cycle error: {exc}")
        _STOP.wait(max(0.2, _cfg_float("ops_poll_sec", 0.2, 10)))


def start_supervisor(conn) -> None:
    """Start the supervisor daemon thread (idempotent)."""
    global _THREAD
    if _cfg("supervisor_enabled") == "0":
        _log("info", "supervisor disabled by config (supervisor_enabled=0)")
        return
    if _THREAD is not None and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_supervisor_loop, args=(conn,),
                               daemon=True, name="tunnel-keeper-supervisor")
    _THREAD.start()
    _log("info", "supervisor started (single owner of ssh children)")


def stop_supervisor(conn=None) -> None:
    """Stop the thread and terminate every child (kernel on_unload path)."""
    global _THREAD
    _STOP.set()
    if _THREAD is not None:
        _THREAD.join(timeout=3)
        _THREAD = None
    if conn is not None:
        for row in conn.execute("SELECT id FROM tunnels").fetchall():
            with _LOCK:
                proc = _PROCS.pop(row["id"], None)
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        _log("info", "supervisor stopped, children terminated")


# --------------------------------------------------------------------------
# TCP verification — "up" must be a fact.
# --------------------------------------------------------------------------
def check_ports(conn, tid, *, actor="action", timeout=2.0):
    """TCP-probe the local end of every mapping. Returns (ok, detail) —
    ok is True when every port answers (the tunnel forwards)."""
    row = _tunnel_row(conn, tid)
    if row is None:
        return False, f"tunnel {tid!r} not found"
    bind_local = _cfg("bind_local")
    maps = _mappings_of(conn, row["id"])
    results = []
    for m in maps:
        url = f"{bind_local}:{m['local_port']}"
        try:
            with socket.create_connection((bind_local if bind_local != "::"
                                           else "::1", m["local_port"]),
                                          timeout=timeout):
                results.append({"local_port": m["local_port"],
                                "listening": True, "url": url})
        except OSError as exc:
            results.append({"local_port": m["local_port"],
                            "listening": False, "url": url,
                            "error": str(exc)[:120]})
    good = all(r["listening"] for r in results)
    _state_set(conn, row["id"], last_check=_now())
    _journal(conn, row["id"], "checked", actor,
             f"{sum(r['listening'] for r in results)}/{len(results)} ports up")
    if good:
        return True, (f"tunnel '{row['name']}': {len(results)}/{len(results)} "
                      "ports listening — forwarding works")
    return False, (f"tunnel '{row['name']}': NOT all ports listen — "
                   + json.dumps(results)[:400])


# --------------------------------------------------------------------------
# Snapshot export/import (the address book recovery, no secrets involved).
# --------------------------------------------------------------------------
def snapshot_export(conn) -> dict:
    tunnels = []
    for row in conn.execute("SELECT * FROM tunnels ORDER BY id").fetchall():
        t = dict(row)
        t.pop("id", None)
        t["mappings"] = []
        for m in _mappings_of(conn, row["id"]):
            m.pop("id", None)
            m.pop("tunnel_id", None)
            t["mappings"].append(m)
        tunnels.append(t)
    return {"v": 1, "plugin": PLUGIN_NAME, "exported_at": _now(),
            "tunnels": tunnels}


def snapshot_import(conn, snapshot, mode="merge", confirm=None, *,
                    actor="trail", max_tunnels=20, max_mappings=10,
                    allow_remote_any=False):
    """Restore from a snapshot. merge=upsert by name, replace=clear first.
    Every tunnel goes through the SAME gates as tunnel_add."""
    if str(confirm or "").strip() != "IMPORT":
        _deny(conn, actor, "import refused: confirm='IMPORT' required")
        return False, "refused: pass confirm='IMPORT' to import a snapshot"
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot)
        except ValueError:
            return False, "snapshot is not valid JSON"
    if not isinstance(snapshot, dict) or not isinstance(
            snapshot.get("tunnels"), list):
        return False, "snapshot shape wrong (expected {tunnels: [...]})"
    tunnels = snapshot["tunnels"]
    if mode not in ("merge", "replace"):
        return False, "mode must be merge|replace"
    if mode == "replace":
        for row in conn.execute("SELECT id FROM tunnels").fetchall():
            if _PROCS.get(row["id"]):
                _stop(conn, row["id"], actor=actor)
        conn.execute("DELETE FROM mappings")
        conn.execute("DELETE FROM state")
        conn.execute("DELETE FROM tunnels")
        conn.commit()
    added, skipped = 0, 0
    for spec in tunnels:
        if not isinstance(spec, dict) or not spec.get("name"):
            skipped += 1
            continue
        existing = conn.execute("SELECT id FROM tunnels WHERE name=?",
                                (_gate_name(spec.get("name")),)).fetchone()
        if existing:
            ok, detail, _ = edit_tunnel(
                conn, existing["id"], spec, actor=actor,
                max_mappings=max_mappings, allow_remote_any=allow_remote_any)
        else:
            ok, detail, _ = add_tunnel(
                conn, spec, actor=actor, max_tunnels=max_tunnels,
                max_mappings=max_mappings, allow_remote_any=allow_remote_any)
        if ok:
            added += 1
        else:
            skipped += 1
            _log("warn", f"import skipped one tunnel: {detail}")
    _journal(conn, None, "imported", actor,
             f"{added} tunnels {mode}, {skipped} skipped")
    return True, f"import done: {added} upserted, {skipped} skipped ({mode})"


# --------------------------------------------------------------------------
# Kernel glue — actions (house contract: (ok, detail), never raise).
# --------------------------------------------------------------------------
def _deck():
    return deck_connect(ctx=CTX)


def _resolve_params_id(conn, params) -> "sqlite3.Row | None":
    tid = params.get("id", params.get("name", params.get("tunnel")))
    if tid in (None, ""):
        return None
    return _tunnel_row(conn, tid)


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    conn = _deck()
    _journal(conn, None, "loaded", "kernel",
             f"{PLUGIN_NAME} {PLUGIN_VERSION}")
    # adopt survivors from a previous hard-killed run on the FIRST reconcile
    start_supervisor(conn)
    _log("info", "tunnel-keeper loaded: the domain-free admin access is on duty")


def on_unload(ctx) -> None:
    stop_supervisor(_deck())
    _log("info", "tunnel-keeper unloaded")


def _with_conn(fn):
    def wrapper(params, run_ctx):
        params = params or {}
        try:
            conn = _deck()
            return fn(conn, params)
        except GateError as exc:
            try:
                _deny(_deck(), "action", "gate refusal: " + str(exc))
            except Exception:
                pass
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            return False, f"tunnel-keeper error: {exc}"
    return wrapper


@_with_conn
def action_tunnel_list(conn, params):
    params = params or {}
    payload = state_payload(conn)
    rows = payload["tunnels"]
    if params.get("json"):
        return True, json.dumps(payload, ensure_ascii=False)
    names = ", ".join(r["name"] for r in rows) or "none"
    up = sum(1 for r in rows if r["status"] == "up")
    return True, (f"{len(rows)} tunnel(s), {up} up: {names}")


def state_payload(conn) -> dict:
    """The full machine-readable state (the sidecar panel's /api/state and
    tunnel_list --json share THIS builder — one source of truth)."""
    allow_any = _cfg("allow_remote_any") == "1"
    bind_local = _cfg("bind_local")
    rows = []
    for row in conn.execute("SELECT * FROM tunnels ORDER BY id").fetchall():
        st = _state_get(conn, row["id"])
        with _LOCK:
            proc = _PROCS.get(row["id"])
        live = proc is not None and proc.poll() is None
        maps = _mappings_of(conn, row["id"])
        rows.append({
            "id": row["id"], "name": row["name"],
            "ssh_host": row["ssh_host"], "ssh_port": row["ssh_port"],
            "ssh_user": row["ssh_user"],
            "identity_path": row["identity_path"],
            "auto_up": bool(row["auto_up"]),
            "enabled": bool(row["enabled"]), "note": row["note"],
            "status": "up" if live else (st["status"] if st else "stopped"),
            "pid": proc.pid if live else None,
            "since": st["since"] if st else None,
            "last_error": st["last_error"] if st else "",
            "mappings": [
                {**m,
                 "open_url": (f"http://{bind_local}:{m['local_port']}"
                              + (m["open_path"] or "")) if m["open_path"] else ""}
                for m in maps],
        })
    return {"plugin": PLUGIN_NAME, "version": PLUGIN_VERSION,
            "bind_local": bind_local,
            "allow_remote_any": allow_any, "tunnels": rows}


@_with_conn
def action_tunnel_add(conn, params):
    actor = params.get("actor") or "trail"
    ok, detail, new_id = add_tunnel(
        conn, params, actor=actor,
        max_tunnels=_cfg_int("max_tunnels", 1, 100),
        max_mappings=_cfg_int("max_mappings", 1, 25),
        allow_remote_any=_cfg("allow_remote_any") == "1")
    if ok and str(params.get("start", "")).lower() in ("1", "true", "yes") \
            and new_id is not None:
        _spawn(conn, new_id, actor=actor)
    return ok, detail


@_with_conn
def action_tunnel_edit(conn, params):
    actor = params.get("actor") or "trail"
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    ok, detail, _ = edit_tunnel(
        conn, row["id"], params, actor=actor,
        max_mappings=_cfg_int("max_mappings", 1, 25),
        allow_remote_any=_cfg("allow_remote_any") == "1")
    return ok, detail


@_with_conn
def action_tunnel_remove(conn, params):
    actor = params.get("actor") or "trail"
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    _stop(conn, row["id"], actor=actor)
    ok, detail = remove_tunnel(conn, row["id"], params.get("confirm"),
                               actor=actor)[:2]
    return ok, detail


@_with_conn
def action_tunnel_up(conn, params):
    actor = params.get("actor") or "trail"
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    if str(params.get("persist", "")).lower() in ("1", "true", "yes"):
        conn.execute("UPDATE tunnels SET auto_up=1, updated_at=? WHERE id=?",
                     (_now(), row["id"]))
        conn.commit()
    ok, detail = _spawn(conn, row["id"], actor=actor)
    if ok:
        # a MANUAL start always resets the auto-restart counter: a human
        # decided this tunnel deserves a fresh series of attempts
        _state_set(conn, row["id"], restarts=0)
        # the fact check: ExitOnForwardFailure needs a moment; probe once
        time.sleep(0.5)
        with _LOCK:
            proc = _PROCS.get(row["id"])
        if proc is not None and proc.poll() is not None:
            st = _state_get(conn, row["id"])
            err = (st["last_error"] if st else "") or "ssh exited immediately"
            return False, f"tunnel '{row['name']}' died at once: {err[:250]}"
    return ok, detail


@_with_conn
def action_tunnel_down(conn, params):
    actor = params.get("actor") or "trail"
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    return _stop(conn, row["id"], actor=actor)


@_with_conn
def action_tunnel_restart(conn, params):
    actor = params.get("actor") or "trail"
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    _stop(conn, row["id"], actor=actor)
    time.sleep(0.3)
    return _spawn(conn, row["id"], actor=actor)


@_with_conn
def action_tunnel_status(conn, params):
    payload = {"summary": {}}
    counts = {}
    rows = []
    for row in conn.execute("SELECT * FROM tunnels ORDER BY id").fetchall():
        st = _state_get(conn, row["id"])
        proc = _PROCS.get(row["id"])
        live = proc is not None and proc.poll() is None
        status = "up" if live else (st["status"] if st else "stopped")
        counts[status] = counts.get(status, 0) + 1
        rows.append({"id": row["id"], "name": row["name"], "status": status,
                     "pid": proc.pid if live else None,
                     "since": st["since"] if st else None,
                     "restarts": st["restarts"] if st else 0,
                     "last_error": (st["last_error"] if st else "")[:200]})
    payload["summary"] = counts
    payload["tunnels"] = rows
    if params.get("json"):
        return True, json.dumps(payload, ensure_ascii=False)
    pretty = ", ".join(f"{r['name']}={r['status']}" for r in rows) or "none"
    return True, f"tunnels: {pretty}"


@_with_conn
def action_tunnel_check(conn, params):
    actor = params.get("actor") or "trail"
    if str(params.get("all", "")).lower() in ("1", "true", "yes"):
        out = []
        for row in conn.execute("SELECT id, name FROM tunnels").fetchall():
            ok, detail = check_ports(conn, row["id"], actor=actor)
            out.append({"name": row["name"], "ok": ok, "detail": detail})
        ok_all = all(o["ok"] for o in out) if out else True
        return ok_all, json.dumps(out, ensure_ascii=False)[:2000]
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    return check_ports(conn, row["id"], actor=actor)


@_with_conn
def action_tunnel_command(conn, params):
    row = _resolve_params_id(conn, params)
    if row is None:
        return False, "tunnel not found (pass id or name)"
    maps = _mappings_of(conn, row["id"])
    try:
        line = command_line(row, maps,
                            allow_remote_any=_cfg("allow_remote_any") == "1")
    except GateError as exc:
        return False, str(exc)
    return True, f"copy-paste command for '{row['name']}': {line}"


@_with_conn
def action_tunnel_export(conn, params):
    snap = snapshot_export(conn)
    path = CTX.data_path("exports/tunnels-snapshot.json") if CTX else \
        os.path.join(os.environ.get("TUNNEL_KEEPER_DATA_DIR",
                                    "data/plugins/" + PLUGIN_NAME),
                     "exports", "tunnels-snapshot.json")
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, ensure_ascii=False, indent=2)
    _journal(conn, None, "exported", "trail",
             f"{len(snap['tunnels'])} tunnels -> {path}")
    return True, (f"snapshot saved: {len(snap['tunnels'])} tunnel(s) -> "
                  f"{path} (no secrets inside — ssh keys stay files)")


@_with_conn
def action_tunnel_import(conn, params):
    actor = params.get("actor") or "trail"
    ok, detail = snapshot_import(
        conn, params.get("snapshot"), mode=params.get("mode") or "merge",
        confirm=params.get("confirm"), actor=actor,
        max_tunnels=_cfg_int("max_tunnels", 1, 100),
        max_mappings=_cfg_int("max_mappings", 1, 25),
        allow_remote_any=_cfg("allow_remote_any") == "1")
    return ok, detail
