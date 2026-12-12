"""TarelGo AIA v0.4.4 — free plugin pack unit suite.

Covers the two bundled plugins added in v0.4.4 (kernel untouched —
Plugin API 1.2 surface only):

  - net-doctor     — DNS + TCP + TLS probes (certificate expiry days),
    system-vs-public resolver cross-check via a hand-rolled UDP A-query,
    LLM API liveness with the honest 401-still-reachable semantics,
    full patrol report; admin-configured hosts, subset-only params.
  - tarelgo-logs   — structured JSONL logging in the kernel-jailed data
    dir: write (level/tag filters, {text} interpolation), tail (min_level,
    tag), stats, rotation shift; no fs escape surface at all.

Interpreter integration: trees execute through actions.run_action with the
real dispatcher, so template rendering ({logs.text}, {report.text}) is
exercised end-to-end.

Run:  python3 tests/test_local_v044.py     (expect ALL GREEN)
"""
import http.server
import json
import os
import pathlib
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from unittest import mock

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v044-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_SERVICE_TOKEN"] = "unit-shared-token"
shutil.rmtree("/tmp/aia-v044-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v044-unit").mkdir(parents=True)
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


class Silent(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StubLLM(http.server.BaseHTTPRequestHandler):
    """LLM models-endpoint stub. STATUS: 200 | 401 | 500."""
    STATUS = 200

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b'{"data": []}' if self.STATUS == 200 else b'{"error": "nope"}'
        self.send_response(self.STATUS)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StubDNS(threading.Thread):
    """Minimal UDP DNS server answering every A query with one IP."""

    def __init__(self, ip_answer: str):
        super().__init__(daemon=True)
        self.ip_answer = ip_answer
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                return
            if len(data) < 18:
                continue
            i = 12
            while i < len(data) and data[i] != 0:
                i += 1 + data[i]
            qend = i + 5
            reply = (data[:2] + b"\x81\x80" + data[4:6] + b"\x00\x01"
                     + b"\x00\x00\x00\x00" + data[12:qend]
                     + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04"
                     + socket.inet_aton(self.ip_answer))
            try:
                self.sock.sendto(reply, addr)
            except OSError:
                return


SERVERS = []


def serve(handler) -> int:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    SERVERS.append(srv)
    return srv.server_address[1]


PLAIN_PORT = serve(Silent)
LLM_OK_PORT = serve(type("StubLLM_OK", (StubLLM,), {"STATUS": 200}))
LLM_401_PORT = serve(type("StubLLM_401", (StubLLM,), {"STATUS": 401}))
LLM_500_PORT = serve(type("StubLLM_500", (StubLLM,), {"STATUS": 500}))
DNS_GOOD = StubDNS("93.184.216.34"); DNS_GOOD.start()
DNS_EVIL = StubDNS("6.6.6.6"); DNS_EVIL.start()

# --- one self-signed TLS endpoint (openssl is present on any sane VPS) ---
TMP = pathlib.Path("/tmp/aia-v044-tls")
TMP.mkdir(exist_ok=True)
CERT, KEY = TMP / "cert.pem", TMP / "key.pem"
if not CERT.exists():
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(KEY), "-out", str(CERT), "-days", "30",
                    "-nodes", "-subj", "/CN=127.0.0.1"],
                   check=True, capture_output=True)
_tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Silent)
_tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
_tls_ctx.load_cert_chain(str(CERT), str(KEY))
_tls_srv.socket = _tls_ctx.wrap_socket(_tls_srv.socket, server_side=True)
_tls_srv.daemon_threads = True
threading.Thread(target=_tls_srv.serve_forever, daemon=True).start()
SERVERS.append(_tls_srv)
TLS_PORT = _tls_srv.server_address[1]

# ------------------------------------------------------------- boot kernel
print("v0.4.4 plugin pack — unit suite")

from aia import config, crypto, db  # noqa: E402
from aia.engine import actions, tree  # noqa: E402
from aia.plugins import manager, spec as spec_mod  # noqa: E402

check("config: VERSION is 0.4.5 or later", tuple(int(x) for x in config.VERSION.split(".")) >= (0, 4, 5), config.VERSION)
check("config: plugin api is 1.3",
      config.PLUGIN_API_VERSION == "1.3", config.PLUGIN_API_VERSION)

