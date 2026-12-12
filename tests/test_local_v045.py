"""TarelGo AIA v0.4.5 — MCP Gateway round unit suite.

Three fronts, one suite:

  - Plugin API 1.3 (kernel) — the tiny task/pride hooks: permissions.tasks
    and permissions.pride in the manifest, ctx.tasks_submit (REAL task rows
    + kernel-owned run threads, tree validator, per-plugin daily cap),
    ctx.tasks_status, ctx.pride_list. End-to-end: a submitted tree executes
    through the real runner and writes a tarelgo-logs record.
  - mcp-bridge v1.1 — the NEW stdio transport: a real subprocess stub MCP
    server (newline-delimited JSON-RPC), process reuse, respawn after
    death, honest spawn failures, url+command conflicts; plus a Streamable
    HTTP regression stub so the old transport stays green.
  - tarelgo-logs v1.1 — log_digest: window counting (old events stay out),
    level/tag filters, notable warn/error lines, size caps, calm windows,
    and a THEN tree that renders {logs.digest.text} for the daily
    tarelgo-logs -> Discourse digest.

Run:  python3 tests/test_local_v045.py     (expect ALL GREEN)
"""
import http.server
import json
import os
import pathlib
import shutil
import sys
import threading
import time

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v045-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_PLUGIN_TASKS_PER_DAY"] = "6"
shutil.rmtree("/tmp/aia-v045-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v045-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


# ------------------------------------------------------------ stub servers
class Silent(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StubHTTPMCP(http.server.BaseHTTPRequestHandler):
    """A tiny Streamable HTTP MCP server: initialize (session), ping,
    tools/call echo."""

    def log_message(self, *args):
        pass

    def _reply(self, code, obj, session=""):
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n).decode())
        method = req.get("method")
        rid = req.get("id")
        if method == "initialize":
            self._reply(200, {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "stub-http", "version": "0.1"}}},
                session="sess-1")
            return
        if method == "notifications/initialized":
            self._reply(202, None)
            return
        if method == "ping":
            self._reply(200, {"jsonrpc": "2.0", "id": rid, "result": {}})
            return
        if method == "tools/call":
            args = (req.get("params") or {}).get("arguments") or {}
            self._reply(200, {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "http-echo:" +
                             json.dumps(args, sort_keys=True)}],
                "isError": False}})
            return
        self._reply(200, {"jsonrpc": "2.0", "id": rid, "error": {
            "code": -32601, "message": "no such method"}})


STUB_MCP_TEXT = (
    "#!/usr/bin/env python3\n"
    "import json, sys\n"
    "print('boot noise on stdout must be dropped by the bridge', flush=True)\n"
    "for line in sys.stdin:\n"
    "    line = line.strip()\n"
    "    if not line:\n"
    "        continue\n"
    "    try:\n"
    "        req = json.loads(line)\n"
    "    except ValueError:\n"
    "        continue\n"
    "    if 'id' not in req:\n"
    "        continue\n"
    "    m = req.get('method')\n"
    "    if m == 'initialize':\n"
    "        res = {'protocolVersion': '2025-06-18',\n"
    "               'serverInfo': {'name': 'stub-stdio', 'version': '0.1'}}\n"
    "    elif m == 'ping':\n"
    "        res = {}\n"
    "    elif m == 'tools/list':\n"
    "        res = {'tools': [{'name': 'echo', 'description': 'echo tool'}]}\n"
    "    elif m == 'tools/call':\n"
    "        res = {'content': [{'type': 'text',\n"
    "               'text': 'echo:' + json.dumps(req['params']['arguments'])}],\n"
    "               'isError': False}\n"
    "    else:\n"
    "        req['error'] = {'code': -32601, 'message': 'no such method'}\n"
    "        print(json.dumps(req), flush=True)\n"
    "        continue\n"
    "    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}),\n"
    "          flush=True)\n")

TMPDIR = pathlib.Path("/tmp/aia-v045-stubs")
TMPDIR.mkdir(exist_ok=True)
STUB_MCP = TMPDIR / "stub_stdio_server.py"
STUB_MCP.write_text(STUB_MCP_TEXT)

_http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHTTPMCP)
_http_srv.daemon_threads = True
threading.Thread(target=_http_srv.serve_forever, daemon=True).start()
HTTP_MCP_PORT = _http_srv.server_address[1]

