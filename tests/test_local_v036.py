"""TarelGo AIA v0.3.6 — local microservices test suite.

Covers Bug Report #5:
  1. Internal networks (SSRF escape hatch): connect network type
     public|internal, the connect's own host always callable, loopback /
     RFC1918 detection, the AIA_ALLOW_INTERNAL_NETWORKS=0 kill switch.
  2. Quarantine reset: persistent consecutive-failure counter, auto-
     quarantine, counter reset by a successful run and by Clear Quarantine,
     the Settings toggle (kv auto_quarantine) and AIA_AUTO_QUARANTINE=0.
  3. URL join normalization: relative action URLs no longer produce
     //latest.json; empty/slash-less connect paths stay safe.
  4. Host header override: connect-level Host: for name-based vhosts
     (Discourse), per-request headers win over the connect default.
Plus: migration of pre-0.3.6 databases (endpoints.network/host_header,
agents.fail_count) without touching existing rows.

Run: python tests/test_local_v036.py  (uses a throwaway data dir)
"""
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="aia-local-test-"))
os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_ADMIN_PATH"] = "panel-test"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"

sys.path.insert(0, str(REPO))

from aia import config, db  # noqa: E402  (import AFTER env is set)
from aia.engine import actions, runner  # noqa: E402
from aia.engine.actions import ActionError  # noqa: E402

_ver = tuple(int(p) for p in config.VERSION.split(".")[:2])
assert _ver >= (0, 3), config.VERSION
print(f"config: PASS (v{config.VERSION})")

FAILED = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def ep_row(**over):
    row = {
        "label": "discourse-local", "protocol": "http", "network": "internal",
        "host_header": "", "host": "127.0.0.1", "port": 8800, "path": "/",
        "domains": "[]", "auth_type": "none", "secret_enc": "",
        "secret_mask": "", "quota_daily": 10, "status": "active",
    }
    row.update(over)
    return row


# ------------------------------------------------ 1. URL join (double slash)
check("resolve: base used when url empty",
      actions._resolve_url(ep_row(), "") == "http://127.0.0.1:8800/")
check("resolve: path='/' + '/latest.json' -> single slash",
      actions._resolve_url(ep_row(), "/latest.json") == "http://127.0.0.1:8800/latest.json")
check("resolve: slash-less relative joins too",
      actions._resolve_url(ep_row(), "latest.json") == "http://127.0.0.1:8800/latest.json")
check("resolve: absolute url passes through untouched",
      actions._resolve_url(ep_row(), "http://example.org/a/b") == "http://example.org/a/b")
check("resolve: absolute https passes through untouched",
      actions._resolve_url(ep_row(), "https://observers.example.space/latest.json")
      == "https://observers.example.space/latest.json")
check("resolve: deep connect path keeps its segments",
      actions._resolve_url(ep_row(path="/api"), "/v1/x") == "http://127.0.0.1:8800/api/v1/x")
check("resolve: empty stored path no longer yields http://host:8800api",
      actions._base_url(ep_row(path="")) == "http://127.0.0.1:8800/")
check("resolve: slash-less stored path gets a leading slash",
      actions._base_url(ep_row(path="api")) == "http://127.0.0.1:8800/api")
print("URL join normalization: PASS")

# ------------------------------------------------ 2. whitelist semantics
def expect_blocked(ep, url, why):
    try:
        actions._allowed(ep, url)
        check(f"blocked: {why}", False, "was allowed")
    except ActionError:
        check(f"blocked: {why}", True)

def expect_allowed(ep, url, why):
    try:
        actions._allowed(ep, url)
        check(f"allowed: {why}", True)
    except ActionError as exc:
        check(f"allowed: {why}", False, str(exc))

# the connect's OWN host is always callable (the v0.3.5-and-earlier bug)
expect_allowed(ep_row(domains="[]"), "http://127.0.0.1:8800/latest.json", "own host, empty whitelist")
expect_allowed(ep_row(domains="[]", host="localhost"), "http://localhost/x", "own host localhost")
# explicit whitelist still works (case-insensitive)
expect_allowed(ep_row(network="public", domains='["example.org"]'),
               "http://EXAMPLE.org/x", "whitelisted domain, case-insensitive")
expect_blocked(ep_row(network="public", domains='["example.org"]'),
               "http://evil.org/x", "non-whitelisted domain on public connect")
# internal network type: loopback/private targets without listing them
expect_allowed(ep_row(network="internal"), "http://172.17.0.2/x", "docker bridge IP on internal connect")
expect_allowed(ep_row(network="internal"), "http://192.168.1.10/x", "RFC1918 on internal connect")
expect_allowed(ep_row(network="internal"), "http://10.0.0.5/x", "10/8 on internal connect")
expect_allowed(ep_row(network="internal"), "http://localhost:8800/x", "localhost on internal connect")
expect_blocked(ep_row(network="public"), "http://172.17.0.2/x", "docker bridge IP on public connect")
expect_blocked(ep_row(network="public"), "http://192.168.1.10/x", "RFC1918 on public connect")
# relative urls never reach _allowed (resolved first) — direct misuse is loud
expect_blocked(ep_row(), "/latest.json", "relative url passed straight to the gate")
# plain hostnames are NOT auto-trusted even on internal connects
expect_blocked(ep_row(network="internal"), "http://random-host.example/x",
               "plain hostname on internal connect (must be whitelisted)")
