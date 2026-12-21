# mcp-bridge (free, Plugin API >= 1.2)

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

**Model Context Protocol bridge** — the gate out of the garden. Connect any
[MCP](https://modelcontextprotocol.io) server — over **Streamable HTTP**
(remote servers) or over **stdio** (local servers the bridge spawns itself)
— and its tools become plain AIA actions inside your Action Trees — under
the pride's own discipline (watchdog, timeouts, HITL, `store`/templates).

MCP is the open standard ("USB port for AI tools") proposed by Anthropic and
adopted across the industry: an MCP server exposes *tools* over JSON-RPC, an
MCP client discovers and calls them. Hundreds of community servers already
exist — GitHub, Filesystem, Postgres, Slack, Notion, search, and more. One
bridge, all of them.

## Actions

| Action | Params | Result |
|---|---|---|
| `mcp_ping` | `server`, `timeout_sec?` | initialize + ping: `ping ok — 'Gate AI' v1.4 (protocol 2025-06-18, session yes)` |
| `mcp_tools` | `server`, `var_name?` | tool inventory -> `{mcp_tools.tools}` (`[{name, description}, ...]`, `{mcp_tools.count}`) |
| `mcp_call` | `server`, `tool`, `arguments?`, `var_name?`, `timeout_sec?` | tool result -> `{mcp.text}` (joined text blocks), `{mcp.content}`, `{mcp.structured}` (if the server sends one), `{mcp.is_error}` |

`arguments` may be a JSON object or a JSON string — strings are
template-rendered first, so `{text}` / `{my_var}` placeholders work:

```json
{"act": "mcp_call", "params": {
  "server": "research",
  "tool": "fetch_docs",
  "arguments": "{\"url\": \"{search.results.0.url}\"}"
}}
```

```json
{"op": "THEN", "items": [
  {"act": "searxng_search", "params": {"query": "{text}"}},
  {"act": "mcp_call", "params": {"server": "research", "tool": "summarize",
          "arguments": "{\"text\": \"{search.text}\"}"}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42",
          "require_approval": "true"}}
]}
```

## Configure servers

Admin panel -> **Plugins** -> `mcp-bridge` -> secret **`servers_json`**
(Fernet-encrypted at rest). Accepted shapes:

```json
{
  "servers": [
    {"name": "research", "url": "https://mcp.example.com/mcp",
     "headers": {"Authorization": "Bearer ..."}},
    {"name": "local-fs", "url": "http://127.0.0.1:9900/mcp"},
    {"name": "fs-stdio", "command": "/usr/bin/uvx",
     "args": ["mcp-server-fs", "/srv/files"],
     "env": {"FS_ROOT": "/srv/files"}}
  ]
}
```

A bare list (`[...]`) or a `{name: {...}}` mapping works too. Trees can only
reference servers **by name** — a URL or a command can never come from a
tree param, so a run cannot redirect the bridge anywhere you did not
configure.

### stdio entries (v1.1)

An entry with `command` (instead of `url`) is a LOCAL MCP server the bridge
runs itself:

- the process is spawned **without a shell** (argv list), inheriting only
  `PATH` / `HOME` / `LANG` / `TMPDIR` plus the mapping you declare in `env`;
- transport is newline-delimited JSON-RPC over stdin/stdout (the MCP stdio
  convention); the process IS the session — `initialize` runs once per
  process lifetime;
- the process is reused across calls (one long-lived server, no churn for
  the VPS); if it dies, it **respawns automatically on the next call**;
- stderr is drained into a ring buffer (a chatty server cannot deadlock on
  a full pipe) and its tail is attached to error messages — a dead server
  tells you WHY;
- `url` and `command` are mutually exclusive per entry; `args` must be a
  list of strings/numbers, `env` a mapping of strings.

A typical stdio line in `servers_json`:

```json
{"name": "fs-stdio", "command": "/usr/local/bin/mcp-server-fs",
 "args": ["--root", "/srv/files"]}
```

Use an absolute path (or a binary on `PATH`). The command lives in the
Fernet-encrypted secret, never in trees, logs or the audit trail.

Config fields: `timeout_sec` (per-request, default 15 s — must fit inside
`AIA_PLUGIN_ACTION_TIMEOUT`, default 20 s; raise the env var for slow tools)
and `max_result_chars` (truncation of each stored text block, default 4000).

## Permissions & security notes

- **network: [] (empty on purpose).** MCP endpoints are admin-configured at
  runtime, so a static host whitelist cannot describe them. The plugin opens
  its own `httpx` connections **only** to the URLs in `servers_json` and
  spawns processes **only** from the `command` entries in the same secret;
  read `plugin.py` before enabling — that is the whole transport.
- Plain `http://` is refused for public hosts; loopback/private targets
  (self-hosted MCP servers on the same VPS) may use http.
- Redirects are not followed; a 404 after a session was established triggers
  one automatic re-initialize (expired `Mcp-Session-Id`).
- Responses are parsed as `application/json` and as `text/event-stream`
  (SSE reassembled). Server-initiated sampling/elicitation is out of scope
  — the HTTP stream closes once the tool result arrives, and the stdio
  reader only ever matches replies to the bridge's own request ids.
- Tokens live in the encrypted secret, never in trees or logs.

## Install

1. Ships bundled with TarelGo AIA (`plugins/mcp-bridge/`), or copy the
   folder into your `plugins/` directory and press **Rescan**.
2. Admin panel -> Plugins -> set the `servers_json` secret -> **Enable**.
3. Try `mcp_ping` from a test task, then `mcp_tools` — the tool inventory
   lands in the run variable and in the journal detail line.
4. Wire `mcp_call` into any Action Tree; every call is bounded by the
   plugin action watchdog like any other step.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
