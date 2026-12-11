"""TarelGo AIA v0.4.1 — Read-Think-Write loop unit suite.

Covers the engine side of the v0.4.1 feature request:
  - {llm_output} placeholder (alias of {text}) + numeric array indices in
    templates AND in the store action ({response.topic_list.topics.0.id});
  - discourse_read_topic / discourse_post_reply as core actions, their
    guards and identity handling (agent card key, no keys in trees);
  - agents.gate_key migration, masking discipline, YAML-free secrets;
  - facts: discourse_post_reply counts as a publish (posted_today).

Run:  python3 tests/test_local_v041.py     (expect ALL GREEN)
Wire-level behavior (real HTTP against a Gate AI stub) lives in the
developer regression: scripts/bugrepro_v041.py.
"""
import os
import pathlib
import shutil
import sqlite3
import sys

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v041-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "0"
os.environ["AIA_SERVICE_TOKEN"] = "unit-shared-token"
shutil.rmtree("/tmp/aia-v041-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v041-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


from aia import config, crypto, db  # noqa: E402
from aia.engine import actions, runner, tree  # noqa: E402

# ---------------------------------------------------------------- version
# (v0.4.2 note: this suite stays runnable across later 0.4.x releases;
# the exact version pin lives in tests/test_local_v042.py now.)
vers = tuple(int(x) for x in config.VERSION.split("."))
check("config: VERSION is 0.4.1 or later", vers >= (0, 4, 1), config.VERSION)
check("config: AIA_SERVICE_TOKEN read", config.SERVICE_TOKEN == "unit-shared-token")
check("registry: discourse actions are core",
      "discourse_read_topic" in actions.REGISTRY and "discourse_post_reply" in actions.REGISTRY)
check("registry: old actions intact",
      all(a in actions.REGISTRY for a in
          ("http_call", "visit_read", "check_replies", "post", "comment", "like",
           "generate_text", "store", "notify_admin", "wait_approval")))

# ------------------------------------------------------------- templates
CTX = {"vars": {"response": {"topic_list": {"topics": [
            {"id": 15, "title": "The Gates", "excerpt": "A forum about doors"}]}}},
       "llm_output": "It thinks.", "facts": {}}
check("walk: topics.0.id resolves", actions.resolve_var("response.topic_list.topics.0.id", CTX) == 15)
check("walk: topics.0.excerpt resolves",
      actions.resolve_var("response.topic_list.topics.0.excerpt", CTX) == "A forum about doors")
check("walk: out-of-range index is MISSING",
      actions.resolve_var("response.topic_list.topics.9.id", CTX) is actions._MISSING)
check("render: {text}", actions.render_template("x{text}x", CTX) == "xIt thinks.x")
check("render: {llm_output} alias", actions.render_template("x{llm_output}x", CTX) == "xIt thinks.x")
check("render: {response.topic_list.topics.0.title} inline",
      actions.render_template("re: {response.topic_list.topics.0.title}", CTX) == "re: The Gates")
check("render: unknown stays visible", actions.render_template("{nope}", CTX) == "{nope}")
ok, msg = actions.run_action("store", {"var": "last_topic_id",
                                       "path": "response.topic_list.topics.0.id"}, CTX)
check("store: numeric path works", ok and CTX["vars"]["last_topic_id"] == 15, msg)
check("store: int type preserved", isinstance(CTX["vars"]["last_topic_id"], int))
ok, msg = actions.run_action("store", {"var": "nope", "path": "response.x.y.z"}, CTX)
check("store: missing path fails loudly", not ok and "not found" in msg, msg[:100])

# ------------------------------------------------------------- guards
g_ep = {"id": 1, "label": "direct", "protocol": "http", "host": "example.org", "port": 80,
        "path": "/", "auth_type": "none", "secret_enc": "", "domains": "[]",
        "network": "public", "host_header": "", "service_type": "generic"}
ok, msg = actions.run_action("discourse_read_topic", {"topic_id": "1"}, {"endpoint": g_ep, "vars": {}})
check("guard: generic connect refused with a http_call hint",
      not ok and "TarelGo Gate AI Proxy" in msg and "http_call" in msg, msg[:120])
# gate-typed endpoint on a dead loopback port — nothing below ever leaves the machine
loop_ep = dict(g_ep, label="gate", host="127.0.0.1", port=9, auth_type="bearer",
               service_type="tarelgo_gate")
ok, msg = actions.run_action("discourse_read_topic", {"topic_id": "abc"},
                             {"endpoint": loop_ep, "vars": {}})
check("guard: non-numeric topic_id refused", not ok and "must be a number" in msg, msg[:100])

# ------------------------------------------------- identity (no keys in trees)
slug_ctx = {"agent_name": "Scribe 15"}
u, k = actions._agent_identity({}, slug_ctx)
check("identity: username derived from the agent name", u == "aia_scribe_15" and k == "", f"{u}/{k}")
u, k = actions._agent_identity({"username": "custom"}, slug_ctx)
check("identity: explicit username wins", u == "custom")
u, k = actions._agent_identity({"agent_key": "ak-inline"}, slug_ctx)
check("identity: params.agent_key wins", k == "ak-inline")
aid = db.ex("INSERT INTO agents(name,breed,gate_key) VALUES('Card Agent','aiki',?)",
            [crypto.encrypt("ak-from-card")])
u, k = actions._agent_identity({}, {"agent_name": "Card Agent", "agent_id": aid})
check("identity: key picked from the agent card (decrypted)", k == "ak-from-card", k[:12])

# ------------------------------------------------- post_reply validation
no_key_id = db.ex("INSERT INTO agents(name,breed) VALUES('NoKey Agent','aiki')")
pctx = {"endpoint": loop_ep, "vars": {}, "agent_id": no_key_id, "agent_name": "NoKey Agent"}
ok, msg = actions.run_action("discourse_post_reply", {"topic_id": "15"}, pctx)
check("post_reply: empty draft refused", not ok and "nothing to post" in msg, msg[:100])
ok, msg = actions.run_action("discourse_post_reply", {"topic_id": "15", "text": "hi"}, pctx)
check("post_reply: missing agent key refused with Registry hint",
      not ok and "Gate AI" in msg and "agent key" in msg, msg[:130])

# ------------------------------------------------- tree validation
tree.validate({"op": "THEN", "items": [
    {"act": "discourse_read_topic", "params": {"topic_id": "1"}},
    {"act": "discourse_post_reply", "params": {"topic_id": "1", "text": "hi"}}]})
check("tree: discourse_* validate", True)
try:
    tree.validate({"act": "discourse_read_typo", "params": {}})
    check("tree: typo refused", False)
except tree.TreeError:
    check("tree: typo refused", True)

# ------------------------------------------------- migration of pre-0.4.1 DB
legacy = sqlite3.connect(":memory:")
legacy.executescript(
    "CREATE TABLE runs(id INTEGER PRIMARY KEY, status TEXT);"
    "CREATE TABLE endpoints(id INTEGER PRIMARY KEY, label TEXT);"
    "CREATE TABLE agents(id INTEGER PRIMARY KEY, name TEXT, breed TEXT,"
    " status TEXT DEFAULT 'active', fail_count INTEGER DEFAULT 0);")
db._migrate(legacy)
lcols = {r[1] for r in legacy.execute("PRAGMA table_info(agents)")}
legacy.close()
check("migration: pre-0.4.1 agents table gains gate_key", "gate_key" in lcols)

# ------------------------------------------------- masking discipline
m = crypto.mask("ak-agent-15-discourse")
check("mask: stored key shows masked only", m.endswith("-course"[-6:]) or "****" in m, m)
check("mask: plaintext never equals mask", m != "ak-agent-15-discourse")

# ------------------------------------------------- facts integration
ep_row = db.one("SELECT * FROM endpoints LIMIT 1") or None
db.ex("INSERT INTO runs(agent_id,mode,status,acts) VALUES(?,?,?,?)",
      [aid, "run", "ok", '[{"act": "discourse_post_reply", "ok": true}]'])
agent_row = db.one("SELECT * FROM agents WHERE id=?", [aid])
facts = runner.facts_for(agent_row, ep_row)
check("facts: discourse_post_reply sets posted_today", facts["posted_today"] is True)
check("facts: plain read does not set posted_today",
      not facts["commented_today"] and not facts["liked_today"])

# ------------------------------------------------------------- summary
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for f in FAILED:
        print("  -", f)
    sys.exit(1)
print("LOCAL v0.4.1 TESTS: ALL GREEN")