# ------------------------------------------------------------- boot kernel
print("v0.4.5 plugin round — unit suite")

from aia import config, db  # noqa: E402
from aia.engine import actions, tree  # noqa: E402
from aia.plugins import manager, spec as spec_mod  # noqa: E402
from aia.plugins.context import PermissionDenied, PluginContext  # noqa: E402

check("config: VERSION is 0.4.5", config.VERSION == "0.4.5", config.VERSION)
check("config: plugin api is 1.3",
      config.PLUGIN_API_VERSION == "1.3", config.PLUGIN_API_VERSION)
check("config: task cap env honored",
      config.PLUGIN_TASKS_PER_DAY == 6, str(config.PLUGIN_TASKS_PER_DAY))
check("config: task name cap constant",
      config.PLUGIN_TASK_NAME_CAP == 120, str(config.PLUGIN_TASK_NAME_CAP))

BRIDGE_ACTIONS = ["mcp_ping", "mcp_tools", "mcp_call"]
LOG_ACTIONS = ["log_event", "log_mark", "log_tail", "log_stats", "log_digest"]

# ---------------------------------------------------------------- manifests
print("manifests")
for name, ver in (("mcp-bridge", "1.1.0"), ("tarelgo-logs", "1.1.0")):
    try:
        p = spec_mod.parse(config.PLUGINS_DIR / name / "plugin.yaml")
        check(f"manifest: {name} parses at {ver}",
              p["name"] == name and p["version"] == ver,
              f"{p.get('version')}")
    except spec_mod.PluginSpecError as exc:
        check(f"manifest: {name} parses", False, str(exc))

print("spec: API 1.3 permission surface")
SPEC_TMP = pathlib.Path("/tmp/aia-v045-spec")
SPEC_TMP.mkdir(exist_ok=True)
SYN = SPEC_TMP / "plugin.yaml"
SYN.write_text(
    "name: demo-x\nversion: 1.0.0\napi: \">=1.3\"\ndescription: d\n"
    "entry: plugin.py\npermissions:\n  tasks: true\n  pride: true\n"
    "actions: []\n")
try:
    parsed = spec_mod.parse(SYN)
    check("spec: tasks/pride permissions accepted",
          parsed["permissions"]["tasks"] and parsed["permissions"]["pride"],
          json.dumps(parsed["permissions"]))
except spec_mod.PluginSpecError as exc:
    check("spec: tasks/pride permissions accepted", False, str(exc))
SYN.write_text(SYN.read_text().replace("actions: []",
                                       "  root: true\nactions: []"))
try:
    spec_mod.parse(SYN)
    check("spec: unknown permission rejected", False, "accepted!")
except spec_mod.PluginSpecError as exc:
    check("spec: unknown permission rejected", True, str(exc)[:60])
SYN.write_text(SYN.read_text().replace("  root: true\n", "")
               .replace("tasks: true", 'tasks: "yes"'))
try:
    spec_mod.parse(SYN)
    check("spec: non-boolean tasks rejected", False, "accepted!")
except spec_mod.PluginSpecError as exc:
    check("spec: non-boolean tasks rejected", True, str(exc)[:60])

# ------------------------------------------------- discovery + enable
print("discovery & load")
manager.startup()
discovered = manager.discover()
check("discover: 9 bundled manifests found", len(discovered) == 9,
      ", ".join(sorted(r["name"] for r in discovered)))
NEW = ["mcp-bridge", "tarelgo-logs"]
for name in NEW:
    ok, msg = manager.enable(name)
    check(f"enable: {name}", ok, msg)
check("registry: all 5 tarelgo-logs actions dispatched",
      all(a in actions.DISPATCH for a in LOG_ACTIONS),
      ", ".join(a for a in LOG_ACTIONS if a not in actions.DISPATCH))

BR = manager._loaded["mcp-bridge"].module
LOGS = manager._loaded["tarelgo-logs"].module
events_path = LOGS.CTX.data_path("events.jsonl")

servers = {
    "stub": {"command": sys.executable, "args": [str(STUB_MCP)]},
    "stub-http": {"url": f"http://127.0.0.1:{HTTP_MCP_PORT}/mcp"},
}
manager.set_secret("mcp-bridge", "servers_json", json.dumps(servers))


def act(mod, name, params, run_ctx=None):
    return getattr(mod, name)(params, run_ctx or {"vars": {}})


