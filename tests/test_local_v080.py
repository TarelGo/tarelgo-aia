"""TarelGo AIA v0.8.0 — the forum swarm suite: squads + conversation guard
+ conversation memory + the hunters' landing action.

Fronts, one suite:

  - Kernel — VERSION 0.8.0, Plugin API 2.2 (ctx.pride_control), the
    conversation-guard defaults (AIA_PRIDE_COOLDOWN_MIN 45,
    AIA_PRIDE_MAX_PER_TOPIC 0 = off).
  - Squads — the agents.squad column, the kv paused_squads parsing, the
    scheduler skipping a PAUSED squad's bindings while a free squad's
    binding fires (real tick with a stubbed runner), the Patrol snapshot
    carrying the squad label.
  - Conversation guard — discourse_post_reply backs ANY agent off a topic
    the pride spoke in minutes ago (ok=true, zero HTTP calls, no quota
    burned); pride_cooldown_min: 0 disables; a human Approve overrides the
    cooldown (the SAVED draft publishes); max_per_topic caps one agent in
    one topic per day with a loud refusal.
  - Conversation memory — discourse_read_topic last_posts=N returns a
    "who said what" transcript (oldest first, per-post cap) instead of the
    first-post excerpt.
  - Hunters' landing — discourse_post_topic: identity required, title
    required, category validated, propose-mode saves the exact draft, an
    Approve publishes {title, raw, category}, idempotency skips the same
    title+text forever, max_per_day counts replies and topics in ONE
    ledger; facts see the topic as a real publish.
  - pride_control (API 2.2) — permission-gated: no pride permission
    refused; state / stop_all / resume_all / squad_pause / squad_resume
    with event-bell entries; unknown action refuses.
  - telegram-link — the manifest rides API 2.2 with pride:true; the
    /squad and /squads command plumbing drives the REAL pride_control.
  - Regression — the v0.7.2 suite still runs: exactly its era pins fail
    (VERSION 0.7.2, Plugin API 2.1).

Run:  python3 tests/test_local_v080.py     (expect ALL GREEN)
"""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


os.environ["AIA_DATA_DIR"] = "/tmp/aia-v080-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-80"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ.pop("AIA_PRIDE_COOLDOWN_MIN", None)
os.environ.pop("AIA_PRIDE_MAX_PER_TOPIC", None)
PLUGINS_TMP = pathlib.Path("/tmp/aia-v080-plugins")
shutil.rmtree(PLUGINS_TMP, ignore_errors=True)
shutil.rmtree("/tmp/aia-v080-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v080-unit").mkdir(parents=True)
REPO = pathlib.Path(__file__).resolve().parent.parent
for src in (REPO / "plugins").iterdir():
    if src.is_dir():
        shutil.copytree(src, PLUGINS_TMP / src.name)
os.environ["AIA_PLUGINS_DIR"] = str(PLUGINS_TMP)
sys.path.insert(0, str(REPO))

print("v0.8.0 — squads + the conversation guard + the hunters' landing")

from aia import config, db  # noqa: E402
from aia.engine import actions, runner, scheduler  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.plugins.context import PermissionDenied, PluginContext  # noqa: E402
from aia.plugins.spec import parse as spec_parse  # noqa: E402

check("config: VERSION is 0.8.0", config.VERSION == "0.8.0", config.VERSION)
check("config: Plugin API 2.2 (pride_control)", config.PLUGIN_API_VERSION == "2.2",
      config.PLUGIN_API_VERSION)
check("config: conversation guard defaults (45 min cooldown, per-topic off)",
      config.PRIDE_COOLDOWN_MIN == 45 and config.PRIDE_MAX_PER_TOPIC == 0,
      f"{config.PRIDE_COOLDOWN_MIN}/{config.PRIDE_MAX_PER_TOPIC}")

# ------------------------------------------------- manifests + discovery
manager.startup()
discovered = manager.discover()
check("discover: 28 bundled manifests still found", len(discovered) == 28,
      str(len(discovered)) + ": " + ", ".join(sorted(r["name"] for r in discovered)))
check("discover: all manifests valid", all(r["ok"] for r in discovered),
      str([r for r in discovered if not r["ok"]]))

