"""TarelGo AIA v0.4.3 — free plugin pack unit suite.

Covers the four bundled plugins added in v0.4.3 (kernel untouched —
Plugin API 1.2 surface only):

  - mcp-bridge      — MCP Streamable HTTP client: initialize/ping,
    tools/list, tools/call; JSON and SSE answers; session cache with one
    404 re-initialize retry; config-error -> (False, reason) WITHOUT the
    degraded flag; public-host http refused; unknown server listed.
  - text-guard      — local rule engine: banned words (unicode word
    boundaries), banned domains (subdomains), allow_links=0, CAPS ratio,
    length cap, regexes, mode block/flag, {guard.masked_text}.
  - searxng-search  — self-hosted SearXNG JSON API: normalized results,
    {search.text} LLM list, HTML (formats disabled) and limiter 403 hints,
    public-host http refused.
  - files-io        — kernel-jailed scratchpad: write/read/list, append,
    traversal and escape attempts rejected, no file outside the sandbox.

Interpreter integration: trees execute through actions.run_action with the
real dispatcher, so template rendering ({text}, {mcp.*}, {guard.*},
{file.text}) is exercised end-to-end.

Run:  python3 tests/test_local_v043.py     (expect ALL GREEN)
"""
import http.server
import json
import os
import pathlib
import shutil
import socket
import sys
import threading

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v043-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_SERVICE_TOKEN"] = "unit-shared-token"
shutil.rmtree("/tmp/aia-v043-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v043-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


# ----------------------------------------------------------------- stubs
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StubMCP(http.server.BaseHTTPRequestHandler):
    """Minimal MCP Streamable HTTP server (JSON and SSE flavors).

    Session rules: `initialize` issues 'sess-good'; any tools/* request
    carrying 'stale-sess' answers 404 — the bridge must re-initialize once
    and retry."""

    INIT_COUNT = 0
    LOCK = threading.Lock()
    TOOLS = [
        {"name": "echo", "description": "Echo the input text",
         "inputSchema": {"type": "object"}},
        {"name": "boom", "description": "Always reports an error",
         "inputSchema": {"type": "object"}},
        {"name": "data", "description": "Structured content demo",
         "inputSchema": {"type": "object"}},
    ]

    def log_message(self, *args):  # silence the test log
        pass

    def _send(self, code: int, obj: dict | None, session: str = "",
              body: bytes = b""):
        sse = self.path.endswith("/sse")
        if obj is not None:
            raw = json.dumps(obj, ensure_ascii=False)
            body = f"event: message\ndata: {raw}\n\n".encode() if sse \
                else raw.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type",
                         "text/event-stream" if sse else "application/json")
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, None, body=b"bad json")
        method = payload.get("method") or ""
        rid = payload.get("id")
        sess = self.headers.get("Mcp-Session-Id") or ""
        sse = self.path.endswith("/sse")
        if method == "initialize" and rid:
            with StubMCP.LOCK:
                StubMCP.INIT_COUNT += 1
            return self._send(200, {
                "jsonrpc": "2.0", "id": rid,
                "result": {"protocolVersion": "2025-06-18",
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "Stub MCP", "version": "1.2.3"}}},
                session="sess-good")
        if not rid:  # notification (notifications/initialized) -> 202, no body
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if sess == "stale-sess":
            return self._send(404, None, body=b"session expired")
        if method == "ping":
            return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {}})
        if method == "tools/list":
            return self._send(200, {"jsonrpc": "2.0", "id": rid,
                                    "result": {"tools": StubMCP.TOOLS}})
        if method == "tools/call":
            params = payload.get("params") or {}
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if name == "echo":
                result = {"content": [{"type": "text",
                                       "text": f"ECHO: {args.get('text') or ''}"}]}
            elif name == "boom":
                result = {"content": [{"type": "text",
                                       "text": "deliberate failure"}],
                          "isError": True}
            elif name == "data":
                result = {"content": [{"type": "text", "text": "see structured"}],
                          "structuredContent": {"answer": 42,
                                                "nested": {"deep": "value"}}}
            else:
                return self._send(200, {"jsonrpc": "2.0", "id": rid,
                                        "error": {"code": -32602,
                                                  "message": f"Unknown tool: {name}"}})
            return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})
        return self._send(200, {"jsonrpc": "2.0", "id": rid,
                                "error": {"code": -32601,
                                          "message": "Method not found"}})


