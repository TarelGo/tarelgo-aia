"""TarelGo AIA — mcp-bridge: Model Context Protocol client as a plugin.

The bridge turns any MCP (Model Context Protocol) server that speaks
Streamable HTTP into plain AIA actions:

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
        {"name": "local-fs", "url": "http://127.0.0.1:9900/mcp"}
      ]
    }

A bare list (no {"servers": ...} wrapper) and a {name: {...}} mapping are
accepted too. Trees only ever reference servers by NAME — a URL can never
come from a tree param, so a run cannot redirect the bridge anywhere the
admin did not configure.

Transport notes (v1 scope):
  - Streamable HTTP only (the current MCP transport). Responses are parsed
    both as application/json and as text/event-stream (SSE reassembled).
  - The Mcp-Session-Id from `initialize` is cached per server; on HTTP 404
    (expired session) the bridge re-initializes once and retries.
  - Client-initiated sampling / elicitation requests from the server are
    out of scope: the bridge closes the stream after its response arrives.
  - This plugin performs outbound httpx connections itself instead of
    ctx.http(): ctx.http can only call statically whitelisted hosts, while
    MCP endpoints are admin-configured at runtime. URLs above are enforced:
    public hosts must use https; plain http is allowed for loopback/private
    targets only (self-hosted MCP servers on the same VPS).
"""
import ipaddress
import json
import re
import threading
from urllib.parse import urlparse

import httpx

CTX = None

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "tarelgo-aia-mcp-bridge", "version": "1.0.0"}

# name -> {"session_id": str|None, "protocol": str, "server_info": dict}
_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()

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
        if not url:
            raise ValueError(f"server '{name}': 'url' is required")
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


def _rpc_call(cfg: dict, name: str, method: str, params: dict,
              timeout: float, _retried: bool = False) -> dict:
    """One JSON-RPC request with a cached session; on HTTP 404 (expired
    session per the Streamable HTTP spec) re-initialize once and retry."""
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
    if not url:
        raise ValueError(f"server '{name}': 'url' is required")
    _check_url_security(name, url)
    return name, cfg


# --------------------------------------------------------------- actions
def action_mcp_ping(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Verify a server: initialize handshake + MCP ping."""
    try:
        servers = _load_servers()
        name, cfg = _resolve_server(params, servers)
        timeout = _cfg_timeout(params)
        sess = _ensure_session(cfg, name, timeout)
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
    if CTX is not None:
        CTX.log("info", "mcp-bridge unloaded, session cache dropped")