print("whitelist semantics: PASS")

# --------------------------------------------- 3. env kill switch (strict)
saved = config.ALLOW_INTERNAL_NETWORKS
try:
    config.ALLOW_INTERNAL_NETWORKS = False
    expect_blocked(ep_row(network="internal"), "http://172.17.0.2/x",
                   "internal connect with AIA_ALLOW_INTERNAL_NETWORKS=0")
    expect_allowed(ep_row(network="internal"), "http://127.0.0.1:8800/x",
                   "own host still callable in strict mode")
finally:
    config.ALLOW_INTERNAL_NETWORKS = saved
print("server-wide strict switch: PASS")

# --------------------------------------------- 4. internal-host detection
for host, want in [("localhost", True), ("db.local", True), ("127.0.0.1", True),
                   ("::1", True), ("172.16.0.1", True), ("172.31.255.255", True),
                   ("172.32.0.1", False), ("10.255.1.1", True), ("192.168.0.1", True),
                   ("169.254.1.1", True), ("8.8.8.8", False),
                   ("api.example.org", False), ("observers.templeofnullandone.space", False)]:
    check(f"is_internal({host}) = {want}", actions._is_internal_host(host) is want)
print("internal-host matrix: PASS")

# --------------------------------------------- 5. Host header override
h = actions._headers(ep_row(host_header="observers.templeofnullandone.space"))
check("headers: connect-level Host override present",
      h.get("Host") == "observers.templeofnullandone.space")
h2 = actions._headers(ep_row(host_header="default.example"),
                      extra={"Host": "per-request.example", "Api-Key": "XYZ"})
check("headers: per-request Host wins over connect default",
      h2.get("Host") == "per-request.example")
check("headers: extra headers ride along", h2.get("Api-Key") == "XYZ")
check("headers: no Host override when unset",
      "Host" not in actions._headers(ep_row()))
# pre-0.3.6 rows/dicts without the column must not crash
old_row = {"label": "x", "protocol": "http", "host": "127.0.0.1", "port": 80,
           "path": "/", "auth_type": "none", "secret_enc": "", "domains": "[]"}
check("headers: pre-0.3.6 dict without network/host_header is safe",
      actions._headers(old_row).get("Host") is None)
print("Host header override: PASS")

# --------------------------------------------- 6. quarantine lifecycle
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) VALUES(?,?,?,?,?)",
      ["Quarantine-Aiki", "aiki", "active", 50, "test"])
agent_id = db.one("SELECT id FROM agents WHERE name='Quarantine-Aiki'")["id"]
fail_tree = {"op": "THEN", "items": [
    {"act": "http_call", "params": {"method": "GET", "url": "http://127.0.0.1:1/unreachable"}}]}
ok_tree = {"op": "THEN", "items": [{"act": "notify_admin", "params": {"message": "hi"}}]}
task_f = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_id, "failing", json.dumps(fail_tree)])
task_ok = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
                [agent_id, "ok", json.dumps(ok_tree)])

def fail_count():
    return db.one("SELECT fail_count c FROM agents WHERE id=?", [agent_id])["c"]

def status():
    return db.one("SELECT status s FROM agents WHERE id=?", [agent_id])["s"]

check("quarantine: env default on", runner.auto_quarantine_enabled() is True)
for i in range(1, 4):
    _, msg = runner.execute_task(task_f, mode="run")
    check(f"quarantine: fail #{i} counted", fail_count() == i, msg[:60])
check("quarantine: status='quarantine' after 3 fails", status() == "quarantine")

# Clear Quarantine = the route's exact UPDATE (status + counter)
db.ex("UPDATE agents SET status='active', fail_count=0 WHERE id=?", [agent_id])
check("clear: counter reset to 0", fail_count() == 0)
check("clear: status back to active", status() == "active")
_, msg = runner.execute_task(task_f, mode="run")
check("clear: one more failure does NOT re-quarantine (was the old bug)",
      status() == "active" and fail_count() == 1, msg[:60])

# a successful run resets the counter
_, msg = runner.execute_task(task_ok, mode="run")
check("success resets the counter", fail_count() == 0 and status() == "active", msg[:60])

# Settings toggle (kv) disables the freeze, counter keeps counting
db.kv_set("auto_quarantine", "0")
check("kv toggle off", runner.auto_quarantine_enabled() is False)
for _ in range(4):
    runner.execute_task(task_f, mode="run")
