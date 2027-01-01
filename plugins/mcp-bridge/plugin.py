# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — mcp-bridge: Model Context Protocol client as a plugin.

The bridge turns any MCP (Model Context Protocol) server into plain AIA
actions, over either transport:

  - Streamable HTTP (remote servers, `url` entry) — v1.0;
  - stdio (LOCAL servers, `command` entry) — v1.1: the bridge spawns the
    server process itself and speaks newline-delimited JSON-RPC over
    stdin/stdout. No port, no listening socket, nothing to expose.

    mcp_ping  — initialize + ping: is the server alive, what is it called
    mcp_tools — list the tools it exposes  -> {mcp_tools.tools}
    mcp_call  — call one tool              -> {mcp.text} (and {mcp.content},
                                              {mcp.structured}, {mcp.is_error})

The MCP server list lives in the plugin secret `servers_json` (Fernet-
encrypted at rest, edited on the Plugins page):

    {
      "servers": [
        {"name": "gate-ai", "url": "https://mcp.example.com/mcp",
         "headers": {"Authorization": "Bearer ..."}},
        {"name": "local-fs", "url": "http://127.0.0.1:9900/mcp"},
        {"name": "local-fs2", "command": "/usr/bin/uvx",
         "args": ["mcp-server-fs", "/srv/files"],
         "env": {"FS_ROOT": "/srv/files"}}
      ]
    }

A bare list (no {"servers": ...} wrapper) and a {name: {...}} mapping are
accepted too. Trees only ever reference servers by NAME — a URL or a
command can never come from a tree param, so a run cannot redirect the
bridge anywhere the admin did not configure.

Transport notes:
  - HTTP responses are parsed both as application/json and as
    text/event-stream (SSE reassembled). The Mcp-Session-Id from
    `initialize` is cached per server; on HTTP 404 (expired session) the
    bridge re-initializes once and retries.
  - stdio processes are spawned WITHOUT a shell (argv list), inherit only a
    minimal environment (PATH, HOME, LANG, TMPDIR) plus the admin-declared
    `env` mapping, and are reused across calls; a crashed process restarts
    on the next call. stderr is drained (ring buffer, surfaced on errors)
    so a chatty server can never deadlock on a full pipe.
  - Client-initiated sampling / elicitation requests from the server are
    out of scope: the bridge closes the stream after its response arrives
    (HTTP) and only ever matches replies to its own request ids (stdio).
  - This plugin performs outbound httpx connections itself instead of
    ctx.http(): ctx.http can only call statically whitelisted hosts, while
    MCP endpoints are admin-configured at runtime. URLs above are enforced:
    public hosts must use https; plain http is allowed for loopback/private
    targets only (self-hosted MCP servers on the same VPS).