NEW = ["net-doctor", "tarelgo-logs"]
ALL9 = ["example-hello", "telegram-approval", "discord-approval",
        "mcp-bridge", "text-guard", "searxng-search", "files-io",
        "net-doctor", "tarelgo-logs"]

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
manager.startup()
discovered = manager.discover()
ok_disc = {r["name"]: r["ok"] for r in discovered}
check("discover: 9 bundled manifests found", len(discovered) == 9,
      ", ".join(sorted(ok_disc)))

manager.set_config_values("net-doctor", {"hosts": "127.0.0.1"})
for name in NEW:
    ok, msg = manager.enable(name)
    check(f"enable: {name}", ok, msg)

PLUGIN_ACTIONS = ["net_probe", "net_dns_check", "llm_ping", "net_report",
                  "log_event", "log_mark", "log_tail", "log_stats"]
check("registry: all 8 new plugin actions dispatched",
      all(a in actions.DISPATCH for a in PLUGIN_ACTIONS))
check("dry-run: availability is live after load",
      all(actions.availability(a) == (True, "") for a in PLUGIN_ACTIONS))

ND = manager._loaded["net-doctor"].module
LOGS = manager._loaded["tarelgo-logs"].module


def run(act, params, ctx):
    return actions.run_action(act, params, ctx)


def fresh_ctx(llm=""):
    return {"agent_id": 1, "agent_name": "Writer-01", "endpoint": None,
            "facts": {}, "acts": [], "tokens_used": 0, "provider_trace": [],
            "llm_output": llm, "read_text": "", "vars": {},
            "run_id": 7, "task_id": 1}


# ---------------------------------------------------------------- net-doctor
print("net-doctor")

ctx = fresh_ctx()
ok, msg = run("net_probe", {"port": PLAIN_PORT, "tls": "0"}, ctx)
probe = (ctx.get("vars") or {}).get("probe") or {}
rec = (probe.get("results") or [{}])[0]
check("probe: internal host tcp ok", ok and probe.get("up") == 1, msg)
check("probe: dns resolved loopback",
      rec.get("ips") and "127.0.0.1" in rec["ips"], str(rec.get("ips")))
check("probe: timings present",
      rec.get("dns_ms") is not None and rec.get("tcp_ms") is not None,
      f"{rec.get('dns_ms')}/{rec.get('tcp_ms')} ms")

ctx = fresh_ctx()
ok, msg = run("net_probe", {"port": TLS_PORT, "tls": "1"}, ctx)
rec = ((ctx.get("vars") or {}).get("probe") or {}).get("results", [{}])[0]
check("probe: tls handshake ok (unverified internal)", ok, msg)
check("probe: cert expiry ~30d parsed",
      rec.get("cert_days") is not None and 1 <= rec["cert_days"] <= 60,
      str(rec.get("cert_days")))
check("probe: tls_ms timed", rec.get("tls_ms") is not None,
      str(rec.get("tls_ms")))

# closed port -> clean DOWN verdict, plugin never degrades
ctx = fresh_ctx()
dead_port = free_port()  # bound and closed again — nothing listens
ok, msg = run("net_probe", {"port": dead_port, "tls": "0"}, ctx)
check("probe: dead port -> False with reason",
      not ok and "TCP" in msg, msg[:120])
row = db.one("SELECT status FROM plugins WHERE name='net-doctor'")
check("probe: probe failures never mark the plugin degraded",
      row and row["status"] == "loaded", row["status"] if row else "?")

ctx = fresh_ctx()
ok, msg = run("net_probe", {"hosts": "evil.example.net"}, ctx)
check("probe: unknown host subset refused",
      not ok and "unknown host" in msg and "127.0.0.1" in msg, msg[:120])

ctx = fresh_ctx()
manager.set_config_values("net-doctor", {"hosts": "127.0.0.1,example.test",
                                         "dns_servers": f"127.0.0.1:{DNS_GOOD.port}"})