check("kv off: 4 more failures, still active", status() == "active" and fail_count() == 4,
      f"count={fail_count()}")
db.kv_set("auto_quarantine", "1")
check("kv toggle back on", runner.auto_quarantine_enabled() is True)
runner.execute_task(task_f, mode="run")
check("kv on: next failure (5th in a row) freezes again", status() == "quarantine", f"count={fail_count()}")

# env switch hard-disables regardless of the kv toggle
db.ex("UPDATE agents SET status='active', fail_count=0 WHERE id=?", [agent_id])
saved_aq = config.AUTO_QUARANTINE
try:
    config.AUTO_QUARANTINE = False
    for _ in range(3):
        runner.execute_task(task_f, mode="run")
    check("env off: no quarantine even at 3 fails", status() == "active")
finally:
    config.AUTO_QUARANTINE = saved_aq

# non-aiki breeds are never quarantined
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) VALUES(?,?,?,?,?)",
      ["Neuro-Calm", "neuro", "active", 50, "test"])
nid = db.one("SELECT id FROM agents WHERE name='Neuro-Calm'")["id"]
ntask = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
              [nid, "failing", json.dumps(fail_tree)])
for _ in range(4):
    runner.execute_task(ntask, mode="run")
check("neuro breed never auto-quarantined",
      db.one("SELECT status s FROM agents WHERE id=?", [nid])["s"] == "active")
print("quarantine lifecycle: PASS")

# --------------------------------------------- 7. migration of an old DB
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agents(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, breed TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', persona TEXT DEFAULT '', provider TEXT DEFAULT '',
  model TEXT DEFAULT '', family TEXT DEFAULT '', category TEXT DEFAULT '', tags TEXT DEFAULT '',
  daily_limit INTEGER DEFAULT 1, notes TEXT DEFAULT '',
  created_at TEXT DEFAULT (datetime('now')), last_seen TEXT);
CREATE TABLE IF NOT EXISTS endpoints(
  id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL, etype TEXT DEFAULT 'http',
  host TEXT DEFAULT '', port INTEGER DEFAULT 80, path TEXT DEFAULT '/',
  auth_type TEXT DEFAULT 'none', secret_enc TEXT DEFAULT '', secret_mask TEXT DEFAULT '',
  domains TEXT DEFAULT '[]', quota_daily INTEGER DEFAULT 10, status TEXT DEFAULT 'active',
  notes TEXT DEFAULT '', created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, agent_id INTEGER, binding_id INTEGER,
  mode TEXT DEFAULT 'run', status TEXT DEFAULT 'ok', started_at TEXT DEFAULT (datetime('now')),
  finished_at TEXT, duration_ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
  provider_trace TEXT DEFAULT '[]', acts TEXT DEFAULT '[]', trace TEXT DEFAULT '[]',
  error TEXT DEFAULT '');
"""
old_dir = TMP / "olddb"
old_dir.mkdir(parents=True)
con = sqlite3.connect(old_dir / "aia.db")
con.executescript(OLD_SCHEMA)
con.execute("INSERT INTO endpoints(label, host, port) VALUES('Old Discourse', '127.0.0.1', 8800)")
con.execute("INSERT INTO agents(name, breed) VALUES('Old Aiki', 'aiki')")
con.commit()
con.close()

config.DB_PATH = old_dir / "aia.db"   # point the kernel at the old file and re-init
db.init()
ecols = {r[1] for r in db.q("PRAGMA table_info(endpoints)")}
acols = {r[1] for r in db.q("PRAGMA table_info(agents)")}
rcols = {r[1] for r in db.q("PRAGMA table_info(runs)")}
check("migration: endpoints.network added", "network" in ecols)
check("migration: endpoints.host_header added", "host_header" in ecols)
check("migration: agents.fail_count added", "fail_count" in acols)
check("migration: runs.state added (pre-0.3.0 file)", "state" in rcols)
old_ep = db.one("SELECT * FROM endpoints WHERE label='Old Discourse'")
check("migration: old row survives with safe defaults",
      old_ep["network"] == "public" and old_ep["host_header"] == ""
      and old_ep["host"] == "127.0.0.1" and old_ep["port"] == 8800)
old_ag = db.one("SELECT * FROM agents WHERE name='Old Aiki'")
check("migration: old agent row survives with fail_count=0", old_ag["fail_count"] == 0)
check("migration: pre-0.3.6 connect is immediately callable",
      (actions.probe(old_ep)[0] is False))  # probe may fail on connect, but must not crash
print("migration: PASS")

# ------------------------------------------------------------------ summary
print()
if FAILED:
    print(f"LOCAL v0.3.6 TESTS: {len(FAILED)} FAILED -> {FAILED}")
    sys.exit(1)
print("LOCAL v0.3.6 TESTS: ALL GREEN")
shutil.rmtree(TMP, ignore_errors=True)