"""
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from urllib.parse import urlparse

import httpx

CTX = None

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "tarelgo-aia-mcp-bridge", "version": "1.1.0"}

# name -> {"session_id": str|None, "protocol": str, "server_info": dict}
_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()

# ---- stdio transport (v1.1) --------------------------------------------
# name -> box {proc, lock, cond, replies, next_id, alive, stderr, init,
#              cfg_key, reader, drainer}
_PROCS: dict[str, dict] = {}
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "TMPDIR")   # nothing else is inherited
STDIO_LINE_CAP = 2_000_000                            # one reply line, chars
STDERR_RING = 30                                      # lines kept for diagnostics

MAX_ARGUMENTS_CHARS = 100_000
MAX_BODY_CHARS = 2_000_000


# --------------------------------------------------------------- servers list
def _load_servers() -> dict[str, dict]:
    """Parse the servers_json secret into {name: {url, headers}}.

    Accepted shapes: {"servers": [...]}, a bare [...], or {name: {...}}.
    Raises ValueError with a human-readable reason — the action turns it
    into (False, reason)."""
    raw = ""
    if CTX is not None:
        try:
            raw = CTX.secret("servers_json") or ""
        except Exception:  # noqa: BLE001 — unset secret decrypts to ""
            raw = ""
    raw = raw.strip()
    if not raw:
        raise ValueError(
            "no MCP servers configured — set the plugin secret 'servers_json' "
            "on the Plugins page (see the mcp-bridge README for the format)")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"servers_json is not valid JSON: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("servers"), (list, dict)):
        data = data["servers"]
    servers: dict[str, dict] = {}
    if isinstance(data, list):
        for i, item in enumerate(data):
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                raise ValueError(f"servers_json[{i}]: every server needs a 'name'")
            item = dict(item)
            name = str(item.pop("name")).strip()
            servers[name] = item
    elif isinstance(data, dict):
        for name, item in data.items():
            if not isinstance(item, dict):
                raise ValueError(f"servers_json['{name}']: expected a mapping "
                                 "with 'url' (and optional 'headers')")
            servers[str(name).strip()] = dict(item)
    else:
        raise ValueError("servers_json: expected a list of servers or a "
                         "name -> server mapping")
    if not servers:
        raise ValueError("servers_json: the server list is empty")
    for name, cfg in servers.items():
        url = str(cfg.get("url") or "").strip()
        command = str(cfg.get("command") or "").strip()
        if url and command:
            raise ValueError(f"server '{name}': 'url' and 'command' are "
                             "mutually exclusive (http vs stdio entry)")
        if not url and not command:
            raise ValueError(f"server '{name}': either 'url' (http) or "
                             "'command' (stdio) is required")
        if command:
            args = cfg.get("args") or []
            if not isinstance(args, list) or \
                    not all(isinstance(a, (str, int, float)) for a in args):
                raise ValueError(f"server '{name}': 'args' must be a list of "
                                 "strings/numbers")
            env_map = cfg.get("env") or {}
            if not isinstance(env_map, dict) or \
                    not all(isinstance(k, str) and isinstance(v, (str, int, float))
                            for k, v in env_map.items()):
                raise ValueError(f"server '{name}': 'env' must be a mapping "
                                 "of strings")
        if url:
            if not re.match(r"^https?://", url, re.IGNORECASE):
                raise ValueError(f"server '{name}': url must start with http:// or "
                                 f"https:// (got {url[:60]!r})")
        headers = cfg.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError(f"server '{name}': 'headers' must be a mapping")
    return servers


def _is_internal_host(host: str) -> bool:
    """Loopback / RFC1918 / link-local / .local targets are 'internal':
    plain http is acceptable for them (self-hosted servers)."""
    low = (host or "").lower()
    if not low:
        return False
    if low == "localhost" or low.endswith(".localhost") or low.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _check_url_security(name: str, url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme.lower() != "https" and not _is_internal_host(host):
        raise ValueError(
            f"server '{name}': plain http is only allowed for internal hosts "
            f"(loopback/private) — use https for '{host or '?'}'")


# --------------------------------------------------------------- config
def _cfg_timeout(params: dict) -> float:
    raw = str(params.get("timeout_sec") or "").strip() or _cfg("timeout_sec", "15")
    try:
        t = float(raw)
    except ValueError:
        t = 15.0
    return max(5.0, min(t, 120.0))


def _cfg_max_chars() -> int:
    try:
        return max(200, min(int(_cfg("max_result_chars", "4000")), 20_000))
    except ValueError:
        return 4000


def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return CTX.config(key) or default
    except Exception:  # noqa: BLE001 — never let config trouble kill an action
        return default


# --------------------------------------------------------------- transport
def _post(cfg: dict, url: str, payload: dict | None, session_id: str | None,
          protocol: str | None, timeout: float) -> dict:
    """One Streamable HTTP POST. Returns
    {status, data (parsed JSON-RPC message or None), session, ctype, body}.
    Never raises on HTTP-level problems — the caller turns failures into
    action results."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": f"{CLIENT_INFO['name']}/{CLIENT_INFO['version']}",
    }
    if protocol:
        headers["MCP-Protocol-Version"] = protocol
    for k, v in (cfg.get("headers") or {}).items():
        if str(k).lower() not in ("content-type", "accept", "cookie",
                                  "mcp-session-id", "mcp-protocol-version"):
            headers[str(k)] = str(v)
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    try:
        r = httpx.post(url, json=payload, headers=headers, timeout=timeout,
                       follow_redirects=False)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return {"status": 0, "data": None, "session": None, "ctype": "",
                "body": "", "error": f"{type(exc).__name__}: {exc}"[:200]}
    session = r.headers.get("mcp-session-id") or ""
    ctype = (r.headers.get("content-type") or "").lower()
    body = r.text[:MAX_BODY_CHARS]
    if r.status_code == 202:  # notification accepted, no body by design
        return {"status": 202, "data": None, "session": session, "ctype": ctype,
                "body": "", "error": ""}
    if r.status_code >= 300:
        hint = ""
        if r.status_code in (301, 302, 307, 308):
            hint = " (redirects are not followed — check the URL scheme/host)"
        return {"status": r.status_code, "data": None, "session": session,
                "ctype": ctype, "body": body,
                "error": f"HTTP {r.status_code}{hint}: {body[:160]}"}
    if "text/event-stream" in ctype:
        msg = _first_sse_message(body)
        if msg is None:
            return {"status": r.status_code, "data": None, "session": session,
                    "ctype": ctype, "body": body,
                    "error": "SSE stream carried no JSON-RPC message"}
        return {"status": r.status_code, "data": msg, "session": session,
                "ctype": ctype, "body": body, "error": ""}
    try:
        return {"status": r.status_code, "data": json.loads(body),
                "session": session, "ctype": ctype, "body": body, "error": ""}
    except ValueError:
        return {"status": r.status_code, "data": None, "session": session,
                "ctype": ctype, "body": body,
                "error": (f"expected JSON-RPC, got content-type "
                          f"'{ctype or 'unknown'}' — is this an MCP endpoint?")}


