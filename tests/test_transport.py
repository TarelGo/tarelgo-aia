"""TarelGo AIA v0.3.1 — Plugin API 1.1 transport capabilities test suite.

Covers: manifest config/approvals parsing, ctx.config capability (declared,
default, undeclared, manager-level validation), approvals permission gate,
ctx.approvals_pending()/ctx.approval_resolve() through a fake transport
plugin, verdict attribution, stale-verdict race guard (targeted
approval_id), resume_run serialization under concurrent verdicts, the
expiry path (approval_id=None) staying backward compatible, and both
bundled transport plugins loading/idling cleanly WITHOUT any network
access (no token configured -> poller sleeps, zero calls).

Run: python tests/test_transport.py  (uses a throwaway data dir)
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="aia-transport-test-"))
os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_PLUGINS_DIR"] = str(TMP / "plugins")
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGIN_HOOK_TIMEOUT"] = "3"
os.environ["AIA_PLUGIN_ACTION_TIMEOUT"] = "8"
os.environ["AIA_APPROVAL_TTL_HOURS"] = "1"
os.environ["AIA_ADMIN_PATH"] = "panel-test"

sys.path.insert(0, str(REPO))

# ---- test plugins dir with the bundled transport plugins -----------------
test_plugins = TMP / "plugins"
test_plugins.mkdir(parents=True)
for name in ("telegram-approval", "discord-approval"):
    shutil.copytree(REPO / "plugins" / name, test_plugins / name)

# fake transport plugin: approvals-capable, no network at all
(test_plugins / "verdict-transport").mkdir()
(test_plugins / "verdict-transport" / "plugin.yaml").write_text(
    'name: verdict-transport\nversion: 1.0.0\napi: ">=1.1"\n'
    'description: test-only transport (no network)\nentry: plugin.py\n'
    'permissions:\n  network: []\n  secrets: []\n  fs: false\n  approvals: true\n'
    '  config:\n    - {key: target, title: "Where to deliver", default: ""}\n'
    'actions:\n'
    '  - {name: transport_approve, description: resolve a verdict, function: action_approve}\n'
    '  - {name: transport_pending, description: count pending, function: action_pending}\n'
    '  - {name: transport_config, description: read a config key, function: action_config}\n')
(test_plugins / "verdict-transport" / "plugin.py").write_text(
    "CTX = None\n"
    "def on_load(ctx):\n"
    "    global CTX\n"
    "    CTX = ctx\n"
    "def on_unload(ctx):\n"
    "    pass\n"
    "def action_approve(params, run_ctx):\n"
    "    ok, detail = CTX.approval_resolve(\n"
    "        params.get('approval_id'), params.get('approved'),\n"
    "        by=params.get('by') or '')\n"
    "    return ok, detail\n"
    "def action_pending(params, run_ctx):\n"
    "    return True, str(len(CTX.approvals_pending()))\n"
    "def action_config(params, run_ctx):\n"
    "    return True, CTX.config(params.get('key') or 'target')\n")

# control plugin: NO approvals permission -> capability must refuse
(test_plugins / "no-approvals").mkdir()
(test_plugins / "no-approvals" / "plugin.yaml").write_text(
    'name: no-approvals\nversion: 1.0.0\napi: ">=1.1"\n'
    'description: test-only control\nentry: plugin.py\n'
    'permissions: {network: [], secrets: [], fs: false}\n'
    'actions:\n'
    '  - {name: pending_probe, description: probe the gate, function: action_probe}\n')
(test_plugins / "no-approvals" / "plugin.py").write_text(
    "CTX = None\n"
    "def on_load(ctx):\n"
    "    global CTX\n"
    "    CTX = ctx\n"
    "def action_probe(params, run_ctx):\n"
    "    try:\n"
    "        rows = CTX.approvals_pending()\n"
    "        return True, f'len={len(rows)}'\n"
    "    except PermissionError:\n"
    "        return False, 'denied'\n")

from aia import config, db  # noqa: E402  (import AFTER env is set)
from aia.engine import actions, runner, scheduler  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.plugins.context import PermissionDenied, PluginContext  # noqa: E402
from aia.plugins.spec import PluginSpecError, parse  # noqa: E402

_ver = tuple(int(p) for p in config.VERSION.split(".")[:2])
assert _ver >= (0, 3), config.VERSION
_api = tuple(int(x) for x in config.PLUGIN_API_VERSION.split("."))
assert _api >= (1, 1), config.PLUGIN_API_VERSION
print(f"config: PASS (v{config.VERSION}, Plugin API {config.PLUGIN_API_VERSION})")

# ---------------------------------------------------------------- 1. spec
tg = parse(REPO / "plugins" / "telegram-approval" / "plugin.yaml")
assert tg["permissions"]["approvals"] is True
assert [c["key"] for c in tg["permissions"]["config"]] == ["chat_id", "allowed_users"]
assert tg["actions"][0]["name"] == "telegram_send"
dc = parse(REPO / "plugins" / "discord-approval" / "plugin.yaml")
assert dc["permissions"]["approvals"] is True and dc["permissions"]["network"] == ["discord.com"]

def expect_spec_error(text, why):
    p = TMP / "spec-probe.yaml"
    p.write_text(text)
    try:
        parse(p)
    except PluginSpecError:
        return
    raise AssertionError(f"spec accepted bad manifest: {why}")

expect_spec_error(
    'name: ok-name\nversion: 1.0.0\napi: ">=1.1"\n'
    'permissions: {network: [], secrets: [], fs: false, approvals: "yes"}\n',
    "approvals must be boolean")
expect_spec_error(
    'name: ok-name\nversion: 1.0.0\napi: ">=1.1"\n'
    'permissions: {network: [], secrets: [], fs: false, config: [{key: BAD-KEY}]}\n',
    "bad config key")
expect_spec_error(
    'name: ok-name\nversion: 1.0.0\napi: ">=1.1"\n'
    'permissions: {network: [], secrets: [], fs: false, config: [{key: ok, bogus: 1}]}\n',
    "unknown config subkey")
print("spec 1.1 parsing (approvals + config): PASS (2 bundled + 3 rejects)")

# ------------------------------------------------------------ 2. discovery
results = manager.discover()
names = {r["name"]: r["ok"] for r in results}
for expected in ("verdict-transport", "no-approvals", "telegram-approval", "discord-approval"):
    assert names.get(expected) is True, names
print("discovery: PASS (2 test plugins + 2 bundled)")

# --------------------------------------------------- 3. config capability
assert manager.enable("verdict-transport")[0]
ctx_t = manager._loaded["verdict-transport"].ctx
assert ctx_t.config("target") == "", "default fallback failed"
manager.set_config_values("verdict-transport", {"target": "hello-42"})
assert ctx_t.config("target") == "hello-42"
try:
    ctx_t.config("nope")
    raise AssertionError("undeclared config key readable")
except PermissionDenied:
    pass
try:
    manager.set_config_values("verdict-transport", {"nope": "x"})
    raise AssertionError("undeclared config key accepted by manager")
except ValueError:
    pass
try:
    manager.set_config_values("no-approvals", {"any": "x"})
    raise AssertionError("plugin without config keys accepted values")
except ValueError:
    pass
okv, detail = actions.run_action("transport_config", {}, {})
assert okv and detail == "hello-42", detail
print("config capability (default/set/gates): PASS")

# -------------------------------------------------- 4. approvals gate
ctx_na = PluginContext("na", {"network": [], "secrets": [], "fs": False,
                              "approvals": False, "config": []})
for call in (ctx_na.approvals_pending,
             lambda: ctx_na.approval_resolve(1, True, "x")):
    try:
        call()
        raise AssertionError("approvals capability granted without permission")
    except PermissionDenied:
        pass
assert manager.enable("no-approvals")[0]
okv, detail = actions.run_action("pending_probe", {}, {})
assert not okv and detail == "denied", detail
print("approvals permission gate: PASS")

# --------------------------------------- 5. verdict via transport: approve
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) VALUES(?,?,?,?,?)",
      ["Transport-Aiki", "aiki", "active", 10, "test"])
agent_id = db.one("SELECT id FROM agents WHERE name='Transport-Aiki'")["id"]
tree_a = {"op": "THEN", "items": [
    {"act": "wait_approval",
     "params": {"prompt": "Publish this post?", "timeout_hours": 2}},
    {"act": "notify_admin", "params": {"message": "approved path"}},
]}
task_a = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_id, "transport-a", json.dumps(tree_a)])
rid, msg = runner.execute_task(task_a, mode="run")
assert msg.startswith("waiting for approval #"), msg
aid = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending'", [rid])["id"]
okv, detail = actions.run_action(
    "transport_approve", {"approval_id": aid, "approved": True,
                          "by": "telegram:4242"}, {})
assert okv and detail == "resumed: ok", detail
run = db.one("SELECT * FROM runs WHERE id=?", [rid])
assert run["status"] == "ok"
ap = db.one("SELECT * FROM approvals WHERE id=?", [aid])
assert ap["status"] == "approved" and ap["verdict_by"] == "telegram:4242", dict(ap)
print("transport approve verdict + attribution: PASS")

# ------------------------------------------------ 6. verdict: reject path
task_b = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_id, "transport-b", json.dumps(tree_a)])
rid2, _ = runner.execute_task(task_b, mode="run")
aid2 = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending'", [rid2])["id"]
okv, detail = actions.run_action(
    "transport_approve", {"approval_id": aid2, "approved": False,
                          "by": "discord:777"}, {})
assert okv and "fail" in detail, detail
run = db.one("SELECT * FROM runs WHERE id=?", [rid2])
assert run["status"] == "fail"
ap = db.one("SELECT * FROM approvals WHERE id=?", [aid2])
assert ap["status"] == "rejected" and ap["verdict_by"] == "discord:777"
print("transport reject verdict: PASS")

# --------------------------- 7. stale-verdict race guard (targeted resume)
tree_c = {"op": "OR", "items": [
    {"op": "THEN", "items": [
        {"act": "wait_approval", "params": {"prompt": "gate 1"}},
        {"act": "wait_approval", "params": {"prompt": "gate 2"}},
        {"act": "notify_admin", "params": {"message": "both approved"}},
    ]},
    {"act": "notify_admin", "params": {"message": "fallback"}},
]}
task_c = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [agent_id, "transport-c", json.dumps(tree_c)])
rid3, _ = runner.execute_task(task_c, mode="run")
gate1 = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending'", [rid3])["id"]
# admin resolves gate 1 without approval_id (old-style), the run pauses at gate 2
ok, _ = runner.resume_run(rid3, approved=True, verdict_by="admin")
assert ok
gate2_row = db.one("SELECT id, prompt FROM approvals WHERE run_id=? AND status='pending'", [rid3])
assert gate2_row and gate2_row["prompt"] == "gate 2"
# a stale chat verdict for gate 1 must NOT consume gate 2
okv, detail = actions.run_action(
    "transport_approve", {"approval_id": gate1, "approved": True,
                          "by": "telegram:4242"}, {})
assert not okv and "already resolved" in detail, detail
still = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending'", [rid3])
assert still and still["id"] == gate2_row["id"]
# and gate 2 itself resolves fine
okv, detail = actions.run_action(
    "transport_approve", {"approval_id": gate2_row["id"], "approved": True,
                          "by": "telegram:4242"}, {})
assert okv and detail == "resumed: ok", detail
run = db.one("SELECT * FROM runs WHERE id=?", [rid3])
assert run["status"] == "ok"
print("stale-verdict race guard (approval_id targeting): PASS")

# ----------------------------- 8. expiry path stays backward compatible
rid4, _ = runner.execute_task(task_c, mode="run")
db.ex("UPDATE approvals SET expires_at='2000-01-01 00:00:00' WHERE run_id=?", [rid4])
scheduler.expire_approvals()
run = db.one("SELECT * FROM runs WHERE id=?", [rid4])
assert run["status"] == "ok", run["status"]  # gate 1 expired=REJECT -> OR fallback
ap4 = db.one("SELECT status, verdict_by FROM approvals WHERE run_id=? ORDER BY id DESC LIMIT 1", [rid4])
assert ap4["status"] == "expired" and ap4["verdict_by"] == "timeout"
print("expiry path (approval_id=None resume): PASS")

# --------------------------- 9. concurrent verdicts cannot double-resume
rid5, _ = runner.execute_task(task_a, mode="run")
aid5 = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending'", [rid5])["id"]
outcomes = []

def fire():
    outcomes.append(runner.resume_run(rid5, approved=True, verdict_by="admin",
                                      approval_id=aid5))

threads = [threading.Thread(target=fire) for _ in range(3)]
for t in threads:
    t.start()
for t in threads:
    t.join()
resumed = sum(1 for ok, _ in outcomes if ok)
assert resumed == 1, outcomes
run = db.one("SELECT * FROM runs WHERE id=?", [rid5])
assert run["status"] == "ok"
acts = json.loads(run["acts"])
notify_ok = [a for a in acts if a["act"] == "notify_admin" and a.get("ok")]
assert len(notify_ok) == 1, acts  # the side-effect ran exactly once
print("concurrent verdict serialization: PASS (3 racing verdicts, 1 execution)")

# ------------------------- 10. bundled plugins load + idle without network
assert manager.enable("telegram-approval")[0]
assert "telegram_send" in actions.DISPATCH
time.sleep(1.5)  # poller cycle with no token: idle, no calls, no crash
row = db.one("SELECT status FROM plugins WHERE name='telegram-approval'")
assert row["status"] == "loaded", row["status"]
tg_mod = manager._loaded["telegram-approval"].module
# chat_id stays empty -> the poller idles; only the scrub path is exercised
manager.set_secret("telegram-approval", "bot_token", "SECRET")
assert tg_mod._scrub("https://api.telegram.org/botSECRET/getMe") == \
    "https://api.telegram.org/bot***/getMe"
assert manager.disable("telegram-approval")[0]

assert manager.enable("discord-approval")[0]
assert "discord_send" in actions.DISPATCH
time.sleep(1.5)
row = db.one("SELECT status FROM plugins WHERE name='discord-approval'")
assert row["status"] == "loaded", row["status"]
assert manager.disable("discord-approval")[0]
print("bundled telegram/discord load + idle (no token, no network): PASS")

# -------------------------------------------------------------- teardown
manager.shutdown()
assert not manager.loaded_names()
assert "telegram_send" not in actions.DISPATCH
assert "discord_send" not in actions.DISPATCH
sys.modules["aia.plugins.manager"].EXEC.shutdown(wait=False, cancel_futures=True)
print("clean unload: PASS")

print("TRANSPORT TESTS: ALL GREEN")
shutil.rmtree(TMP, ignore_errors=True)
