"""TarelGo AIA v0.3.0 — plugin subsystem + HITL approvals test suite.

Covers: manifest validation, discovery, load/unload/enable/disable,
degraded-on-timeout, degraded-on-crash, fs jail, secret namespace, network
permission gate, resumable tree semantics (v0.2.0 equivalence), wait_approval
pause/resume (approve & reject), approval expiry fail-safe, dry-run hints,
quota accounting for waiting runs.

Run: python tests/test_plugins.py  (uses a throwaway data dir)
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="aia-plugin-test-"))
os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_PLUGINS_DIR"] = str(TMP / "plugins")
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGIN_HOOK_TIMEOUT"] = "3"
os.environ["AIA_PLUGIN_ACTION_TIMEOUT"] = "3"
os.environ["AIA_APPROVAL_TTL_HOURS"] = "1"
os.environ["AIA_ADMIN_PATH"] = "panel-test"

sys.path.insert(0, str(REPO))

# copy the shipped example plugin into the test plugins dir
test_plugins = TMP / "plugins"
test_plugins.mkdir(parents=True)
shutil.copytree(REPO / "plugins" / "example-hello", test_plugins / "example-hello")

# ---- write test plugins -------------------------------------------------
(test_plugins / "bad-loop").mkdir()
(test_plugins / "bad-loop" / "plugin.yaml").write_text(
    "name: bad-loop\nversion: 1.0.0\napi: \">=1.0\"\ndescription: hangs on purpose\n"
    "entry: plugin.py\npermissions: {network: [], secrets: [], fs: false}\n"
    "actions:\n  - {name: sleepy, description: sleeps forever, function: action_sleepy}\n")
(test_plugins / "bad-loop" / "plugin.py").write_text(
    "import time\nSTOP = False\n"
    "def action_sleepy(params, run_ctx):\n"
    "    global STOP\n"
    "    for _ in range(600):\n"
    "        time.sleep(0.5)\n"
    "        if STOP:\n"
    "            return False, 'interrupted'\n"
    "    return True, 'never'\n")

(test_plugins / "bad-onload").mkdir()
(test_plugins / "bad-onload" / "plugin.yaml").write_text(
    "name: bad-onload\nversion: 1.0.0\napi: \">=1.0\"\ndescription: crashes on load\n"
    "entry: plugin.py\npermissions: {network: [], secrets: [], fs: false}\n"
    "actions:\n  - {name: never_works, description: n/a, function: action_never}\n")
(test_plugins / "bad-onload" / "plugin.py").write_text(
    "def on_load(ctx):\n    raise RuntimeError('boom on load')\n"
    "def action_never(params, run_ctx):\n    return True, 'never'\n")

(test_plugins / "secretful").mkdir()
(test_plugins / "secretful" / "plugin.yaml").write_text(
    "name: secretful\nversion: 1.0.0\napi: \">=1.0\"\ndescription: secret namespace demo\n"
    "entry: plugin.py\npermissions: {network: [], secrets: [token], fs: false}\n"
    "actions:\n  - {name: read_token, description: returns the stored secret, function: action_read_token}\n")
(test_plugins / "secretful" / "plugin.py").write_text(
    "CTX = None\n"
    "def on_load(ctx):\n    global CTX\n    CTX = ctx\n"
    "def action_read_token(params, run_ctx):\n"
    "    return True, 'len=' + str(len(CTX.secret('token')))\n")

(test_plugins / "broken-manifest").mkdir()
(test_plugins / "broken-manifest" / "plugin.yaml").write_text(
    "name: broken-manifest\nversion: 1.0.0\napi: \">=1.0\"\n"
    "unknown_key: oops\n")

from aia import config, db  # noqa: E402  (import AFTER env is set)
from aia.engine import actions, runner, tree  # noqa: E402
from aia.engine import scheduler  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.plugins.context import PermissionDenied  # noqa: E402
from aia.plugins.spec import PluginSpecError, parse  # noqa: E402

_ver = tuple(int(p) for p in config.VERSION.split(".")[:2])
assert _ver >= (0, 3), config.VERSION
assert config.PLUGINS_DIR == test_plugins, config.PLUGINS_DIR
assert config.PLUGIN_ACTION_TIMEOUT_S == 3
print("config: PASS")

# ---------------------------------------------------------------- 1. spec
def expect_spec_error(text, why):
    p = TMP / "spec-probe.yaml"
    p.write_text(text)
    try:
        parse(p)
    except PluginSpecError:
        return
    raise AssertionError(f"spec accepted bad manifest: {why}")

expect_spec_error("version: 1.0.0\napi: '>=1.0'\n", "missing name")
expect_spec_error('name: ok-name\nversion: 1.0.0\napi: ">=9.0"\n', "incompatible api")
expect_spec_error('name: ok-name\nversion: 1.0.0\napi: ">=1.0"\nbogus: 1\n', "unknown key")
expect_spec_error(
    'name: ok-name\nversion: 1.0.0\napi: ">=1.0"\n'
    'actions:\n  - {name: BAD-NAME, description: x}\n', "bad action name")
good = parse(REPO / "plugins" / "example-hello" / "plugin.yaml")
assert good["name"] == "example-hello" and good["permissions"]["fs"] is False
print("spec validation: PASS (4 rejects + 1 good)")

# ------------------------------------------------------------ 2. discovery
results = manager.discover()
names = {r["name"]: r["ok"] for r in results}
assert names["example-hello"] is True
assert names["broken-manifest"] is False, names
row = db.one("SELECT status, error FROM plugins WHERE name='broken-manifest'")
assert row["status"] == "error" and "unknown manifest keys" in row["error"]
assert manager.known_action("hello_ping") == "example-hello"
print("discovery: PASS (4 valid + 1 error row)")

# ------------------------------------------------- 3. load/enable/disable
ok, msg = manager.load("example-hello")
assert not ok and "disabled" in msg, msg
ok, msg = manager.enable("example-hello")
assert ok, msg
assert manager.is_loaded("example-hello")
assert "hello_ping" in actions.DISPATCH
okv, detail = actions.run_action("hello_ping", {"message": "meep"}, {"agent_name": "Test"})
assert okv and detail == "meep", detail
row = db.one("SELECT status, actions FROM plugins WHERE name='example-hello'")
assert row["status"] == "loaded"
assert json.loads(row["actions"])[0]["name"] == "hello_ping"

# tree validation accepts declared plugin actions
tree.validate({"op": "THEN", "items": [{"act": "hello_ping"}]})

# disable -> action unregistered, graceful message
ok, msg = manager.disable("example-hello")
assert ok and "hello_ping" not in actions.DISPATCH
okv, detail = actions.run_action("hello_ping", {}, {})
assert not okv and "example-hello" in detail and "disabled" in detail, detail
# tree still validates (declared) but dry-run predicts False with the reason
tree.validate({"act": "hello_ping"})
okd, trd = tree.dry_run({"act": "hello_ping"}, {})
assert not okd and "not loaded" in trd.get("detail", ""), trd
print("enable/disable cycle + graceful degradation: PASS")

# re-enable for later HITL-free scenarios
assert manager.enable("example-hello")[0]

# --------------------------------------------------- 4. degraded: timeout
assert manager.enable("bad-loop")[0]
import time as _t
t0 = _t.time()
okv, detail = actions.run_action("sleepy", {}, {"agent_name": "Test"})
took = _t.time() - t0
assert not okv and "timed out" in detail, detail
assert 2.5 < took < 10, took
row = db.one("SELECT status, error FROM plugins WHERE name='bad-loop'")
assert row["status"] == "degraded" and "timed out" in row["error"]
# kernel still alive: core action works right after a plugin hang
okv, detail = actions.run_action("notify_admin", {"message": "alive"}, {"agent_name": "Test"})
assert okv
# release the sleepy worker thread so the test process can exit cleanly
manager._loaded["bad-loop"].module.STOP = True
print(f"degraded on timeout: PASS (returned after {took:.1f}s, kernel alive)")

# --------------------------------------------------- 5. degraded: crash
ok, msg = manager.enable("bad-onload")
assert not ok and "crashed" in msg, msg
row = db.one("SELECT status, error FROM plugins WHERE name='bad-onload'")
assert row["status"] == "error" and "boom on load" in row["error"]
assert "never_works" not in actions.DISPATCH  # rolled back
print("error on crashing on_load: PASS")

# ------------------------------------------------------- 6. fs jail
from aia.plugins.context import PluginContext
ctx_fs = PluginContext("jailtest", {"network": [], "secrets": [], "fs": True})
p = ctx_fs.data_path("sub/x.txt")
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("hello")
assert p.read_text() == "hello" and "jailtest" in str(p)
try:
    ctx_fs.data_path("../escape.txt")
    raise AssertionError("fs jail escaped")
except PermissionDenied:
    pass
ctx_nofs = PluginContext("nofs", {"network": [], "secrets": [], "fs": False})
try:
    ctx_nofs.data_path("x")
    raise AssertionError("fs capability granted without permission")
except PermissionDenied:
    pass
print("fs jail: PASS")

# ---------------------------------------------------- 7. secret namespace
assert manager.set_secret("secretful", "token", "s3cret-value-42") is None
try:
    manager.set_secret("secretful", "other", "x")
    raise AssertionError("undeclared secret accepted")
except ValueError:
    pass
assert manager.enable("secretful")[0]
okv, detail = actions.run_action("read_token", {}, {})
assert okv and detail == f"len={len('s3cret-value-42')}", detail
ctx_s = manager._loaded["secretful"].ctx
assert ctx_s.secret("token") == "s3cret-value-42"
try:
    ctx_s.secret("other")
    raise AssertionError("undeclared secret readable")
except PermissionDenied:
    pass
raw = db.kv_get("plugin_secret:secretful:token")
assert "s3cret-value" not in raw, "secret stored in plaintext!"
print("secret namespace + at-rest encryption: PASS")

# ------------------------------------------------- 8. network permission
ctx_net = PluginContext("nettest", {"network": ["127.0.0.1"], "secrets": [], "fs": False})
try:
    ctx_net.http("GET", "http://example.org/")
    raise AssertionError("non-whitelisted host accepted")
except PermissionDenied:
    pass
res = ctx_net.http("GET", "http://127.0.0.1:9/")  # port 9: refused, but PASSED the gate
assert res["ok"] is False and res["status"] == 0
print("network permission gate: PASS")

# --------------------------------------- 9. tree semantics == v0.2.0
def fake_run_factory(log, outcomes):
    def run_action(name, params, ctx):
        log.append(name)
        return outcomes.get(name, (True, "ok"))
    return run_action

log, outcomes = [], {"a1": (True, ""), "a2": (False, ""), "a3": (True, "")}
ra = fake_run_factory(log, outcomes)
ACT = lambda n: {"act": n}  # noqa: E731

def exec_tree(node):
    log.clear()
    ctx = {"facts": {"posted_today": False, "is_banned": False}, "acts": []}
    status, ok, trace, st = tree.execute(node, ctx, ra)
    assert status == "done"
    return ok, list(log)

ok, ran = exec_tree({"op": "THEN", "items": [ACT("a1"), ACT("a2"), ACT("a3")]})
assert ok is False and ran == ["a1", "a2"], ran
ok, ran = exec_tree({"op": "AND", "items": [ACT("a1"), ACT("a2"), ACT("a3")]})
assert ok is False and ran == ["a1", "a2", "a3"], ran
ok, ran = exec_tree({"op": "OR", "items": [ACT("a2"), ACT("a1"), ACT("a3")]})
assert ok is True and ran == ["a2", "a1"], ran
ok, ran = exec_tree({"op": "XOR", "items": [ACT("a1"), ACT("a1")]})
assert ok is True and len(ran) == 1, ran
ok, ran = exec_tree({"op": "IF", "items": [{"cond": "posted_today"}, ACT("a1"), ACT("a3")]})
assert ok is True and ran == ["a3"], ran
ok, ran = exec_tree({"op": "IF", "items": [{"cond": "posted_today"}, ACT("a1")]})
assert ok is True and ran == [], ran
ok, ran = exec_tree({"op": "NOT", "items": [{"cond": "posted_today"}]})
assert ok is True and ran == [], ran
ok, ran = exec_tree({"op": "NOR", "items": [{"cond": "posted_today"}, {"cond": "is_banned"}]})
assert ok is True and ran == [], ran
ok, ran = exec_tree({"op": "NAND", "items": [{"cond": "posted_today"}, {"cond": "is_banned"}]})
assert ok is True and ran == [], ran
ok, ran = exec_tree({"op": "THEN", "items": [
    {"op": "OR", "items": [ACT("a2"), ACT("a1")]}, ACT("a3")]})
assert ok is True and ran == ["a2", "a1", "a3"], ran
ok, ran = exec_tree({"op": "OR", "items": [ACT("a2"), {"op": "XOR", "items": [ACT("a3")]}]})
assert ok is True and ran == ["a2", "a3"], ran  # a2 failed -> OR falls through to XOR child
print("tree semantics equivalence (THEN/AND/OR/XOR/IF/NOT/NOR/NAND, nesting): PASS")

# ------------------------------------- 10. wait_approval: pause + approve
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) VALUES(?,?,?,?,?)",
      ["HITL-Aiki", "aiki", "active", 5, "test"])
agent_id = db.one("SELECT id FROM agents WHERE name='HITL-Aiki'")["id"]
tree_a = {"op": "THEN", "items": [
    {"act": "wait_approval", "params": {"prompt": "Publish this post?", "timeout_hours": 2}},
    {"act": "notify_admin", "params": {"message": "approved path"}},
]}
task_a = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_id, "hitl-a", json.dumps(tree_a)])

rid, msg = runner.execute_task(task_a, mode="run")
assert msg.startswith("waiting for approval #"), msg
run = db.one("SELECT * FROM runs WHERE id=?", [rid])
assert run["status"] == "waiting" and run["finished_at"] is None
assert run["state"] and "frames" in json.loads(run["state"])
acts = json.loads(run["acts"])
assert acts and acts[0]["act"] == "wait_approval" and acts[0]["ok"] is None
ap = db.one("SELECT * FROM approvals WHERE run_id=?", [rid])
assert ap["status"] == "pending" and ap["prompt"] == "Publish this post?"
assert ap["expires_at"] is not None
print("wait_approval pause: PASS (run waiting, stack serialized)")

ok, msg = runner.resume_run(rid, approved=True, verdict_by="tester")
assert ok and msg == "resumed: ok", msg
run = db.one("SELECT * FROM runs WHERE id=?", [rid])
assert run["status"] == "ok" and run["finished_at"]
acts = json.loads(run["acts"])
assert any(a["act"] == "notify_admin" and a["ok"] for a in acts), acts
ap = db.one("SELECT * FROM approvals WHERE id=?", [ap["id"]])
assert ap["status"] == "approved" and ap["verdict_by"] == "tester"
print("approve verdict resumes the tree: PASS")

# ------------------------------------- 11. wait_approval: reject path
db.ex("INSERT INTO agents(name,breed,status,daily_limit) VALUES(?,?,?,?)",
      ["HITL-Bravo", "aiki", "active", 5])
agent_b = db.one("SELECT id FROM agents WHERE name='HITL-Bravo'")["id"]
task_b = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_b, "hitl-b", json.dumps(tree_a)])
rid2, msg2 = runner.execute_task(task_b, mode="run")
assert msg2.startswith("waiting for approval #")
resumed, msg = runner.resume_run(rid2, approved=False, verdict_by="tester")
assert resumed and "fail" in msg, msg  # verdict applied; the THEN branch failed as designed
run = db.one("SELECT * FROM runs WHERE id=?", [rid2])
assert run["status"] == "fail"
acts = json.loads(run["acts"])
assert not any(a["act"] == "notify_admin" for a in acts), acts  # THEN stopped
ap2 = db.one("SELECT * FROM approvals WHERE run_id=?", [rid2])
assert ap2["status"] == "rejected"
print("reject verdict stops the THEN branch: PASS")

# ------------------------------- 12. double pause + waiting quota count
tree_c = {"op": "OR", "items": [
    {"op": "THEN", "items": [
        {"act": "wait_approval", "params": {"prompt": "gate 1"}},
        {"act": "wait_approval", "params": {"prompt": "gate 2"}},
        {"act": "notify_admin", "params": {"message": "double approved"}},
    ]},
    {"act": "notify_admin", "params": {"message": "fallback"}},
]}
db.ex("INSERT INTO agents(name,breed,status,daily_limit) VALUES(?,?,?,?)",
      ["HITL-Charlie", "aiki", "active", 5])
agent_c = db.one("SELECT id FROM agents WHERE name='HITL-Charlie'")["id"]
task_c = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_c, "hitl-c", json.dumps(tree_c)])
rid3, _ = runner.execute_task(task_c, mode="run")
ok, _ = runner.resume_run(rid3, approved=True, verdict_by="tester")
run = db.one("SELECT * FROM runs WHERE id=?", [rid3])
assert run["status"] == "waiting", run["status"]  # paused at gate 2
ap3 = db.one("SELECT * FROM approvals WHERE run_id=? AND status='pending'", [rid3])
assert ap3["prompt"] == "gate 2"
ok, _ = runner.resume_run(rid3, approved=True, verdict_by="tester")
run = db.one("SELECT * FROM runs WHERE id=?", [rid3])
assert run["status"] == "ok", run["status"]
acts = json.loads(run["acts"])
assert any(a["act"] == "notify_admin" and a["ok"] for a in acts)
assert "waiting" in config.RUN_STATUSES
print("double pause (OR + 2 gates) resumed across two verdicts: PASS")

# --------------------------- 13. approval expiry = REJECT (fail-safe)
rid4, _ = runner.execute_task(task_c, mode="run")
db.ex("UPDATE approvals SET expires_at='2000-01-01 00:00:00' WHERE run_id=?", [rid4])
scheduler.expire_approvals()
ap4 = db.one("SELECT * FROM approvals WHERE run_id=? ORDER BY id DESC LIMIT 1", [rid4])
assert ap4["status"] == "expired" and ap4["verdict_by"] == "timeout", dict(ap4)
run = db.one("SELECT * FROM runs WHERE id=?", [rid4])
# gate 1 expired = REJECT -> THEN fails -> OR falls through to the notify fallback -> ok
assert run["status"] == "ok", run["status"]
acts = json.loads(run["acts"])
assert any(a["act"] == "wait_approval" and a["ok"] is None for a in acts), acts
assert any(a["act"] == "notify_admin" and a.get("ok") for a in acts), acts
print("expired approval resolves as REJECT (OR fallback executed): PASS")

# ------------------------------- 14. waiting runs count toward quotas
db.ex("INSERT INTO agents(name,breed,status,daily_limit) VALUES(?,?,?,?)",
      ["HITL-Delta", "aiki", "active", 1])
agent_d = db.one("SELECT id FROM agents WHERE name='HITL-Delta'")["id"]
task_d = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_d, "hitl-d", json.dumps(tree_a)])
rid5, msg5 = runner.execute_task(task_d, mode="run")
assert msg5.startswith("waiting for approval #")
rid6, msg6 = runner.execute_task(task_d, mode="run")
assert rid6 == 0 and "daily limit" in msg6, msg6
print("waiting runs consume the daily quota: PASS")

# ------------------------------------------- 15. dry-run of a HITL tree
rid7, msg7 = runner.execute_task(task_d, mode="dry")
assert msg7 == "dry-run complete", msg7
run = db.one("SELECT trace FROM runs WHERE id=?", [rid7])
assert "will pause" in run["trace"]
print("dry-run predicts the HITL pause: PASS")

# ------------------------------------------------------- 16. teardown
manager.shutdown()
assert not manager.loaded_names()
assert "hello_ping" not in actions.DISPATCH
import sys  # noqa: E402
sys.modules["aia.plugins.manager"].EXEC.shutdown(wait=False, cancel_futures=True)
print("clean unload: PASS")

# ------------------------- 17. doc drift-guard: docs == manifests on disk
# The "how many plugins exist" story has ONE truth: the manifests in the
# repo's plugins/ dir. README and PLUGINS.md must state it and must list
# every plugin — a stale number or a missing catalog row is a failing
# test, not a week-long typo nobody notices.
import re  # noqa: E402

disk: dict[str, str] = {}
for mf in sorted((REPO / "plugins").glob("*/plugin.yaml")):
    try:
        s = parse(mf)
    except PluginSpecError:
        continue  # broken manifests are not catalog material
    if s["name"] == mf.parent.name:
        disk[s["name"]] = s["version"]
assert disk, "no valid manifests discovered under plugins/"

readme = (REPO / "README.md").read_text(encoding="utf-8")
m_cat = re.search(r"Full catalog of (\d+) bundled plugins", readme)
m_free = re.search(r"bundled free plugins \((\d+)\)", readme)
assert m_cat and int(m_cat.group(1)) == len(disk), \
    (m_cat and m_cat.group(1), len(disk))
assert m_free and int(m_free.group(1)) == len(disk), \
    (m_free and m_free.group(1), len(disk))

plugins_md = (REPO / "PLUGINS.md").read_text(encoding="utf-8")
assert f"full catalog ({len(disk)})" in plugins_md, \
    f"PLUGINS.md header does not state {len(disk)}"
rows = set(re.findall(r"^\| (?:\[\*\*|\*\*)`([a-z0-9-]+)`\*\*", plugins_md, re.M))  # link-format (1.3.x) or plain format
missing = sorted(set(disk) - rows)
assert not missing, f"PLUGINS.md has no catalog row for: {missing}"
print(f"doc drift-guard: PASS (README + PLUGINS.md == {len(disk)} manifests)")

print("PLUGIN TESTS: ALL GREEN")
shutil.rmtree(TMP, ignore_errors=True)