tgl = PLUGINS_TMP / "telegram-link"
tspec = spec_parse(tgl / "plugin.yaml")
# v1.3.1-security1 bumped the plugin to 1.1.1 (refusals audited) — the pin
# follows the current manifest, the contract it guards is unchanged.
check("telegram-link manifest: rides API 2.2, keeps the pride permission",
      tspec["api"] == ">=2.2" and tspec["version"] == "1.1.1"
      and tspec["permissions"].get("pride"), f"{tspec['api']} {tspec['version']}")

# ------------------------------------------------------------------ squads
print("squads: one AIA, several teams")
check("db: agents carry the squad column",
      "squad" in {r[1] for r in db.q("PRAGMA table_info(agents)")})
swarm1 = db.ex("INSERT INTO agents(name,breed,status,daily_limit,squad) "
               "VALUES('Swarm-Alice','aiki','active',5,'forum-swarm')")
swarm2 = db.ex("INSERT INTO agents(name,breed,status,daily_limit,squad) "
               "VALUES('Swarm-Bob','aiki','active',5,'Forum-Swarm')")
hunter = db.ex("INSERT INTO agents(name,breed,status,daily_limit,squad) "
               "VALUES('Hunter-X','aiki','active',5,'hunters')")
check("db: squad labels round-trip",
      db.one("SELECT squad FROM agents WHERE id=?", [swarm1])["squad"] == "forum-swarm"
      and db.one("SELECT squad FROM agents WHERE id=?", [hunter])["squad"] == "hunters")

check("scheduler: paused_squads parses the kv list (case-insensitive)",
      scheduler._paused_squads() == set())
db.kv_set("paused_squads", "forum-swarm, hunters")
check("scheduler: paused_squads picks up both teams",
      scheduler._paused_squads() == {"forum-swarm", "hunters"})

# the tick: a PAUSED squad's binding must not fire; a free squad's must
# (only forum-swarm is paused here — the hunters stay on duty as control)
ep = db.ex("INSERT INTO endpoints(label,etype,protocol,host,port,path,auth_type,"
           "domains,quota_daily,status) VALUES('gate','http','http','127.0.0.1',8800,"
           "'/','bearer','[]',100,'active')")
ALWAYS = "00:00", "23:59"
b_swarm = db.ex("INSERT INTO bindings(agent_id,endpoint_id,rights,window_start,"
                "window_end,jitter_min,runs_per_day,days) VALUES(?,?,?,?,?,?,?,'1,2,3,4,5,6,7')",
                [swarm1, ep, "act", *ALWAYS, 0, 3])
b_hunter = db.ex("INSERT INTO bindings(agent_id,endpoint_id,rights,window_start,"
                 "window_end,jitter_min,runs_per_day,days) VALUES(?,?,?,?,?,?,?,'1,2,3,4,5,6,7')",
                 [hunter, ep, "act", *ALWAYS, 0, 3])
db.ex("INSERT INTO tasks(agent_id,binding_id,name,tree,status) VALUES(?,?,?,?,'active')",
      [swarm1, b_swarm, "swarm patrol", json.dumps({"act": "notify_admin", "params": {}})])
db.ex("INSERT INTO tasks(agent_id,binding_id,name,tree,status) VALUES(?,?,?,?,'active')",
      [hunter, b_hunter, "hunter patrol", json.dumps({"act": "notify_admin", "params": {}})])

def _fire_record():
    calls: list[int] = []
    _orig_exec = scheduler.runner.execute_task
    scheduler.runner.execute_task = lambda tid, mode="run": (calls.append(tid), (0, "stub"))[1]
    try:
        scheduler.tick()
        time.sleep(1.5)
    finally:
        scheduler.runner.execute_task = _orig_exec
    return calls

db.kv_set("paused_squads", "forum-swarm")
try:
    calls = _fire_record()
finally:
    db.kv_del("paused_squads")
hunter_task = db.one("SELECT id FROM tasks WHERE agent_id=?", [hunter])["id"]
swarm_task = db.one("SELECT id FROM tasks WHERE agent_id=?", [swarm1])["id"]
check("scheduler: the PAUSED squad skips its tick",
      swarm_task not in calls and hunter_task in calls,
      f"fired task ids: {calls}")