# --------------------------------------------------- bridge: stdio (v1.1)
print("mcp-bridge: stdio transport")
ok, msg = act(BR, "action_mcp_ping", {"server": "stub"})
check("stdio: ping through a real subprocess",
      ok and "stub-stdio" in msg, msg[:90])
check("stdio: session reported (live process)",
      ok and "session yes" in msg, msg[:90])

ok, msg = act(BR, "action_mcp_tools", {"server": "stub"})
check("stdio: tools/list", ok and "echo" in msg, msg[:90])

rctx = {"vars": {}}
ok, msg = act(BR, "action_mcp_call",
              {"server": "stub", "tool": "echo", "arguments": {"x": 42}},
              rctx)
got = (rctx.get("vars") or {}).get("mcp", {}).get("text", "")
check("stdio: tools/call lands in {mcp.text}",
      ok and 'echo:{"x": 42}' in got, f"{msg[:60]} | text={got[:40]!r}")

p1 = BR._stdio_box("stub", servers["stub"])["proc"].pid
act(BR, "action_mcp_ping", {"server": "stub"})
p2 = BR._stdio_box("stub", servers["stub"])["proc"].pid
check("stdio: process reused across calls", p1 == p2, f"{p1} vs {p2}")

BR._PROCS["stub"]["proc"].terminate()
BR._PROCS["stub"]["proc"].wait(timeout=5)
time.sleep(0.2)
ok, msg = act(BR, "action_mcp_ping", {"server": "stub"})
p3 = BR._stdio_box("stub", servers["stub"])["proc"].pid
check("stdio: dead process respawns", ok and p3 != p1, f"new pid {p3}")

try:
    BR._rpc_call(servers["stub"], "stub", "no_such_method", {}, 5)
    check("stdio: unknown method -> clean JSON-RPC error", False, "no raise")
except ValueError as exc:
    check("stdio: unknown method -> clean JSON-RPC error",
          "-32601" in str(exc), str(exc)[:70])

servers["bad"] = {"command": "/no/such/binary-xyz"}
manager.set_secret("mcp-bridge", "servers_json", json.dumps(servers))
ok, msg = act(BR, "action_mcp_ping", {"server": "bad"})
check("stdio: spawn failure is a clean action result",
      not ok and "cannot spawn" in msg, msg[:80])

servers["conflict"] = {"url": "https://mcp.example.com/mcp",
                       "command": "/bin/true"}
manager.set_secret("mcp-bridge", "servers_json", json.dumps(servers))
try:
    BR._load_servers()
    check("stdio: url+command conflict rejected", False, "accepted!")
except ValueError as exc:
    check("stdio: url+command conflict rejected", True, str(exc)[:70])
servers.pop("conflict")
manager.set_secret("mcp-bridge", "servers_json", json.dumps(servers))

# ------------------------------------------- bridge: HTTP regression guard
print("mcp-bridge: Streamable HTTP still green")
ok, msg = act(BR, "action_mcp_ping", {"server": "stub-http"})
check("http: ping", ok and "stub-http" in msg, msg[:80])
rctx = {"vars": {}}
ok, msg = act(BR, "action_mcp_call",
              {"server": "stub-http", "tool": "echo", "arguments": {"q": 7}},
              rctx)
got = (rctx.get("vars") or {}).get("mcp", {}).get("text", "")
check("http: tools/call", ok and '"q": 7' in got, f"{msg[:60]} | {got[:40]!r}")

# --------------------------------------------------- tarelgo-logs digest
# (runs BEFORE the hook section: the hook e2e test writes its own event,
# and the digest assertions below want a known, isolated window)
print("tarelgo-logs: log_digest")
lctx = {"vars": {}}
act(LOGS, "action_log_event",
    {"level": "info", "tag": "patrol", "message": "morning patrol green"},
    lctx)
act(LOGS, "action_log_event",
    {"level": "warn", "tag": "mcpnet", "message": "tool 'search' slow once"},
    lctx)
act(LOGS, "action_log_event",
    {"level": "error", "tag": "discourse", "message": "post refused: 403"},
    lctx)
old_ts = time.strftime("%Y-%m-%dT%H:%M:%S",
                       time.localtime(time.time() - 25 * 3600))
with open(events_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"ts": old_ts, "level": "error", "tag": "old",
                         "agent": "", "run_id": None,
                         "msg": "ancient incident"}) + "\n")