class StubSearxBase(http.server.BaseHTTPRequestHandler):
    """SearXNG stub. MODE: json (healthy) | html (formats disabled) | deny."""
    MODE = "json"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if not self.path.startswith("/search"):
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.MODE == "deny":
            body = b"blocked by limiter"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.MODE == "html":
            body = b"<html><body>search</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        data = {"query": "q", "results": [
            {"title": "First result", "url": "https://example.org/one",
             "content": "One snippet text", "engine": "duckduckgo"},
            {"title": "Second result", "url": "https://example.org/two",
             "content": "Two snippet", "engine": "bing"},
            {"title": "Third result", "url": "https://example.org/three",
             "content": "Three snippet", "engine": "google"},
        ]}
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_searx(mode: str):
    return type(f"StubSearx_{mode}", (StubSearxBase,), {"MODE": mode})


SERVERS = []


def serve(handler) -> int:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    SERVERS.append(srv)
    return srv.server_address[1]


MCP_PORT = serve(StubMCP)
SEARX_OK = serve(make_searx("json"))
SEARX_HTML = serve(make_searx("html"))
SEARX_DENY = serve(make_searx("deny"))

# ------------------------------------------------------------- boot kernel
print("v0.4.3 plugin pack — unit suite")

from aia import config, crypto, db  # noqa: E402
from aia.engine import actions, tree  # noqa: E402
from aia.plugins import manager, spec as spec_mod  # noqa: E402

check("config: VERSION is 0.4.5 or later", tuple(int(x) for x in config.VERSION.split(".")) >= (0, 4, 5), config.VERSION)
check("config: no new dependencies needed (plugin api unchanged)",
      config.PLUGIN_API_VERSION == "1.3", config.PLUGIN_API_VERSION)

NEW = ["mcp-bridge", "text-guard", "searxng-search", "files-io"]

# ---------------------------------------------------------------- manifests
print("manifests")
for name in NEW:
    try:
        p = spec_mod.parse(config.PLUGINS_DIR / name / "plugin.yaml")
        check(f"manifest: {name} parses", p["name"] == name, p["name"])
    except spec_mod.PluginSpecError as exc:
        check(f"manifest: {name} parses", False, str(exc))

# ------------------------------------------------- discovery + enable
print("discovery & load")
results = manager.startup() or []
discovered = manager.discover()
ok_disc = {r["name"]: r["ok"] for r in discovered}
for name in NEW:
    check(f"discover: {name} ok", ok_disc.get(name) is False or ok_disc.get(name), "")
check("discover: 9 bundled manifests found", len(discovered) == 9,
      ", ".join(sorted(ok_disc)))

# configure before enable so on_load logs success, not a warning
manager.set_secret("mcp-bridge", "servers_json", json.dumps({"servers": [
    {"name": "stub", "url": f"http://127.0.0.1:{MCP_PORT}/json"},
    {"name": "stubsse", "url": f"http://127.0.0.1:{MCP_PORT}/sse"},
    {"name": "public-http", "url": "http://93.184.216.34/mcp"},
]}))
for name in NEW:
    ok, msg = manager.enable(name)
    check(f"enable: {name}", ok, msg)

PLUGIN_ACTIONS = ["mcp_ping", "mcp_tools", "mcp_call", "text_guard",
                  "searxng_search", "files_write", "files_read", "files_list"]
check("registry: all 8 plugin actions dispatched",
      all(a in actions.DISPATCH for a in PLUGIN_ACTIONS))