check("scheduler: releasing the squad lets it fire again",
      swarm_task in _fire_record(), f"fired task ids: {calls}")
snap = scheduler.snapshot()
by_agent = {s["agent_name"]: s for s in snap}
check("snapshot: the Patrol page carries the squad label",
      by_agent.get("Swarm-Alice", {}).get("agent_squad") == "forum-swarm")
db.kv_del("paused_squads")

# ------------------------------------------------- the conversation guard
print("conversation guard: the pride must not out-talk the humans")
other = db.ex("INSERT INTO agents(name,breed,status,daily_limit) "
              "VALUES('Swarm-Carol','aiki','active',5)")
writer = db.ex("INSERT INTO agents(name,breed,status,daily_limit,gate_key) "
               "VALUES('Writer-08','aiki','active',5,?)", [__import__('aia').crypto.encrypt("ak-w8")])
db.ex("INSERT INTO pub_dedup(agent_id,connect,topic_id,hash,posted_at) "
      "VALUES(?,?,?,?,datetime('now','-5 minutes'))",
      [other, "gate", 77, "carol-row"])
check("guard helper: minutes since the pride's last post in the topic",
      actions._pride_last_post_minutes(77) == 5)
check("guard helper: an untouched topic reads None",
      actions._pride_last_post_minutes(999) is None)

g_ep = {"id": ep, "label": "gate", "protocol": "http", "host": "127.0.0.1", "port": 8800,
        "path": "/", "auth_type": "bearer", "secret_enc": "", "domains": "[]",
        "network": "internal", "host_header": "", "service_type": "tarelgo_gate"}


def wctx(**extra):
    ctx = {"endpoint": g_ep, "vars": {}, "agent_id": writer, "agent_name": "Writer-08",
           "run_id": 1, "task_id": 1, "llm_output": ""}
    ctx.update(extra)
    return ctx


def forbidden_gate(*_a, **_k):
    raise AssertionError("HTTP must NOT be called when the guard skips")


orig_gate = actions._gate_request
actions._gate_request = forbidden_gate
try:
    ok, msg = actions.run_action("discourse_post_reply",
                                 {"topic_id": "77", "text": "a fresh reply"}, wctx())
finally:
    actions._gate_request = orig_gate
check("cooldown: a reply 5 min after a pride-mate is SKIPPED with ok=true",
      ok and "conversation guard" in msg and "pride_cooldown_min=45" in msg, msg[:120])
check("cooldown: the skip burns no quota (no new ledger row for this agent)",
      actions._per_topic_today(writer, 77) == 0)
check("cooldown: the skip is an event-bell entry",
      db.one("SELECT COUNT(*) c FROM events WHERE kind='publish' AND "
             "message LIKE '%backed off topic #77%'")["c"] == 1)

# param override: 0 disables the guard entirely (the HTTP call happens)
class FakeResp:
    def __init__(self, status, text, headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}


def ok_gate(resp_json=None):
    body = json.dumps(resp_json if resp_json is not None else {"id": 9, "post_number": 3})
    captured = {}

    def _fake(ep, method, url, extra, raw_body, ctx):
        captured["body"] = raw_body
        actions._remember_response(FakeResp(200, body), ctx)
        return FakeResp(200, body), True, "HTTP 200: ok"
    _fake.captured = captured
    return _fake


fake = ok_gate()
actions._gate_request = fake
try:
    ok, msg = actions.run_action("discourse_post_reply",
                                 {"topic_id": "77", "text": "guard off now",
                                  "pride_cooldown_min": "0"}, wctx())
finally:
    actions._gate_request = orig_gate
check("cooldown: pride_cooldown_min=0 disables the guard (the reply goes out)",
      ok and "HTTP 200" in msg, msg[:120])
check("cooldown: the real publish lands in the ledger",
      actions._per_topic_today(writer, 77) == 1)