def _first_sse_message(body: str):
    """Reassemble SSE events and return the first JSON-RPC message found."""
    events, data = [], []
    for line in body.splitlines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line.strip() and data:
            events.append("\n".join(data))
            data = []
    if data:
        events.append("\n".join(data))
    for raw in events:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if isinstance(msg, dict):
            return msg
    return None


def _rpc_error(res: dict) -> str | None:
    """Human text for a JSON-RPC error object or transport failure."""
    if res.get("error"):
        return str(res["error"])
    data = res.get("data")
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        err = data["error"]
        return f"JSON-RPC {err.get('code', '?')}: {err.get('message', 'unknown error')}"
    return None


def _ensure_session(cfg: dict, name: str, timeout: float) -> dict:
    """Return the cached session or run the initialize handshake."""
    with _LOCK:
        cached = _SESSIONS.get(name)
    if cached:
        return cached
    res = _post(cfg, cfg["url"], {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": PROTOCOL_VERSION,
                   "capabilities": {}, "clientInfo": CLIENT_INFO}},
        None, None, timeout)
    err = _rpc_error(res)
    if err:
        raise ValueError(f"initialize failed: {err}")
    data = res.get("data") or {}
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        raise ValueError("initialize: no result — is this an MCP server?")
    protocol = str(result.get("protocolVersion") or PROTOCOL_VERSION)
    session = {"session_id": res.get("session") or None, "protocol": protocol,
               "server_info": result.get("serverInfo") or {}}
    # spec: the client MUST follow initialize with the initialized notice
    notice = _post(cfg, cfg["url"],
                   {"jsonrpc": "2.0", "method": "notifications/initialized"},
                   session["session_id"], protocol, timeout)
    if notice.get("error") and notice.get("status") not in (200, 202):
        raise ValueError(f"initialized notice failed: {notice['error']}")
    with _LOCK:
        _SESSIONS[name] = session
    return session