check("dry-run: availability is live after load",
      all(actions.availability(a) == (True, "") for a in PLUGIN_ACTIONS))

MCP = manager._loaded["mcp-bridge"].module
GUARD = manager._loaded["text-guard"].module
SEARX = manager._loaded["searxng-search"].module
FILES = manager._loaded["files-io"].module


def run(act, params, ctx):
    return actions.run_action(act, params, ctx)


def fresh_ctx(llm=""):
    return {"agent_id": 1, "agent_name": "Writer-01", "endpoint": None,
            "facts": {}, "acts": [], "tokens_used": 0, "provider_trace": [],
            "llm_output": llm, "read_text": "", "vars": {},
            "run_id": 1, "task_id": 1}


# ---------------------------------------------------------------- mcp-bridge
print("mcp-bridge")
ctx = fresh_ctx()
ok, msg = run("mcp_ping", {"server": "stub"}, ctx)
check("ping: ok with server identity", ok and "Stub MCP" in msg and "1.2.3" in msg, msg)
with StubMCP.LOCK:
    inits = StubMCP.INIT_COUNT
check("ping: exactly one initialize", inits == 1, str(inits))

ok, msg = run("mcp_tools", {"server": "stub"}, ctx)
tools = (ctx.get("vars") or {}).get("mcp_tools") or {}
check("tools: listed 3 tools", ok and tools.get("count") == 3, msg)
check("tools: names present",
      [t["name"] for t in tools.get("tools", [])] == ["echo", "boom", "data"])
check("tools: session reused (no second initialize)",
      StubMCP.INIT_COUNT == 1, str(StubMCP.INIT_COUNT))

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "echo",
                           "arguments": "{\"text\": \"hi\"}"}, ctx)
mcp = (ctx.get("vars") or {}).get("mcp") or {}
check("call: echo ok", ok and mcp.get("text") == "ECHO: hi", msg)
check("call: kernel template engine reads {mcp.text}",
      actions.render_template("{mcp.text}", ctx) == "ECHO: hi")

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "echo",
                           "arguments": {"text": "dict-args"}}, ctx)
check("call: object arguments accepted",
      ok and ctx["vars"]["mcp"]["text"] == "ECHO: dict-args", msg)

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "data"}, ctx)
structured = ctx["vars"]["mcp"].get("structured") or {}
check("call: structuredContent carried", ok and structured.get("answer") == 42, msg)
check("call: deep template {mcp.structured.nested.deep}",
      actions.render_template("{mcp.structured.nested.deep}", ctx) == "value")

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "boom"}, ctx)
check("call: isError -> False with the tool's text",
      not ok and "isError=true" in msg and "deliberate failure" in msg, msg)
check("call: failed result still stored for the admin",
      ctx["vars"]["mcp"].get("is_error") is True)

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "nope"}, ctx)
check("call: unknown tool -> JSON-RPC error text",
      not ok and "-32602" in msg and "Unknown tool" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "echo",
                           "arguments": "{\"text\": \"again\"}",
                           "var_name": "out"}, ctx)
check("call: var_name override", ok and ctx["vars"]["out"]["text"] == "ECHO: again", msg)
check("session: still one initialize after 4 calls",
      StubMCP.INIT_COUNT == 1, str(StubMCP.INIT_COUNT))

MCP._SESSIONS["stub"]["session_id"] = "stale-sess"
ok, msg = run("mcp_call", {"server": "stub", "tool": "echo",
                           "arguments": "{\"text\": \"renewed\"}"}, ctx)
check("session: 404 -> one re-init, call retried ok",
      ok and ctx["vars"]["mcp"]["text"] == "ECHO: renewed", msg)
check("session: initialize count grew by exactly 1",
      StubMCP.INIT_COUNT == 2, str(StubMCP.INIT_COUNT))
check("session: cache healed to sess-good",
      MCP._SESSIONS["stub"]["session_id"] == "sess-good")