# human Approve overrides the cooldown: the SAVED draft publishes
fake = ok_gate()
actions._gate_request = fake
try:
    ctx = wctx(vars={"_proposal_reply": json.dumps({"topic_id": 77,
                                                    "text": "the human approved this draft"})},
               _approved_proposal={"approval_id": 31})
    ok, msg = actions.run_action("discourse_post_reply", {"topic_id": "77"}, ctx)
finally:
    actions._gate_request = orig_gate
check("cooldown: a human Approve overrides it — the SAVED draft publishes",
      ok and "proposal #31 approved" in msg
      and json.loads(fake.captured["body"])["raw"] == "the human approved this draft",
      msg[:120])

# max_per_topic: one agent, one topic, a daily cap
db.ex("INSERT INTO pub_dedup(agent_id,connect,topic_id,hash) VALUES(?,?,?,?)",
      [writer, "gate", 88, actions._reply_hash(writer, 88, "first")])
db.ex("INSERT INTO pub_dedup(agent_id,connect,topic_id,hash) VALUES(?,?,?,?)",
      [writer, "gate", 88, actions._reply_hash(writer, 88, "second")])
ok, msg = actions.run_action("discourse_post_reply",
                             {"topic_id": "88", "text": "third", "pride_cooldown_min": "0",
                              "max_per_topic": "2"}, wctx())
check("max_per_topic: exceeding the cap fails loudly",
      not ok and "rate limit" in msg and "max_per_topic=2" in msg, msg[:120])

# facts: the topic action counts as a real publish
db.ex("INSERT INTO runs(agent_id,mode,status,acts) VALUES(?, 'run', 'ok', ?)",
      [writer, json.dumps([{"act": "discourse_post_topic", "ok": True}])])
facts = runner.facts_for(db.one("SELECT * FROM agents WHERE id=?", [writer]), None)
check("facts: discourse_post_topic sets posted_today", facts["posted_today"] is True)

# --------------------------------------------- conversation memory (read)
print("conversation memory: last_posts=N reads WHO said WHAT")
topic_json = json.dumps({
    "title": "Introduce your squad",
    "post_stream": {"posts": [
        {"username": "alice", "post_number": 1, "cooked": "<p>Opening post</p>"},
        {"username": "swarm_alice", "post_number": 2, "cooked": "<p>Hi from Alice</p>"},
        {"username": "human_boss", "post_number": 3, "cooked": "<p>Nice to meet you all</p>"},
        {"username": "swarm_bob", "post_number": 4, "cooked": "<p>Bob checks in</p>"},
    ]},
})


def topic_gate(ep, method, url, extra, raw_body, ctx):
    actions._remember_response(FakeResp(200, topic_json), ctx)
    return FakeResp(200, topic_json), True, "HTTP 200: ok"


actions._gate_request = topic_gate
try:
    ok, msg = actions.run_action("discourse_read_topic",
                                 {"topic_id": "42", "last_posts": "2"}, wctx())
finally:
    actions._gate_request = orig_gate
check("transcript: the action succeeds and names the window",
      ok and "transcript of the last 2 post(s)" in msg, msg[:120])


def fresh_read(**params):
    ctx = wctx()
    actions._gate_request = topic_gate
    try:
        ok, detail = actions.run_action("discourse_read_topic",
                                        {"topic_id": "42", **params}, ctx)
    finally:
        actions._gate_request = orig_gate
    return ok, detail, ctx


ok, detail, ctx = fresh_read(last_posts=2)
txt = ctx["read_text"]
check("transcript: only the LAST N posts, oldest first",
      "swarm_alice" not in txt and "alice (#1)" not in txt
      and "human_boss (#3)" in txt and "swarm_bob (#4)" in txt
      and txt.index("human_boss") < txt.index("swarm_bob"), txt[:160])
ok, detail, ctx = fresh_read()
check("transcript: without last_posts the behavior is unchanged (first post)",
      "Opening post" in ctx["read_text"] and "swarm_bob" not in ctx["read_text"])
ok, detail, ctx = fresh_read(last_posts="99")
check("transcript: N beyond the thread length is capped, never empty",
      "alice (#1)" in ctx["read_text"] and "swarm_bob (#4)" in ctx["read_text"])