def _invalidate(name: str) -> None:
    with _LOCK:
        _SESSIONS.pop(name, None)


# ------------------------------------------------------- stdio transport
def _stdio_cfg_key(cfg: dict) -> str:
    argv = [str(cfg["command"])] + [str(a) for a in (cfg.get("args") or [])]
    return json.dumps([argv] + [sorted((str(k), str(v))
                                       for k, v in (cfg.get("env") or {}).items())],
                      default=str)


def _stdio_spawn(name: str, cfg: dict) -> dict:
    """Spawn one local MCP server process. argv list (NO shell), minimal
    inherited environment + admin-declared env, piped stdin/stdout/stderr.
    Returns the process box; never raises OSError — the caller converts
    spawn failures into action results."""
    argv = [str(cfg["command"])] + [str(a) for a in (cfg.get("args") or [])]
    env_map = {k: os.environ[k] for k in ENV_ALLOWLIST if os.environ.get(k)}
    env_map.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    for k, v in (cfg.get("env") or {}).items():
        env_map[str(k)] = str(v)
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env_map, text=False, shell=False,
            start_new_session=True)   # a hung child cannot drag the kernel down
    except OSError as exc:
        raise ValueError(f"cannot spawn '{argv[0]}': "
                         f"{type(exc).__name__}: {exc}"[:200]) from exc
    box = {
        "proc": proc, "name": name,
        "lock": threading.RLock(),
        "replies": {}, "next_id": 1, "alive": True,
        "stderr": deque(maxlen=STDERR_RING), "init": None,
        "cfg_key": _stdio_cfg_key(cfg),
    }
    box["cond"] = threading.Condition(box["lock"])
    box["reader"] = threading.Thread(target=_stdio_reader, args=(box,),
                                     daemon=True, name=f"mcp-stdio-{name}")
    box["reader"].start()
    box["drainer"] = threading.Thread(target=_stdio_drain, args=(box,),
                                      daemon=True, name=f"mcp-stderr-{name}")
    box["drainer"].start()
    return box


def _stdio_reader(box: dict) -> None:
    """Pump stdout lines into the reply map, one JSON-RPC message per line.
    Server-initiated requests (sampling/elicitation) have no route home —
    they are dropped, exactly like the HTTP path closes the stream."""
    proc = box["proc"]
    try:
        for raw in iter(proc.stdout.readline, b""):
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()[:STDIO_LINE_CAP]
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # non-JSON chatter on stdout is dropped loudly=never
            if not isinstance(msg, dict) or "id" not in msg:
                continue  # a notification or a broadcast — no reply expected
            with box["lock"]:
                box["replies"][msg["id"]] = msg
                box["cond"].notify_all()
    except (ValueError, OSError):
        pass
    finally:
        with box["lock"]:
            box["alive"] = False
            box["cond"].notify_all()


def _stdio_drain(box: dict) -> None:
    """Keep stderr empty (a full pipe would deadlock the child); keep a
    small ring so errors can say WHY the server died."""
    try:
        for raw in iter(box["proc"].stderr.readline, b""):
            box["stderr"].append(raw.decode("utf-8", errors="replace")
                                 .strip()[:400])
    except (ValueError, OSError):
        pass


def _stdio_box(name: str, cfg: dict) -> dict:
    """A live box for this server: reuse the running process, respawn when
    it died or when its config changed. Callers must expect ValueError."""
    with _LOCK:
        box = _PROCS.get(name)
        key = _stdio_cfg_key(cfg)
        if box is not None:
            if box["cfg_key"] != key or box["proc"].poll() is not None:
                _stdio_kill(box)
                box = None
            else:
                return box
        box = _stdio_spawn(name, cfg)
        _PROCS[name] = box
        return box


def _stdio_kill(box: dict) -> None:
    try:
        box["alive"] = False
        box["proc"].terminate()
        try:
            box["proc"].wait(timeout=3)
        except subprocess.TimeoutExpired:
            box["proc"].kill()
    except (OSError, ValueError):
        pass