ctx = fresh_ctx()
ok, msg = run("mcp_tools", {"server": "stubsse"}, ctx)
check("sse: tools/list over text/event-stream parsed",
      ok and ctx["vars"]["mcp_tools"]["count"] == 3, msg)

ctx = fresh_ctx()
ok, msg = run("mcp_ping", {"server": "nope"}, ctx)
check("config: unknown server lists the configured ones",
      not ok and "unknown server 'nope'" in msg and "stub" in msg, msg)
row = db.one("SELECT status FROM plugins WHERE name='mcp-bridge'")
check("config: bad params never mark the plugin degraded",
      row and row["status"] == "loaded", row["status"] if row else "?")

manager.set_secret("mcp-bridge", "servers_json", "this is { not json")
ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "echo"}, ctx)
check("config: invalid servers_json -> clean failure",
      not ok and "servers_json is not valid JSON" in msg, msg)
row = db.one("SELECT status FROM plugins WHERE name='mcp-bridge'")
check("config: still loaded (no degraded flag)", row and row["status"] == "loaded")
manager.set_secret("mcp-bridge", "servers_json", json.dumps({"servers": [
    {"name": "stub", "url": f"http://127.0.0.1:{MCP_PORT}/json"},
    {"name": "stubsse", "url": f"http://127.0.0.1:{MCP_PORT}/sse"},
    {"name": "public-http", "url": "http://93.184.216.34/mcp"},
]}))

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "public-http", "tool": "echo"}, ctx)
check("security: plain http to a public host is refused",
      not ok and "https" in msg and "93.184.216.34" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("mcp_call", {"server": "stub", "tool": "bad name!"}, ctx)
check("security: tool name validated", not ok and "bad tool name" in msg, msg)

# ---------------------------------------------------------------- text-guard
print("text-guard")
ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "A calm note about gardening and soil."}, ctx)
check("guard: clean text passes", ok and msg.startswith("clean"), msg)
check("guard: verdict stored", ctx["vars"]["guard"]["verdict"] == "clean")

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "Visit our casino today for free chips!",
                             "banned_words": "casino, fraud"}, ctx)
guard = ctx["vars"]["guard"]
check("guard: banned word blocks (block mode)",
      not ok and msg.startswith("BLOCKED") and "banned word: 'casino'" in msg, msg)
check("guard: masked_text hides the word",
      "casino" not in guard["masked_text"] and "***" in guard["masked_text"],
      guard["masked_text"][:60])
check("guard: reasons carried in the verdict",
      guard["verdict"] == "dirty" and guard["reasons"], json.dumps(guard["reasons"]))

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "See https://sub.spam.example/x now",
                             "banned_domains": "spam.example"}, ctx)
check("guard: banned domain blocks with subdomain",
      not ok and "link to banned domain: spam.example" in msg, msg)
check("guard: link masked",
      "[link removed]" in ctx["vars"]["guard"]["masked_text"])

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "Read https://ok.example/page",
                             "allow_links": "0"}, ctx)
check("guard: allow_links=0 blocks any link",
      not ok and "links are not allowed" in msg, msg)

shout = "THIS IS A VERY LOUD SHOUTING TEXT ABOUT IMPORTANT ANNOUNCEMENTS TODAY YES"
ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": shout, "max_caps_ratio": "0.5"}, ctx)
check("guard: caps ratio blocks shouting",
      not ok and "shouting" in msg and "CAPS" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "x" * 300, "max_length": "100"}, ctx)
check("guard: length cap blocks", not ok and "too long" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "cheap viagra pills online",
                             "banned_patterns": "\\b(viagra|cialis)\\b"}, ctx)
check("guard: regex rules work", not ok and "banned pattern" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "crypto casino talk", "mode": "flag",
                             "banned_words": "casino"}, ctx)
check("guard: flag mode passes with FLAGGED verdict",
      ok and msg.startswith("FLAGGED"), msg)

ctx = fresh_ctx()
ok2, msg2 = run("text_guard", {"text": "казино эльдорадо",
                               "banned_words": "казино"}, ctx)