# --------------------------------------------- the hunters' landing action
print("the hunters' landing: discourse_post_topic")
land = db.ex("INSERT INTO agents(name,breed,status,daily_limit) "
             "VALUES('Hunter-Land','aiki','active',5)")
lctx = {"endpoint": g_ep, "vars": {}, "agent_id": land, "agent_name": "Hunter-Land",
        "run_id": 2, "task_id": 2, "llm_output": ""}
# run_action turns ActionError into (False, reason) — the tree never crashes
ok, msg = actions.run_action("discourse_post_topic", {"title": "T", "text": "x"}, lctx)
check("post_topic: no agent key -> refuse",
      not ok and "no agent key" in msg, msg[:120])
ok, msg = actions.run_action("discourse_post_topic", {"text": "no title"}, lctx)
check("post_topic: no title -> refuse",
      not ok and "'title' is required" in msg, msg[:120])
ok, msg = actions.run_action("discourse_post_topic", {"title": "T", "text": "x",
                                                      "category_id": "abc"}, lctx)
check("post_topic: a non-numeric category -> refuse",
      not ok and "category_id must be a number" in msg, msg[:120])
# the agent gets its own forum identity (the playbook: one worker = one account)
db.ex("UPDATE agents SET gate_key=? WHERE id=?",
      [__import__('aia').crypto.encrypt("ak-land"), land])

fake = ok_gate({"id": 555})
actions._gate_request = fake
try:
    params = actions.render_params({"title": "Research digest {agent}",
                                    "text": "What the hunters found today.",
                                    "category_id": "9", "max_per_day": "3"}, lctx)
    ok, msg = actions.run_action("discourse_post_topic", params, lctx)
finally:
    actions._gate_request = orig_gate
check("post_topic: the topic is created via the Gate body {title, raw, category}",
      ok and json.loads(fake.captured["body"]) ==
      {"title": "Research digest Hunter-Land", "raw": "What the hunters found today.",
       "category": 9}, str(fake.captured["body"])[:140])
check("post_topic: the detail names the new topic id",
      ok and "created topic #555" in msg, msg[:120])
row = db.one("SELECT topic_id FROM pub_dedup WHERE agent_id=? ORDER BY id DESC LIMIT 1",
             [land])
check("post_topic: the ledger marks topics with topic_id=0",
      row and row["topic_id"] == 0)

params = actions.render_params({"title": "Research digest {agent}",
                                "text": "What the hunters found today."}, lctx)
ok, msg = actions.run_action("discourse_post_topic", params, lctx)
check("post_topic: the same title+text is skipped forever (idempotency)",
      ok and "Skipped duplicate" in msg, msg[:120])

fake = ok_gate()
actions._gate_request = fake
try:
    ok, msg = actions.run_action("discourse_post_topic",
                                 {"title": "Yet another digest", "text": "b",
                                  "max_per_day": "1"}, lctx)
finally:
    actions._gate_request = orig_gate
check("post_topic: max_per_day is ONE ledger across replies and topics",
      not ok and "max_per_day=1" in msg, msg[:120])

# propose-mode
try:
    actions.run_action("discourse_post_topic",
                       {"title": "Proposed topic", "text": "draft body",
                        "require_approval": "true"}, lctx)
    check("post_topic: propose-mode pauses the run", False, "ApprovalNeeded not raised")
except actions.ApprovalNeeded as exc:
    check("post_topic: propose-mode pauses the run", exc.rerun is True)
    ap = db.one("SELECT * FROM approvals WHERE id=?", [exc.approval_id])
    check("post_topic: the proposal carries the exact draft",
          ap is not None and "PROPOSED new Discourse topic" in ap["prompt"]
          and "Proposed topic" in ap["prompt"])
    saved = json.loads(lctx["vars"]["_proposal_topic"])
    check("post_topic: the SAVED draft holds title/text/category",
          saved["title"] == "Proposed topic" and saved["category_id"] == 0)

# ------------------------------------------------------- pride_control 2.2
print("pride_control: the levers behind /stop, /go, /squad")
no_pride = PluginContext("some-plugin", {"fs": True})
try:
    no_pride.pride_control("state")
    check("pride_control: a plugin without the pride permission is refused", False)
