# mcp-bridge (free, Plugin API >= 1.2)

**Model Context Protocol bridge** — the gate out of the garden. Connect any
[MCP](https://modelcontextprotocol.io) server that speaks Streamable HTTP and
its tools become plain AIA actions inside your Action Trees — under the
pride's own discipline (watchdog, timeouts, HITL, `store`/templates).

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
    {"name": "local-fs", "url": "http://127.0.0.1:9900/mcp"}
  ]
}
```

A bare list (`[...]`) or a `{name: {...}}` mapping works too. Trees can only
reference servers **by name** — a URL can never come from a tree param, so a
run cannot redirect the bridge anywhere you did not configure.

Config fields: `timeout_sec` (per-request, default 15 s — must fit inside
`AIA_PLUGIN_ACTION_TIMEOUT`, default 20 s; raise the env var for slow tools)
and `max_result_chars` (truncation of each stored text block, default 4000).

## Permissions & security notes

- **network: [] (empty on purpose).** MCP endpoints are admin-configured at
  runtime, so a static host whitelist cannot describe them. The plugin opens
  its own `httpx` connections **only** to the URLs in `servers_json`; read
  `plugin.py` before enabling — that is the whole transport, ~450 lines.
- Plain `http://` is refused for public hosts; loopback/private targets
  (self-hosted MCP servers on the same VPS) may use http.
- Redirects are not followed; a 404 after a session was established triggers
  one automatic re-initialize (expired `Mcp-Session-Id`).
- Responses are parsed as `application/json` and as `text/event-stream`
  (SSE reassembled). Server-initiated sampling/elicitation is out of scope
  in v1 — the stream closes once the tool result arrives.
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