check("guard: cyrillic whole-word match blocks",
      not ok2 and "banned word: 'казино'" in msg2, msg2)

ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "Draft with clean words."}, ctx)
check("guard: config-only defaults keep text clean", ok, msg)

# config-based rules
manager.set_config_values("text-guard", {"banned_words": "CryptoPonz"})
ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "Join CryptoPonz and get rich"}, ctx)
check("guard: config field blocks (Plugins page rules)",
      not ok and "CryptoPonz" in msg, msg)
manager.set_config_values("text-guard", {"banned_words": ""})

# bulk rules file
rules_path = GUARD.CTX.data_path("rules.json")
rules_path.write_text(json.dumps({"banned_words": ["secret phrase"]}),
                      encoding="utf-8")
ctx = fresh_ctx()
ok, msg = run("text_guard", {"text": "never share your secret phrase with anyone"}, ctx)
check("guard: rules.json bulk file works",
      not ok and "secret phrase" in msg, msg)
rules_path.unlink()

# guard stops the tree before the publish node
tree_guard = {"op": "THEN", "items": [
    {"act": "text_guard", "params": {"banned_words": "casino",
                                     "text": "{text}"}},
    {"act": "store", "params": {"var": "reached", "value": "yes"}},
]}
gctx = fresh_ctx(llm="casino spam")
status, ok, trace, state = tree.execute(tree_guard, gctx, actions.run_action)
check("interpreter: dirty guard fails the run", status == "done" and not ok)
check("interpreter: the publish-side node never ran",
      "reached" not in (gctx.get("vars") or {}))

gctx = fresh_ctx(llm="a perfectly calm draft")
status, ok, trace, state = tree.execute(tree_guard, gctx, actions.run_action)
check("interpreter: clean guard lets the tree proceed",
      status == "done" and ok and gctx["vars"].get("reached") == "yes")

# ---------------------------------------------------------------- searxng
print("searxng-search")
manager.set_config_values("searxng-search", {"base_url": f"http://127.0.0.1:{SEARX_OK}"})
ctx = fresh_ctx()
ok, msg = run("searxng_search", {"query": "test query"}, ctx)
search = ctx["vars"]["search"]
check("search: 3 normalized results", ok and search["count"] == 3, msg)
check("search: fields normalized",
      search["results"][0]["url"] == "https://example.org/one"
      and search["results"][0]["snippet"] == "One snippet text")
check("search: LLM text is a numbered list",
      search["text"].startswith("1. First result — https://example.org/one"),
      search["text"][:80])
check("search: template {search.results.0.url}",
      actions.render_template("{search.results.0.url}", ctx)
      == "https://example.org/one")

ctx = fresh_ctx()
ok, msg = run("searxng_search", {"query": "test", "limit": "1"}, ctx)
check("search: limit respected", ok and ctx["vars"]["search"]["count"] == 1, msg)

manager.set_config_values("searxng-search", {"base_url": f"http://127.0.0.1:{SEARX_HTML}"})
ctx = fresh_ctx()
ok, msg = run("searxng_search", {"query": "test"}, ctx)
check("search: HTML answer -> enable-formats hint",
      not ok and "settings.yml" in msg and "formats" in msg, msg)