with mock.patch(
        "socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                       ("93.184.216.34", 0))]):
    ok, msg = run("net_dns_check", {"hosts": "example.test"}, ctx)
dns = (ctx.get("vars") or {}).get("dns") or {}
res = (dns.get("results") or [{}])[0]
check("dns: system answer matches public resolver",
      ok and res.get("match") is True, msg)
check("dns: public ips carried",
      res.get("public") == ["93.184.216.34"], str(res.get("public")))

manager.set_config_values("net-doctor",
                          {"dns_servers": f"127.0.0.1:{DNS_EVIL.port}"})
ctx = fresh_ctx()
with mock.patch(
        "socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                       ("93.184.216.34", 0))]):
    ok, msg = run("net_dns_check", {"hosts": "example.test"}, ctx)
res = ((ctx.get("vars") or {}).get("dns") or {}).get("results", [{}])[0]
check("dns: poisoned resolver detected (mismatch -> False)",
      not ok and res.get("match") is False, msg[:120])
manager.set_config_values("net-doctor",
                          {"dns_servers": f"127.0.0.1:{DNS_GOOD.port}"})

manager.set_config_values("net-doctor", {"endpoints_json": json.dumps({
    "stub": f"http://127.0.0.1:{LLM_OK_PORT}/v1/models",
    "stub401": f"http://127.0.0.1:{LLM_401_PORT}/v1/models",
    "stub500": f"http://127.0.0.1:{LLM_500_PORT}/v1/models",
})})

ctx = fresh_ctx()
ok, msg = run("llm_ping", {"providers": "stub,stub401"}, ctx)
lp = (ctx.get("vars") or {}).get("llm_ping") or {}
check("llm_ping: 200 and keyless 401 both count as up",
      ok and lp.get("up") == 2, msg)
check("llm_ping: honest 'auth required' note", "not authenticated" in msg, msg)

ctx = fresh_ctx()
ok, msg = run("llm_ping", {"providers": "stub500"}, ctx)
check("llm_ping: 500 -> down with clean reason",
      not ok and "HTTP 500" in msg, msg[:120])

manager.set_secret("net-doctor", "llm_keys_json",
                   json.dumps({"stub401": "sk-bad-key"}))
ctx = fresh_ctx()
ok, msg = run("llm_ping", {"providers": "stub,stub401"}, ctx)
lp = (ctx.get("vars") or {}).get("llm_ping") or {}
res401 = next(r for r in lp["results"] if r["provider"] == "stub401")
check("llm_ping: key + 401 -> auth-failed, action False",
      not ok and res401["verdict"] == "auth-failed", msg[:120])
manager.set_secret("net-doctor", "llm_keys_json", "")

ctx = fresh_ctx()
ok, msg = run("llm_ping", {"providers": "nope"}, ctx)
check("llm_ping: unknown provider lists configured",
      not ok and "nope" in msg and "stub" in msg, msg[:120])

ctx = fresh_ctx()
manager.set_config_values("net-doctor", {"hosts": "127.0.0.1"})
ok, msg = run("net_report", {"port": PLAIN_PORT, "tls": "0",
                             "providers": "stub,stub401"}, ctx)
report = (ctx.get("vars") or {}).get("report") or {}
check("report: all green with default hosts (loopback only)",
      ok and report.get("ok") is True, msg)
check("report: text contains probe + llm sections",
      "net_report —" in report.get("text", "") and "stub" in report.get("text", ""),
      f"{len(report.get('text', ''))} chars")
check("template: kernel engine reads {report.text}",
      actions.render_template("{report.text}", ctx) == report["text"])

# ---------------------------------------------------------------- tarelgo-logs
print("tarelgo-logs")

ctx = fresh_ctx()
ok, msg = run("log_event", {"tag": "discourse", "level": "info",
                            "message": "posted reply to topic 118"}, ctx)
check("logs: info event written", ok and "logged" in msg, msg)
path = LOGS.CTX.data_path("events.jsonl")
first = json.loads(path.read_text().splitlines()[0])
check("logs: record fields complete",
      first["level"] == "info" and first["tag"] == "discourse"
      and first["agent"] == "Writer-01" and first["run_id"] == 7
      and "topic 118" in first["msg"], json.dumps(first, ensure_ascii=False))

ctx = fresh_ctx()
ok, msg = run("log_event", {"level": "debug", "message": "noisy"}, ctx)
check("logs: debug dropped while config level is info",
      ok and "dropped" in msg, msg)
lines = path.read_text().splitlines()
check("logs: debug did not reach the file", len(lines) == 1, str(len(lines)))

ctx = fresh_ctx()
ok, msg = run("log_event", {"level": "verbose", "message": "x"}, ctx)
check("logs: unknown level -> clean refusal", not ok and "unknown level" in msg, msg)
ctx = fresh_ctx()
ok, msg = run("log_event", {"tag": "!!", "message": "x"}, ctx)
check("logs: bad tag -> clean refusal", not ok and "bad tag" in msg, msg)
ctx = fresh_ctx()
ok, msg = run("log_event", {"message": ""}, ctx)
check("logs: empty message -> clean refusal",
      not ok and "message' is required" in msg, msg)
row = db.one("SELECT status FROM plugins WHERE name='tarelgo-logs'")
check("logs: bad params never mark the plugin degraded",
      row and row["status"] == "loaded", row["status"] if row else "?")

ctx = fresh_ctx(llm="published 2 articles")
ok, msg = run("log_mark", {}, ctx)
first2 = json.loads(path.read_text().splitlines()[-1])
check("logs: mark defaults tag+level and interpolates {text}",
      ok and first2["tag"] == "mark" and first2["level"] == "info"
      and "published 2 articles" in first2["msg"], msg)

run("log_event", {"tag": "payments", "level": "warn", "message": "quota 80%"},
    fresh_ctx())
run("log_event", {"tag": "payments", "level": "error", "message": "quota hit"},
    fresh_ctx())

ctx = fresh_ctx()
ok, msg = run("log_tail", {"n": 3}, ctx)
logs = (ctx.get("vars") or {}).get("logs") or {}
check("logs: tail returns last N with rendering",
      ok and logs.get("count") == 3 and "[payments]" in logs["text"], msg)
check("template: kernel engine reads {logs.text}",
      actions.render_template("{logs.text}", ctx) == logs["text"])

ctx = fresh_ctx()
ok, msg = run("log_tail", {"tag": "payments"}, ctx)
logs = (ctx.get("vars") or {}).get("logs") or {}
check("logs: tag filter selects only payments",
      ok and logs.get("count") == 2
      and all("[payments]" in l for l in logs["text"].splitlines()), msg)

ctx = fresh_ctx()
ok, msg = run("log_tail", {"min_level": "warn", "n": 100}, ctx)
logs = (ctx.get("vars") or {}).get("logs") or {}
tail_lines = logs["text"].splitlines()
check("logs: min_level=warn excludes info events",
      ok and all(("WARN" in l or "ERROR" in l) for l in tail_lines)
      and logs.get("count") == 2, msg)

ctx = fresh_ctx()
ok, msg = run("log_stats", {}, ctx)
st = ((ctx.get("vars") or {}).get("logs") or {}).get("stats") or {}
check("logs: stats counts by level",
      ok and st.get("by_level", {}).get("warn") == 1
      and st.get("by_level", {}).get("error") == 1
      and st.get("total") == 4, msg)
check("logs: stats top tags ordered",
      [t["tag"] for t in st.get("top_tags", [])][:1] == ["payments"],
      json.dumps(st.get("top_tags")))

# --- tree integration through the real dispatcher (before rotation,
# so the tail reads the events this suite just wrote) ---
chain_tree = {"op": "THEN", "items": [
    {"act": "log_mark", "params": {"message": "chain: {text}"}},
    {"act": "log_tail", "params": {"n": 1}},
]}
ictx = fresh_ctx(llm="nightly patrol finished green")
status, ok, trace, state = tree.execute(chain_tree, ictx, actions.run_action)
check("tree: mark -> tail chain runs green",
      status == "done" and ok, json.dumps(trace)[:160])
check("tree: {text} interpolation reached the log line",
      "nightly patrol finished green" in (ictx["vars"]["logs"]["text"]),
      ictx["vars"]["logs"]["text"][:90])

# --- rotation: direct unit call on the internal helper ---
base = LOGS.CTX.data_path("events.jsonl").parent
rot = base / "events.jsonl"
rot.write_text("\n".join(f'{{"ts":"t","level":"info","tag":"t{i}",'
                         f'"agent":"","run_id":null,"msg":"{i}"}}'
                         for i in range(12)) + "\n")
shifted = LOGS._rotate_if_needed(rot, max_bytes=200, max_files=3)
check("logs: rotation shifts active -> events.1",
      shifted and (base / "events.1.jsonl").exists()
      and not rot.exists(), str(shifted))
for i in range(12):
    LOGS._append_line(rot, json.dumps({"ts": "t", "level": "info",
                                       "tag": "x", "msg": "y" * 10}))
LOGS._rotate_if_needed(rot, max_bytes=200, max_files=3)
LOGS._rotate_if_needed(rot, max_bytes=200, max_files=3)
LOGS._rotate_if_needed(rot, max_bytes=200, max_files=3)
rotated_files = sorted(p.name for p in base.glob("events.*.jsonl"))
check("logs: rotation keeps at most max_files rotated copies",
      len(rotated_files) <= 3 and (base / "events.1.jsonl").exists(),
      ", ".join(rotated_files))

# --------------------------------------------------------------- wrap-up
DNS_GOOD.sock.close()
DNS_EVIL.sock.close()
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.4.4 plugin pack suite passed")