def _stdio_stop_all() -> None:
    with _LOCK:
        for box in _PROCS.values():
            _stdio_kill(box)
        _PROCS.clear()


def _stderr_hint(box: dict) -> str:
    tail = list(box["stderr"])[-3:]
    return f" (server stderr: {' | '.join(tail)})" if tail else ""


def _stdio_send(cfg: dict, name: str, method: str, params: dict,
                timeout: float, notice: bool = False) -> dict | None:
    """One newline-delimited JSON-RPC message to the stdio server.
    Notices are fire-and-forget; requests wait for THE reply with their
    id (notifications in between are never mistaken for answers)."""
    box = _stdio_box(name, cfg)
    with box["lock"]:
        if not box["alive"]:
            raise ValueError(f"stdio server '{name}' died unexpectedly"
                             + _stderr_hint(box))
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        rid = None
        if not notice:
            rid = box["next_id"]
            box["next_id"] += 1
            payload["id"] = rid
        try:
            box["proc"].stdin.write(
                (json.dumps(payload, ensure_ascii=False)[:STDIO_LINE_CAP]
                 + "\n").encode("utf-8"))
            box["proc"].stdin.flush()
        except (OSError, ValueError) as exc:
            box["alive"] = False
            raise ValueError(f"stdio server '{name}' pipe broke: "
                             f"{type(exc).__name__}: {exc}"[:200]
                             + _stderr_hint(box)) from exc
        if notice:
            return None
        deadline = time.monotonic() + max(1.0, timeout)
        while rid not in box["replies"]:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ValueError(f"{method}: no reply within {timeout:.0f}s "
                                 f"from stdio server '{name}'"
                                 + _stderr_hint(box))
            box["cond"].wait(min(left, 1.0))
        reply = box["replies"].pop(rid)
    err = reply.get("error")
    if isinstance(err, dict):
        raise ValueError(f"JSON-RPC {err.get('code', '?')}: "
                         f"{str(err.get('message', 'unknown error'))[:200]}")
    if "result" not in reply:
        raise ValueError(f"{method}: reply carries no result")
    return reply["result"]


_INIT_LOCKS: dict[str, threading.Lock] = {}
_INIT_LOCKS_GUARD = threading.Lock()


