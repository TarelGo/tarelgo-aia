"""TarelGo AIA v0.4.2 — LLM fixes, The Pride UI, AI safety unit suite.

Covers the v0.4.2 feature request:
  - LLM fixes: LLM_TIMEOUT_SEC (default 120), Settings-page overrides
    (kv wins over .env without a restart), OpenRouter default moved to a
    served free model;
  - AI safety: idempotency ledger (pub_dedup, "Skipped duplicate"),
    max_per_day cap, 429 Retry-After parsing/policy, action watchdog;
  - "Propose, don't publish": require_approval stores the draft, pauses
    the run, and only an Approve re-runs the action which posts the SAVED
    draft; reject/expiry integrates as False without posting;
  - The Pride: menu/terminology renames, BREED -> ROLE column, role
    badge tooltips, clone-with-name, LLM settings card.

Run:  python3 tests/test_local_v042.py     (expect ALL GREEN)
Wire-level behavior (real HTTP against a Gate AI stub, including a 429
Retry-After cycle) lives in scripts/bugrepro_v042.py.
"""
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import time

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v042-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "0"
os.environ["AIA_SERVICE_TOKEN"] = "unit-shared-token"
shutil.rmtree("/tmp/aia-v042-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v042-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


from aia import config, crypto, db  # noqa: E402
from aia.engine import actions, providers, runner, tree  # noqa: E402

# ---------------------------------------------------------------- version
check("config: VERSION is 0.4.5 or later", tuple(int(x) for x in config.VERSION.split(".")) >= (0, 4, 5), config.VERSION)
check("config: LLM_TIMEOUT_SEC default 120", config.LLM_TIMEOUT_SEC == 120, str(config.LLM_TIMEOUT_SEC))
check("config: watchdog default 240", config.ACTION_WATCHDOG_SEC == 240, str(config.ACTION_WATCHDOG_SEC))
check("config: 429 cap default 120", config.RETRY_AFTER_MAX_SEC == 120, str(config.RETRY_AFTER_MAX_SEC))
check("config: openrouter default is a served free model",
      config.PROVIDERS["openrouter"]["model"] == "google/gemma-4-31b-it:free",
      config.PROVIDERS["openrouter"]["model"])
check("config: role names (The Pride)",
      config.BREED_ROLES == {"aia": "Prime (Manager)", "aiki": "Hunter (Worker)",
                             "neuro": "Advisor (Thinker)"})

# ----------------------------------------------------- providers runtime overrides
check("providers: timeout() follows config", providers.timeout() == 120.0)
db.kv_set("llm_timeout_sec", "150")
check("providers: kv timeout override wins", providers.timeout() == 150.0)
db.kv_set("llm_openrouter_model", "google/gemma-4-26b-a4b-it:free")
conf = providers.conf_for("openrouter")
check("providers: kv model override wins over .env",
      conf["model"] == "google/gemma-4-26b-a4b-it:free", conf["model"])
db.kv_set("llm_groq_key", crypto.encrypt("gsk_unit_key"))
check("providers: kv key (encrypted at rest) is picked up",
      providers.conf_for("groq")["key"] == "gsk_unit_key")
check("providers: kv key value is not stored in the clear",
      "gsk_unit_key" not in (db.kv_get("llm_groq_key") or ""))
check("providers: groq becomes available with a kv-only key",
      "groq" in providers.available_providers())
db.kv_del("llm_groq_key")
db.kv_del("llm_openrouter_model")
db.kv_del("llm_timeout_sec")

# ------------------------------------------------- dedup ledger (idempotency)
aid = db.ex("INSERT INTO agents(name,breed,gate_key) VALUES('Writer-01','aiki',?)",
            [crypto.encrypt("ak-writer")])
check("actions: hash is stable and text-sensitive",
      actions._reply_hash(aid, 15, "hello") == actions._reply_hash(aid, 15, "hello")
      and actions._reply_hash(aid, 15, "hello") != actions._reply_hash(aid, 15, "hello!"))
actions._dedup_record(aid, 15, "hello", "gate")
check("dedup: hit for the same agent+topic+text", actions._dedup_hit(aid, 15, "hello"))
check("dedup: no hit for different text", not actions._dedup_hit(aid, 15, "hello!"))
check("dedup: no hit for a different agent",
      not actions._dedup_hit(aid + 1, 15, "hello"))
check("dedup: posted_today counts", actions._posted_today(aid) == 1)

# ------------------------------------------------- post_reply proposal flow
g_ep = {"id": 1, "label": "gate", "protocol": "http", "host": "127.0.0.1", "port": 9,
        "path": "/", "auth_type": "bearer", "secret_enc": "", "domains": "[]",
        "network": "public", "host_header": "", "service_type": "tarelgo_gate"}
pctx = {"endpoint": g_ep, "vars": {}, "agent_id": aid, "agent_name": "Writer-01",
        "run_id": 1, "task_id": 1, "llm_output": "Draft text for the gates."}
try:
    actions.run_action("discourse_post_reply",
                       {"topic_id": "15", "require_approval": "true"}, pctx)
    check("proposal: pauses the run", False, "ApprovalNeeded not raised")
except actions.ApprovalNeeded as exc:
    check("proposal: pauses the run", True)
    check("proposal: rerun requested", exc.rerun is True)
    ap = db.one("SELECT * FROM approvals WHERE id=?", [exc.approval_id])
    check("proposal: approval row carries the draft",
          ap is not None and "PROPOSED Discourse reply" in ap["prompt"]
          and "Draft text for the gates." in ap["prompt"])
    check("proposal: transport hint = telegram", ap["plugin"] == "telegram")
    saved = json.loads(pctx["vars"]["_proposal_reply"])
    check("proposal: exact draft saved in run vars",
          saved["text"] == "Draft text for the gates." and saved["topic_id"] == 15)

# approved second pass: monkeypatched transport — the SAVED draft is posted
posted = {}


def fake_gate_request(ep, method, url, extra, body, ctx):
    posted["body"] = json.loads(body) if body else None
    return object(), True, "HTTP 200: ok"


orig_gate = actions._gate_request
actions._gate_request = fake_gate_request
pctx["_approved_proposal"] = {"approval_id": 999}
ok, msg = actions.run_action("discourse_post_reply", {"topic_id": "15"}, pctx)
actions._gate_request = orig_gate
check("proposal: approved pass publishes", ok, msg[:120])
check("proposal: the SAVED draft went out (not a re-render)",
      posted.get("body") == {"topic_id": 15, "raw": "Draft text for the gates."},
      json.dumps(posted.get("body") or {}))
check("proposal: one dedup row per real post", actions._posted_today(aid) == 2)
check("proposal: draft var cleaned after publish",
      "_proposal_reply" not in (pctx.get("vars") or {}))

# duplicate skip: ok=true, "Skipped duplicate"
ok, msg = actions.run_action("discourse_post_reply",
                             {"topic_id": "15", "text": "hello"}, pctx)
check("dedup: same text to the same topic is skipped with ok=true",
      ok and "Skipped duplicate" in msg, msg[:120])

# max_per_day
ok, msg = actions.run_action("discourse_post_reply",
                             {"topic_id": "16", "text": "fresh text",
                              "max_per_day": "1"}, pctx)
check("rate limit: exceeded cap fails loudly",
      not ok and "rate limit" in msg and "max_per_day=1" in msg, msg[:120])

# ------------------------------------------------- 429 Retry-After policy
class FakeResp:
    def __init__(self, status, retry):
        self.status_code = status
        self.text = "rate limited"
        self._retry = retry
        self.headers = {"Retry-After": retry} if retry is not None else {}


check("retry-after: delta-seconds parsed", actions._retry_after_seconds(FakeResp(429, "45")) == 45)
check("retry-after: unparseable -> polite default",
      actions._retry_after_seconds(FakeResp(429, "soon")) == 30)
check("retry-after: missing header -> default",
      actions._retry_after_seconds(FakeResp(429, None)) == 30)
check("retry-after: negative impossible",
      actions._retry_after_seconds(FakeResp(429, "0")) == 0)

# cap logic: a demand above the cap must fail WITHOUT sleeping/hammering
class _FakeClient:
    """Stands in for httpx.Client: always answers 429 Retry-After: 3600."""
    calls = 0

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def request(self, method, url, headers=None, content=None):
        _FakeClient.calls += 1

        class R:
            status_code = 429
            text = "slow down"
            headers = {"Retry-After": "3600"}

        return R()


orig_client = actions.httpx.Client
orig_sleep = actions.time.sleep
orig_cap = config.RETRY_AFTER_MAX_SEC
config.RETRY_AFTER_MAX_SEC = 120
actions.httpx.Client = _FakeClient
actions.time.sleep = lambda s: (_ for _ in ()).throw(AssertionError("must not sleep when the demand exceeds the cap"))
try:
    _, ok, detail = actions._gate_request(g_ep, "GET", "http://127.0.0.1:9/discourse/topics/1",
                                          {}, None, {})
finally:
    actions.httpx.Client = orig_client
    actions.time.sleep = orig_sleep
    config.RETRY_AFTER_MAX_SEC = orig_cap
check("429 policy: demand above the cap refuses without hammering",
      not ok and "429" in detail and "without hammering" in detail, detail[:120])
check("429 policy: exactly one request was made", _FakeClient.calls == 1)

# ------------------------------------------------- watchdog + rerun interpreter
saved_watch = config.ACTION_WATCHDOG_SEC
config.ACTION_WATCHDOG_SEC = 1
slow_ctx = {"facts": {}, "acts": [], "vars": {}}
ok, detail = tree._run_guarded(lambda n, p, c: (time.sleep(1.6), (True, "late"))[1],
                               "generate_text", {}, slow_ctx)
config.ACTION_WATCHDOG_SEC = saved_watch
check("watchdog: hung action is abandoned with a loud detail",
      ok is False and "watchdog" in detail and "abandoned" in detail, detail[:100])
ok, detail = tree._run_guarded(lambda n, p, c: (True, "fast"), "notify_admin", {}, slow_ctx)
check("watchdog: a fast action passes through untouched", ok and detail == "fast")

calls = []


def stub_action(name, params, ctx):
    calls.append({"approved": ctx.get("_approved_proposal"), "params": params})
    if len(calls) == 1:
        raise actions.ApprovalNeeded(777, rerun=True)
    return True, f"posted (proposal #{ctx.get('_approved_proposal', {}).get('approval_id')})"


t = {"act": "discourse_post_reply", "params": {"topic_id": "5", "text": "x"}}
ctx2 = {"facts": {}, "acts": [], "vars": {}}
status, ok, trace, state = tree.execute(t, ctx2, stub_action)
check("rerun: first pass pauses with approval_id",
      status == "paused" and state.get("approval_id") == 777)
frames = state["frames"]
frames[-1]["verdict"] = True
frames[-1]["verdict_detail"] = "approved by telegram:1"
status, ok, trace, state = tree.execute(t, ctx2, stub_action, state={"frames": frames})
check("rerun: after Approve the SAME node re-runs and finishes ok",
      status == "done" and ok, f"status={status} ok={ok}")
check("rerun: the action saw the one-shot _approved_proposal flag",
      len(calls) == 2 and calls[1]["approved"] == {"approval_id": 777})
check("rerun: the flag never leaks into later actions",
      "_approved_proposal" not in ctx2)

# reject path: integrates False, the action never runs again
calls.clear()
ctx3 = {"facts": {}, "acts": [], "vars": {}}
status, ok, trace, state = tree.execute(t, ctx3, stub_action)
frames = state["frames"]
frames[-1]["verdict"] = False
frames[-1]["verdict_detail"] = "rejected by telegram:1"
status, ok, trace, state = tree.execute(t, ctx3, stub_action, state={"frames": frames})
check("rerun: reject integrates False without a second run",
      status == "done" and ok is False and len(calls) == 1)

# ------------------------------------------------- migration of pre-0.4.2 DB
legacy = sqlite3.connect(":memory:")
legacy.executescript(
    "CREATE TABLE runs(id INTEGER PRIMARY KEY, status TEXT);"
    "CREATE TABLE endpoints(id INTEGER PRIMARY KEY, label TEXT);"
    "CREATE TABLE agents(id INTEGER PRIMARY KEY, name TEXT, breed TEXT,"
    " status TEXT DEFAULT 'active', fail_count INTEGER DEFAULT 0);"
    "CREATE TABLE orders(id INTEGER PRIMARY KEY, ts TEXT, text TEXT, status TEXT DEFAULT 'new', suggestion TEXT DEFAULT '');"
    "CREATE TABLE audit_log(id INTEGER PRIMARY KEY, ts TEXT, ip TEXT, actor TEXT DEFAULT 'admin', action TEXT, details TEXT DEFAULT '');")
db._migrate(legacy)
tabs = {r[0] for r in legacy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
legacy.close()
check("schema: pub_dedup exists in fresh DBs",
      db.one("SELECT name FROM sqlite_master WHERE name='pub_dedup'") is not None)

# ------------------------------------------------- The Pride: UI surface
tpl = pathlib.Path(__file__).resolve().parent.parent / "aia" / "web" / "templates"
base = (tpl / "base.html").read_text()
check("ui: menu renamed Tasks/Pride/Patrol/Chat",
      ">Tasks</span>" in base and ">Pride</span>" in base
      and ">Patrol</span>" in base and ">Chat</span>" in base)
check("ui: no 'Chat NEURO' and no 'HERD' left in the shell (visible strings)",
      "Chat NEURO</span>" not in base and "ENTIRE HERD" not in base
      and "RESUME HERD" not in base and "the herd" not in base)
reg = (tpl / "registry.html").read_text()
check("ui: BREED column became ROLE", "th('Role', 'breed'" in reg and "th('Breed'" not in reg)
check("ui: role badge tooltips present (Prime/Hunter/Advisor)",
      "role_tips[r.breed]" in reg)
check("ui: clone popover asks for a name",
      'name="name"' in reg and "clone-pop" in reg)
settings_tpl = (tpl / "settings.html").read_text()
check("ui: Pride protection card", "Pride protection" in settings_tpl and "Herd protection" not in settings_tpl)
check("ui: LLM settings card with models/keys/timeout",
      "settings/llm" in settings_tpl and "llm_timeout" in settings_tpl
      and "{{ p.name }}_key" in settings_tpl)
watch_tpl = (tpl / "watch.html").read_text()
check("ui: Patrol wording", "Patrol — the pride's day plan" in watch_tpl)
app_src = (pathlib.Path(__file__).resolve().parent.parent / "aia" / "web" / "app.py").read_text()
check("api: /health carries pride (herd kept for compatibility)",
      '"pride"' in app_src and '"herd"' in app_src)
routes_agents_src = (pathlib.Path(__file__).resolve().parent.parent / "aia" / "web" / "routes_agents.py").read_text()
check("clone route: accepts the chosen name",
      'form.get("name")' in routes_agents_src)
routes_ops_src = (pathlib.Path(__file__).resolve().parent.parent / "aia" / "web" / "routes_ops.py").read_text()
check("settings route: POST /settings/llm exists",
      '"/settings/llm"' in routes_ops_src and "settings_llm" in routes_ops_src)

# ------------------------------------------------- facts integration still holds
db.ex("INSERT INTO runs(agent_id,mode,status,acts) VALUES(?,?,?,?)",
      [aid, "run", "ok", '[{"act": "discourse_post_reply", "ok": true}]'])
agent_row = db.one("SELECT * FROM agents WHERE id=?", [aid])
facts = runner.facts_for(agent_row, None)
check("facts: discourse_post_reply still sets posted_today", facts["posted_today"] is True)

# ------------------------------------------------------------- summary
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for f in FAILED:
        print("  -", f)
    sys.exit(1)
print("LOCAL v0.4.2 TESTS: ALL GREEN")