lctx = {"vars": {}}
ok, msg = act(LOGS, "action_log_digest", {"hours": 24}, lctx)
d = lctx["vars"]["logs"]["digest"]
check("digest: 24h window counts only fresh events",
      ok and d["count"] == 3, msg[:80])
check("digest: by_level honest",
      d["by_level"] == {"info": 1, "warn": 1, "error": 1},
      json.dumps(d["by_level"]))
check("digest: notable lines carry warn+error",
      "403" in d["text"] and "slow once" in d["text"], d["text"][-120:])
check("digest: old events stay out", "ancient incident" not in d["text"], "")
check("digest: top tags listed", "patrol:1" in d["text"], "")

lctx = {"vars": {}}
act(LOGS, "action_log_digest", {"hours": 48}, lctx)
check("digest: wider window lets the old one back in",
      lctx["vars"]["logs"]["digest"]["count"] == 4, "")

lctx = {"vars": {}}
act(LOGS, "action_log_digest", {"hours": 24, "tag": "mcpnet"}, lctx)
check("digest: tag filter", lctx["vars"]["logs"]["digest"]["count"] == 1, "")

lctx = {"vars": {}}
ok, msg = act(LOGS, "action_log_digest",
              {"hours": 24, "min_level": "bogus"}, lctx)
check("digest: unknown min_level refused",
      not ok and "unknown min_level" in msg, msg[:70])

lctx = {"vars": {}}
act(LOGS, "action_log_digest", {"hours": 24, "max_chars": 200}, lctx)
check("digest: max_chars respected",
      len(lctx["vars"]["logs"]["digest"]["text"]) <= 200, "")

lctx = {"vars": {}}
act(LOGS, "action_log_digest", {"hours": 1, "tag": "nothing-here"}, lctx)
check("digest: calm window reads nicely",
      "calm" in lctx["vars"]["logs"]["digest"]["text"], "")

# --- the Discourse-digest tree: digest -> template -> publishable text
chain_tree = {"op": "THEN", "items": [
    {"act": "log_digest", "params": {"hours": 24,
                                     "title": "TarelGo AIA — daily report"}},
    {"act": "log_mark", "params": {"message": "DIGEST:{logs.digest.text}"}},
]}
ictx = {"agent_id": 1, "agent_name": "Writer-01", "endpoint": None,
        "facts": {}, "acts": [], "tokens_used": 0, "provider_trace": [],
        "llm_output": "", "read_text": "", "vars": {},
        "run_id": 7, "task_id": 1}
status, ok, trace, state = tree.execute(chain_tree, ictx, actions.run_action)
check("tree: digest -> template chain runs green",
      status == "done" and ok, json.dumps(trace)[:140])
mark_written = ""
for _ in range(30):
    now = events_path.read_text() if events_path.exists() else ""
    if "DIGEST:TarelGo AIA — daily report" in now:
        mark_written = now
        break
    time.sleep(0.1)
check("tree: {logs.digest.text} rendered into the next node",
      "DIGEST:TarelGo AIA — daily report" in mark_written
      and "403" in mark_written, mark_written[-160:])

# --------------------------------------- kernel hooks: tasks + pride (1.3)
print("Plugin API 1.3: tasks + pride hooks")
bare = PluginContext("bare-plugin", {})
try:
    bare.tasks_submit(1, "x", {"act": "notify_admin", "params": {}})
    check("hook: tasks_submit denied without permission", False, "allowed!")
except PermissionDenied as exc:
    check("hook: tasks_submit denied without permission", True, str(exc)[:60])
try:
    bare.pride_list()
    check("hook: pride_list denied without permission", False, "allowed!")
except PermissionDenied as exc:
    check("hook: pride_list denied without permission", True, str(exc)[:60])

db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) "
      "VALUES(?,?,?,?,?)",
      ["Hook-Aiki", "aiki", "active", 50, "v0.4.5 unit agent"])
db.ex("INSERT INTO agents(name,breed,status,daily_limit) VALUES(?,?,?,?)",
      ["Paused-Aiki", "aiki", "paused", 50])
AGENT = db.one("SELECT id FROM agents WHERE name='Hook-Aiki'")["id"]
PAUSED = db.one("SELECT id FROM agents WHERE name='Paused-Aiki'")["id"]