def _stdio_ensure_init(cfg: dict, name: str, timeout: float) -> dict:
    """initialize handshake per process lifetime (the process IS the
    session); the initialized notice follows per the MCP spec. Serialized
    per server so two tree actions never double-initialize one process."""
    box = _stdio_box(name, cfg)
    with box["lock"]:
        if box["init"] is not None:
            return box["init"]
    with _INIT_LOCKS_GUARD:
        il = _INIT_LOCKS.setdefault(name, threading.Lock())
    with il:
        box = _stdio_box(name, cfg)
        with box["lock"]:
            if box["init"] is not None:
                return box["init"]
        result = _stdio_send(cfg, name, "initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {}, "clientInfo": CLIENT_INFO}, timeout)
        if not isinstance(result, dict):
            raise ValueError(f"stdio server '{name}': initialize returned no result")
        _stdio_send(cfg, name, "notifications/initialized", {}, timeout, notice=True)
        init = {"protocol": str(result.get("protocolVersion") or PROTOCOL_VERSION),
                "server_info": result.get("serverInfo") or {}}
        with box["lock"]:
            box["init"] = init
        return init


def _stdio_call(cfg: dict, name: str, method: str, params: dict,
                timeout: float) -> dict:
    _stdio_ensure_init(cfg, name, timeout)
    result = _stdio_send(cfg, name, method, params or {}, timeout)
    if not isinstance(result, dict):
        raise ValueError(f"{method}: stdio server returned a non-object result")
    return result


def _rpc_call(cfg: dict, name: str, method: str, params: dict,
              timeout: float, _retried: bool = False) -> dict:
    """One JSON-RPC request over whichever transport the entry declares:
    stdio (command entry) or Streamable HTTP with a cached session; on HTTP
    404 (expired session per the Streamable HTTP spec) re-initialize once
    and retry."""
    if str(cfg.get("command") or "").strip():
        return _stdio_call(cfg, name, method, params, timeout)
    sess = _ensure_session(cfg, name, timeout)
    rid = 2
    res = _post(cfg, cfg["url"],
                {"jsonrpc": "2.0", "id": rid, "method": method,
                 "params": params or {}},
                sess.get("session_id"), sess.get("protocol"), timeout)
    if res.get("status") == 404 and not _retried and sess.get("session_id"):
        _invalidate(name)
        return _rpc_call(cfg, name, method, params, timeout, _retried=True)
    err = _rpc_error(res)
    if err:
        raise ValueError(err)
    data = res.get("data")
    if not isinstance(data, dict) or "result" not in data:
        raise ValueError(f"{method}: no result in the MCP response")
    return data["result"]


# --------------------------------------------------------------- results
def _extract_text(result: dict, cap: int) -> tuple[str, list]:
    """Join the text blocks of a tools/call result; cap each stored block."""
    blocks = result.get("content") or []
    if not isinstance(blocks, list):
        blocks = []
    texts, kept = [], []
    for b in blocks[:20]:
        if isinstance(b, dict) and b.get("type") == "text":
            t = str(b.get("text") or "")
            texts.append(t)
            kept.append({**b, "text": t[:cap]})
    return "\n".join(t for t in texts if t).strip(), kept


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _resolve_server(params: dict, servers: dict) -> tuple[str, dict]:
    """Pick one server by name and validate ITS url. Validation happens
    here, not while parsing the whole list: one misconfigured entry must
    not poison every other server."""
    name = str(params.get("server") or "").strip()
    if not name:
        raise ValueError(f"'server' param is required — configured: "
                         f"{', '.join(sorted(servers))}")
    cfg = servers.get(name)
    if cfg is None:
        raise ValueError(f"unknown server '{name}' — configured: "
                         f"{', '.join(sorted(servers))}")
    url = str(cfg.get("url") or "").strip()
    if url:
        _check_url_security(name, url)
    elif not str(cfg.get("command") or "").strip():
        raise ValueError(f"server '{name}': 'url' is required")
    return name, cfg


# --------------------------------------------------------------- actions
def _session_view(cfg: dict, name: str, timeout: float) -> dict:
    """Session facts for ping output, transport-aware: a stdio entry keeps
    its state in the process itself (session 'yes' = a live process)."""
    if str(cfg.get("command") or "").strip():
        init = _stdio_ensure_init(cfg, name, timeout)
        return {"session_id": f"stdio-pid-{_stdio_box(name, cfg)['proc'].pid}",
                "protocol": init["protocol"],
                "server_info": init["server_info"]}
    return _ensure_session(cfg, name, timeout)


def action_mcp_ping(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Verify a server: initialize handshake + MCP ping."""
    try:
        servers = _load_servers()
        name, cfg = _resolve_server(params, servers)
        timeout = _cfg_timeout(params)
        sess = _session_view(cfg, name, timeout)
        _rpc_call(cfg, name, "ping", {}, timeout)
    except ValueError as exc:  # config / protocol problems are results, not crashes
        return False, f"mcp_ping: {exc}"[:300]
    info = sess.get("server_info") or {}
    label = info.get("name") or name
    version = info.get("version") or "?"
    return True, (f"ping ok — '{label}' v{version} "
                  f"(protocol {sess.get('protocol')}, "
                  f"session {'yes' if sess.get('session_id') else 'stateless'})")


def action_mcp_tools(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """List the tools a server exposes -> {mcp_tools.tools} (or var_name)."""
    try:
        servers = _load_servers()
        name, cfg = _resolve_server(params, servers)
        timeout = _cfg_timeout(params)
        result = _rpc_call(cfg, name, "tools/list", {}, timeout)
    except ValueError as exc:
        return False, f"mcp_tools: {exc}"[:300]
    tools = []
    for t in (result.get("tools") or [])[:200]:
        if isinstance(t, dict) and t.get("name"):
            tools.append({"name": str(t["name"]),
                          "description": str(t.get("description") or "")[:300]})
    var_name = str(params.get("var_name") or "mcp_tools").strip() or "mcp_tools"
    _store(run_ctx, var_name,
           {"server": name, "count": len(tools), "tools": tools})
    preview = ", ".join(t["name"] for t in tools[:6])
    more = f" … (+{len(tools) - 6})" if len(tools) > 6 else ""
    return True, (f"server '{name}' exposes {len(tools)} tool(s): "
                  f"{preview}{more} -> {{{var_name}.tools}}")


def action_mcp_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Call one tool. Arguments: params.arguments as an object or a JSON
    string (template-rendered first by the interpreter). The structured
    result lands in {mcp.*} (or params.var_name); the joined text content
    is {mcp.text}."""
    try:
        servers = _load_servers()
        name, cfg = _resolve_server(params, servers)
    except ValueError as exc:
        return False, f"mcp_call: {exc}"[:300]
    tool = str(params.get("tool") or "").strip()
    if not tool or not re.match(r"^[A-Za-z0-9_.\-]{1,128}$", tool):
        return False, f"mcp_call: bad tool name {tool[:64]!r}"
    args = params.get("arguments")
    if args is None or (isinstance(args, str) and not args.strip()):
        args = {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError as exc:
            return False, f"mcp_call: 'arguments' is not valid JSON: {exc}"
    if not isinstance(args, dict):
        return False, "mcp_call: 'arguments' must be a JSON object"
    args_json = json.dumps(args, ensure_ascii=False)
    if len(args_json) > MAX_ARGUMENTS_CHARS:
        return False, (f"mcp_call: arguments too large "
                       f"({len(args_json)} > {MAX_ARGUMENTS_CHARS} chars)")
    timeout = _cfg_timeout(params)
    cap = _cfg_max_chars()
    try:
        result = _rpc_call(cfg, name, "tools/call",
                           {"name": tool, "arguments": args}, timeout)
    except ValueError as exc:
        return False, f"mcp_call: tool '{tool}' on '{name}' failed: {exc}"[:300]
    if not isinstance(result, dict):
        return False, f"mcp_call: tool '{tool}' returned no result object"
    text, kept = _extract_text(result, cap)
    rec = {
        "server": name, "tool": tool,
        "is_error": bool(result.get("isError")),
        "text": text[:cap],
        "content": kept,
    }
    if isinstance(result.get("structuredContent"), dict):
        rec["structured"] = result["structuredContent"]
    var_name = str(params.get("var_name") or "mcp").strip() or "mcp"
    _store(run_ctx, var_name, rec)
    if rec["is_error"]:
        if CTX is not None:
            CTX.log("warn", f"mcp_call: tool '{tool}' on '{name}' "
                            f"reported an error: {text[:160]}")
        return False, (f"tool '{tool}' on '{name}' returned isError=true: "
                       f"{text[:200] or 'no text content'} (stored in "
                       f"{{{var_name}.text}})")
    return True, (f"tool '{tool}' on '{name}' ok — "
                  f"{len(text)} chars -> {{{var_name}.text}}")


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    try:
        n = len(_load_servers())
        ctx.log("info", f"mcp-bridge ready — {n} MCP server(s) configured")
    except Exception as exc:  # noqa: BLE001 — an unconfigured plugin loads fine
        ctx.log("warn", f"mcp-bridge loaded without servers: {exc}")


def on_unload(ctx) -> None:
    with _LOCK:
        _SESSIONS.clear()
    _stdio_stop_all()
    if CTX is not None:
        CTX.log("info", "mcp-bridge unloaded, session cache and stdio "
                        "processes dropped")