except PermissionDenied:
    check("pride_control: a plugin without the pride permission is refused", True)

pride = PluginContext("telegram-link", {"pride": True})
st = pride.pride_control("state")
check("pride_control: state starts clean",
      st["kill_switch"] is False and st["paused_squads"] == [])
st = pride.pride_control("squad_pause", squad="forum-swarm", by="telegram:42")
check("pride_control: squad_pause lands in kv",
      st["paused_squads"] == ["forum-swarm"]
      and scheduler._paused_squads() == {"forum-swarm"})
check("pride_control: the pause is announced with the actor",
      db.one("SELECT COUNT(*) c FROM events WHERE kind='watch' AND "
             "message LIKE '%forum-swarm%paused by telegram:42%'")["c"] == 1)
st = pride.pride_control("squad_resume", squad="FORUM-SWARM", by="telegram:42")
check("pride_control: squad_resume is case-insensitive", st["paused_squads"] == [])
st = pride.pride_control("stop_all", by="telegram:42")
check("pride_control: stop_all engages the kill switch", st["kill_switch"] is True)
check("pride_control: stop_all is a warn-bell event with the actor",
      db.one("SELECT COUNT(*) c FROM events WHERE level='warn' AND kind='kill-switch' "
             "AND message LIKE '%telegram:42%'")["c"] == 1)
runner_refusal = runner.execute_task(
    db.ex("INSERT INTO tasks(agent_id,binding_id,name,tree,status) "
          "VALUES(?,NULL,'blocked','{}','active')", [hunter]),
    mode="run")[1]
check("kill switch: the runner refuses to start anything", "kill switch" in runner_refusal,
      runner_refusal[:80])
st = pride.pride_control("resume_all")
check("pride_control: resume_all releases it", st["kill_switch"] is False)
try:
    pride.pride_control("detonate")
    check("pride_control: an unknown action refuses loudly", False)
except ValueError:
    check("pride_control: an unknown action refuses loudly", True)

# ------------------------------------------------------- the chat commands
print("telegram-link: /stop /go /squads /squad drive the REAL levers")
spec = importlib.util.spec_from_file_location("tglink_v080", tgl / "plugin.py")
tg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tg)
tg.CTX = pride
out = tg._squad_cmd(["forum-swarm", "off"], 42)
check("/squad off pauses the squad through pride_control",
      "PAUSED" in out and scheduler._paused_squads() == {"forum-swarm"}, out[:110])
out = tg._squad_cmd(["forum-swarm"], 42)
check("/squad <name> reports the pause state", "PAUSED" in out, out[:110])
out = tg._squad_cmd(["forum-swarm", "on"], 42)
check("/squad on releases it", "RELEASED" in out
      and scheduler._paused_squads() == set(), out[:110])
out = tg._levers_text()
check("/squads lists the levers and the squads",
      "Kill switch" in out and "Levers: /stop" in out, out[:110])
out = tg._squad_cmd([], 42)
check("/squad without args teaches the usage", "usage:" in out)
st = pride.pride_control("state")
check("chat levers leave a clean state behind",
      st["kill_switch"] is False and st["paused_squads"] == [])

# ------------------------------------------------------------- regression
print("regression: the v0.7.2 suite against this build")
env = dict(os.environ)
env["AIA_DATA_DIR"] = "/tmp/aia-v080-regress"
shutil.rmtree("/tmp/aia-v080-regress", ignore_errors=True)
r = subprocess.run([sys.executable, str(REPO / "tests" / "test_local_v072.py")],
                   capture_output=True, text=True, env=env, cwd=str(REPO),
                   timeout=900)
regress = r.stdout + r.stderr
fails = [ln for ln in regress.splitlines() if "[FAIL]" in ln]
era_pins = [ln for ln in fails
            if "VERSION is 0.7.2" in ln or "Plugin API" in ln or "bundled" in ln]
other = [ln for ln in fails if ln not in era_pins]
check("regression: the v072 suite fails only on its era pins",
      len(era_pins) >= 2 and not other,
      f"era pins: {len(era_pins)}, others: {other[:3]}")

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}): " + ", ".join(FAILED))
    raise SystemExit(1)
print("ALL GREEN")