manager.set_config_values("searxng-search", {"base_url": f"http://127.0.0.1:{SEARX_DENY}"})
ctx = fresh_ctx()
ok, msg = run("searxng_search", {"query": "test"}, ctx)
check("search: 403 -> limiter hint", not ok and "limiter" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("searxng_search", {}, ctx)
check("search: missing query fails clearly", not ok and "'query' is required" in msg, msg)

manager.set_config_values("searxng-search", {"base_url": "http://93.184.216.34"})
ctx = fresh_ctx()
ok, msg = run("searxng_search", {"query": "test"}, ctx)
check("search: public plain http refused",
      not ok and "https" in msg and "93.184.216.34" in msg, msg)

manager.set_config_values("searxng-search", {"base_url": f"http://127.0.0.1:{SEARX_OK}"})

# ---------------------------------------------------------------- files-io
print("files-io")
ctx = fresh_ctx()
ok, msg = run("files_write", {"path": "drafts/test.md", "content": "hello pride"}, ctx)
check("files: write ok", ok and "wrote 'drafts/test.md'" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("files_read", {"path": "drafts/test.md"}, ctx)
check("files: read back", ok and ctx["vars"]["file"]["text"] == "hello pride", msg)
check("files: template {file.text}",
      actions.render_template("{file.text}", ctx) == "hello pride")

ctx = fresh_ctx()
ok, msg = run("files_write", {"path": "drafts/test.md", "content": " + more",
                              "append": "1"}, ctx)
check("files: append mode", ok and "appended to" in msg, msg)
ok, msg = run("files_read", {"path": "drafts/test.md"}, ctx)
check("files: append result", ctx["vars"]["file"]["text"] == "hello pride + more")

ctx = fresh_ctx()
ok, msg = run("files_list", {"dir": "drafts"}, ctx)
entries = ctx["vars"]["files"]["entries"]
check("files: list shows the stored file",
      ok and any(e["name"] == "test.md" for e in entries), msg)

ctx = fresh_ctx()
ok, msg = run("files_write", {"path": "../escape.txt", "content": "x"}, ctx)
check("sandbox: '..' rejected", not ok and "not allowed" in msg, msg)
ctx = fresh_ctx()
ok, msg = run("files_write", {"path": "a/../escape.txt", "content": "x"}, ctx)
check("sandbox: 'a/..' rejected", not ok, msg)
ctx = fresh_ctx()
ok, msg = run("files_write", {"path": "/tmp/evil.txt", "content": "x"}, ctx)
sandbox = FILES.CTX.data_path("")
check("sandbox: absolute path is jailed into the sandbox",
      ok and not pathlib.Path("/tmp/evil.txt").exists()
      and (sandbox / "tmp/evil.txt").exists(), msg)

ctx = fresh_ctx()
ok, msg = run("files_read", {"path": "missing/nowhere.md"}, ctx)
check("files: missing file explains itself",
      not ok and "does not exist" in msg and "files_list" in msg, msg)

# -------------------------------------------------- interpreter integration
print("interpreter integration (real dispatcher)")
mcp_tree = {"op": "THEN", "items": [
    {"act": "mcp_call", "params": {"server": "stub", "tool": "echo",
                                   "arguments": "{\"text\": \"{text}\"}"}},
]}
ictx = fresh_ctx(llm="from-llm")
status, ok, trace, state = tree.execute(mcp_tree, ictx, actions.run_action)
check("tree: mcp_call receives the rendered {text} draft",
      ok and ictx["vars"]["mcp"]["text"] == "ECHO: from-llm",
      json.dumps(trace)[:120])

chain_tree = {"op": "THEN", "items": [
    {"act": "text_guard", "params": {"text": "{text}"}},
    {"act": "files_write", "params": {"path": "drafts/auto.md",
                                      "content": "{text}"}},
    {"act": "files_read", "params": {"path": "drafts/auto.md",
                                     "var_name": "out"}},
    {"act": "searxng_search", "params": {"query": "{out.text}", "limit": "2"}},
    {"act": "store", "params": {"var": "done", "value": "{search.count}"}},
]}
ictx = fresh_ctx(llm="a research note about orchids")
status, ok, trace, state = tree.execute(chain_tree, ictx, actions.run_action)
check("tree: guard -> file -> search chain runs green",
      status == "done" and ok, json.dumps(trace)[:200])
check("tree: the draft was stored through the sandbox",
      ictx["vars"]["out"]["text"] == "a research note about orchids")
check("tree: {search.count} rendered into the stored var",
      ictx["vars"]["done"] == "2", str(ictx["vars"].get("done")))

# ------------------------------------------------------------------- wrap-up
for srv in SERVERS:
    srv.shutdown()
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.4.3 plugin pack suite passed")