ctx = PluginContext("unit-plugin", {"tasks": True, "pride": True})
ok, msg = ctx.tasks_submit(999999, "ghost", {"act": "notify_admin", "params": {}})
check("hook: unknown agent refused", not ok and "not found" in msg, msg[:70])
ok, msg = ctx.tasks_submit(PAUSED, "nap", {"act": "notify_admin", "params": {}})
check("hook: paused agent refused", not ok and "paused" in msg, msg[:70])
ok, msg = ctx.tasks_submit(AGENT, "   ", {"act": "notify_admin", "params": {}})
check("hook: empty name refused", not ok and "name is required" in msg, msg[:70])
ok, msg = ctx.tasks_submit(AGENT, "bad", {"op": "THEN", "items": [
    {"act": "no_such_action_xyz", "params": {}}]})
check("hook: invalid tree refused by the kernel validator",
      not ok and "invalid action tree" in msg, msg[:70])

ok, msg = ctx.tasks_submit(AGENT, "hook smoke",
                           {"act": "notify_admin",
                            "params": {"message": "hello from API 1.3"}})
check("hook: valid submit accepted", ok and "#" in msg, msg[:80])
TASK_ID = int(str(msg).split("#")[1].split()[0])
row = db.one("SELECT * FROM tasks WHERE id=?", [TASK_ID])
check("hook: task row is REAL (kernel table)",
      bool(row) and row["name"] == "hook smoke" and row["binding_id"] is None,
      f"task #{TASK_ID}")

run_row = None
for _ in range(50):
    run_row = db.one("SELECT * FROM runs WHERE task_id=?", [TASK_ID])
    if run_row:
        break
    time.sleep(0.1)
check("hook: the run actually started (kernel-owned thread)",
      bool(run_row), f"run status {run_row['status'] if run_row else 'none'}")
time.sleep(0.3)
st = ctx.tasks_status(TASK_ID)
check("hook: tasks_status returns the run",
      st["ok"] and len(st["runs"]) >= 1, json.dumps(st)[:120])
st = ctx.tasks_status(424242)
check("hook: tasks_status unknown id -> ok False",
      not st["ok"] and "not found" in st["error"], st["error"][:60])
st = ctx.tasks_status("abc")
check("hook: tasks_status garbage id -> ok False",
      not st["ok"] and "bad task id" in st["error"], st["error"][:40])

roster = ctx.pride_list()
me = [r for r in roster if r["name"] == "Hook-Aiki"]
check("hook: pride_list carries the roster with task counts",
      bool(me) and me[0]["breed"] == "aiki"
      and me[0]["active_tasks"] >= 1, json.dumps(me[:1])[:100])

# --- end-to-end: submitted tree executes through the real runner and the
# --- tarelgo-logs action (kernel hook -> runner -> plugin action chain)
before = events_path.read_text() if events_path.exists() else ""
ok, msg = ctx.tasks_submit(
    AGENT, "e2e log write",
    {"act": "log_event", "params": {"level": "info", "tag": "hooktest",
                                    "message": "submitted via the 1.3 hook"}})
check("hook: e2e submit accepted", ok, msg[:80])
E2E_TASK = int(str(msg).split("#")[1].split()[0])
written = ""
for _ in range(50):
    now = events_path.read_text() if events_path.exists() else ""
    if "submitted via the 1.3 hook" in now and len(now) > len(before):
        written = now
        break
    time.sleep(0.1)
rec_ok = any("hooktest" in ln and "submitted via the 1.3 hook" in ln
             for ln in written.splitlines() if ln)
check("hook: submitted tree RAN and wrote a tarelgo-logs record",
      rec_ok, f"task #{E2E_TASK}")

# --- daily cap: own plugin name, cap is 6 (env above)
cap_ctx = PluginContext("cap-plugin", {"tasks": True})
cap_tree = {"act": "notify_admin", "params": {"message": "cap probe"}}
results = [cap_ctx.tasks_submit(AGENT, f"cap {i}", cap_tree)[0]
           for i in range(6)]
ok6, msg6 = cap_ctx.tasks_submit(AGENT, "cap 7", cap_tree)
check("hook: per-plugin daily cap enforced (6 ok, 7th refused)",
      all(results) and not ok6 and "daily task cap reached" in msg6,
      f"{sum(results)}/6 + {msg6[:50]}")

# --------------------------------------------------------------- wrap-up
BR._stdio_stop_all()
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.4.5 plugin round suite passed")
