"""TarelGo AIA v0.5.0 — Wave A unit suite: Notify Hub + the connect wave.

Fronts, one suite:

  - Plugin API 1.4 (kernel) — the ingest door: /ingest/<plugin> with
    per-plugin bearer keys, body cap, daily cap, honest 4xx/5xx semantics,
    on_ingest hook dispatch through the plugin worker pool.
  - notify-hub v1.0 (TarelGo Notify Hub) — the queued dispatcher: telegram
    (Bot API stub), discord (webhook stub), smtp (fake smtplib transport),
    discourse PM (posts.json stub); dedupe window, retries with backoff,
    failure parking, queue stats.
  - webhook-hub v1.0 — universal inbound: hooks_json, HMAC signatures,
    IP allowlists, per-hook hourly caps, duplicate suppression, log and
    task modes (task mode submits a REAL kernel task with injected
    placeholders), hub_tail readback.
  - discourse-bridge v1.0 — Discourse webhooks in (signature + dedupe +
    category/keyword watch + reaction task), search/latest/topic/digest
    reads against a stub forum.
  - telegram-link v1.0 — the assistant bot against a Bot API stub: /help,
    /status (approvals + pride roster), /task, /remind (+firing), /ask
    (custom tree -> REAL task -> answer in chat), and the full HITL
    announce -> approve -> resumed-tree chain.

Run:  python3 tests/test_local_v050.py     (expect ALL GREEN)
"""
import hashlib
import hmac as hmac_mod
import http.server
import json
import os
import pathlib
import shutil
import smtplib
import sys
import threading
import time


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---- stub servers FIRST (their real ports feed the kernel env vars) ----

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def wait_for(fn, timeout=8.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


# ------------------------------------------------------------ stub servers
class StubTG(http.server.BaseHTTPRequestHandler):
    """Bot API stub: records sendMessage payloads, serves canned getUpdates."""
    messages: list = []       # (chat_id, text)
    updates: list = []        # pending fake updates

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode() or "{}")
        except ValueError:
            body = {}
        if "/sendMessage" in self.path:
            StubTG.messages.append((body.get("chat_id"), body.get("text")))
            self._json({"ok": True, "result": {"message_id": 1}})
            return
        self._json({"ok": False, "description": "unknown method"}, 400)

    def do_GET(self):
        if "/getUpdates" in self.path:
            ups = StubTG.updates[:]
            StubTG.updates = []
            self._json({"ok": True, "result": ups})
            return
        self._json({"ok": False, "description": "unknown"}, 400)


class StubDiscourse(http.server.BaseHTTPRequestHandler):
    """Forum stub: latest.json / search.json / t/{id}.json + posts.json PM
    receiver (records Api-Key headers and bodies)."""
    latest = {"topic_list": {"topics": []}}
    search = {"topics": [], "posts": []}
    topic = {}
    pms: list = []            # {"headers": {...}, "body": {...}}

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/latest.json":
            self._json(StubDiscourse.latest)
        elif path == "/search.json":
            self._json(StubDiscourse.search)
        elif path.startswith("/t/") and path.endswith(".json"):
            self._json(StubDiscourse.topic)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path.split("?")[0] == "/posts.json":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n).decode() or "{}")
            except ValueError:
                body = {}
            StubDiscourse.pms.append({
                "api_key": self.headers.get("Api-Key") or "",
                "api_username": self.headers.get("Api-Username") or "",
                "body": body,
            })
            self._json({"id": 777, "ok": True})
            return
        self._json({"error": "not found"}, 404)


class StubDiscord(http.server.BaseHTTPRequestHandler):
    contents: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode() or "{}")
        except ValueError:
            body = {}
        StubDiscord.contents.append(body.get("content"))
        self.send_response(204)
        self.end_headers()


class FailEverything(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _start(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


_tg_srv = _start(StubTG)
_disc_srv = _start(StubDiscourse)
_dc_srv = _start(StubDiscord)
_fail_srv = _start(FailEverything)
TG_PORT = _tg_srv.server_address[1]
DISC_PORT = _disc_srv.server_address[1]
DC_PORT = _dc_srv.server_address[1]
FAIL_PORT = _fail_srv.server_address[1]
TG_URL = f"http://127.0.0.1:{TG_PORT}"
DISC_URL = f"http://127.0.0.1:{DISC_PORT}"
DC_URL = f"http://127.0.0.1:{DC_PORT}"
FAIL_URL = f"http://127.0.0.1:{FAIL_PORT}"

# ---- kernel env: the TG base MUST be pinned before the kernel imports ----
os.environ["AIA_DATA_DIR"] = "/tmp/aia-v050-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_PLUGIN_INGEST_BODY_CAP"] = "1024"
os.environ["AIA_PLUGIN_INGESTS_PER_DAY"] = "500"
os.environ["AIA_TG_API_BASE"] = TG_URL
shutil.rmtree("/tmp/aia-v050-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v050-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

# ------------------------------------------------------------- boot kernel
print("v0.5.0 Wave A — unit suite")

from aia import config, db, crypto  # noqa: E402
from aia.engine import actions, tree  # noqa: E402
from aia.plugins import manager, spec as spec_mod  # noqa: E402
from aia.plugins.context import PermissionDenied, PluginContext  # noqa: E402

check("config: VERSION is 0.5.1", config.VERSION == "0.5.1", config.VERSION)
check("config: plugin api is 1.4",
      config.PLUGIN_API_VERSION == "1.4", config.PLUGIN_API_VERSION)
check("config: ingest body cap honored (env 1024)",
      config.PLUGIN_INGEST_BODY_CAP == 1024, str(config.PLUGIN_INGEST_BODY_CAP))
check("config: ingest daily cap honored (env 500)",
      config.PLUGIN_INGESTS_PER_DAY == 500, str(config.PLUGIN_INGESTS_PER_DAY))
check("config: TG base override points at the stub",
      config.TG_API_BASE == TG_URL, config.TG_API_BASE)

print("spec: API 1.4 permission surface")
SPEC_TMP = pathlib.Path("/tmp/aia-v050-spec")
SPEC_TMP.mkdir(exist_ok=True)
SYN = SPEC_TMP / "plugin.yaml"
SYN.write_text(
    "name: demo-x\nversion: 1.0.0\napi: \">=1.4\"\ndescription: d\n"
    "entry: plugin.py\npermissions:\n  ingest: true\nactions: []\n")
try:
    parsed = spec_mod.parse(SYN)
    check("spec: ingest permission accepted", parsed["permissions"]["ingest"], "")
except spec_mod.PluginSpecError as exc:
    check("spec: ingest permission accepted", False, str(exc))
SYN.write_text(SYN.read_text().replace("actions: []",
                                       "  telegram: true\nactions: []"))
try:
    spec_mod.parse(SYN)
    check("spec: unknown permission rejected", False, "accepted!")
except spec_mod.PluginSpecError as exc:
    check("spec: unknown permission rejected", True, str(exc)[:60])
SYN.write_text(SYN.read_text().replace("  telegram: true\n", "")
               .replace("ingest: true", 'ingest: "yes"'))
try:
    spec_mod.parse(SYN)
    check("spec: non-boolean ingest rejected", False, "accepted!")
except spec_mod.PluginSpecError as exc:
    check("spec: non-boolean ingest rejected", True, str(exc)[:60])

# ---------------------------------------------------------------- discovery
print("discovery & load")
manager.startup()
discovered = manager.discover()
check("discover: 16 bundled manifests found", len(discovered) == 16,
      ", ".join(sorted(r["name"] for r in discovered)))
NEW = ["notify-hub", "webhook-hub", "discourse-bridge", "telegram-link"]
for name in NEW:
    ok, msg = manager.enable(name)
    check(f"enable: {name}", ok, msg)
check("registry: notify actions dispatched",
      all(a in actions.DISPATCH for a in ("notify_send", "notify_status")), "")
check("registry: hub_tail dispatched", "hub_tail" in actions.DISPATCH, "")
check("registry: discourse read actions dispatched",
      all(a in actions.DISPATCH for a in
          ("discourse_latest", "discourse_search", "discourse_topic",
           "discourse_digest")), "")
check("registry: tl_send dispatched", "tl_send" in actions.DISPATCH, "")

NOTIFY = manager._loaded["notify-hub"].module
HUB = manager._loaded["webhook-hub"].module
DBR = manager._loaded["discourse-bridge"].module
TL = manager._loaded["telegram-link"].module

# shared agents
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) "
      "VALUES(?,?,?,?,?)",
      ["Hub-Aiki", "aiki", "active", 50, "v0.5.0 unit agent"])
db.ex("INSERT INTO agents(name,breed,status,daily_limit) VALUES(?,?,?,?)",
      ["Digest-Neuro", "neuro", "active", 50])
HUB_AGENT = db.one("SELECT id FROM agents WHERE name='Hub-Aiki'")["id"]

# kernels + client
from fastapi.testclient import TestClient  # noqa: E402
from aia.web.app import app  # noqa: E402

client = TestClient(app)


def make_event(body: bytes, ip="10.1.2.3", headers=None, query=None):
    return {
        "plugin": "?",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ip": ip,
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "query": query or {},
        "json": None,
        "raw_text": body.decode("utf-8", errors="replace"),
    }


# ------------------------------------------------- door: /ingest semantics
print("Plugin API 1.4: the /ingest door")
r = client.post("/ingest/no-such-plugin", json={"x": 1})
check("door: unknown plugin -> 404", r.status_code == 404, str(r.status_code))
r = client.post("/ingest/example-hello", json={"x": 1})
check("door: plugin without ingest permission -> 404", r.status_code == 404,
      str(r.status_code))
r = client.post("/ingest/webhook-hub", json={"x": 1})
check("door: missing key -> 403", r.status_code == 403, str(r.status_code))
HUB_KEY = manager.ingest_key("webhook-hub")
r = client.post("/ingest/webhook-hub?key=wrong-key-aaa", json={"x": 1})
check("door: wrong key -> 403", r.status_code == 403, str(r.status_code))
r = client.get("/ingest/webhook-hub?key=" + HUB_KEY)
check("door: GET -> 405", r.status_code == 405, str(r.status_code))
r = client.post("/ingest/webhook-hub?key=" + HUB_KEY,
                content=b"x" * 2000, headers={"Content-Type": "text/plain"})
check("door: oversized body -> 413", r.status_code == 413, str(r.status_code))

# ------------------------------------------------------ webhook-hub: log mode
print("webhook-hub: hooks, HMAC, dedupe, rate, task mode")
hooks = {
    "ci": {"mode": "log", "secret": "whsec-123",
           "sig_header": "X-Hub-Signature-256"},
    "noise": {"mode": "log", "secret": "whsec-noise",
              "sig_header": "X-Hub-Signature-256"},
    "deploy": {"mode": "task", "agent_id": HUB_AGENT,
               "task_name": "Webhook deploy",
               "tree": {"act": "notify_admin",
                        "params": {"message": "hub payload {{hook_json}}"}},
               "max_per_hour": 2,
               "secret": "whsec-deploy",
               "sig_header": "X-Hub-Signature-256"},
}
manager.set_secret("webhook-hub", "hooks_json", json.dumps(hooks))


def _hmac_sig(body, secret):
    # v1.3.1-security1: HMAC is REQUIRED by default — every hook carries a
    # secret and every delivery is signed over the raw body.
    return "sha256=" + hmac_mod.new(secret.encode(), body,
                                    hashlib.sha256).hexdigest()

body = json.dumps({"action": "push", "ref": "refs/heads/main"}).encode()
sig = _hmac_sig(body, "whsec-123")
r = client.post("/ingest/webhook-hub?hook=ci&key=" + HUB_KEY, content=body,
                headers={"Content-Type": "application/json",
                         "X-Hub-Signature-256": sig})
check("hub: signed delivery accepted", r.status_code == 200 and r.json().get("ok"),
      f"{r.status_code} {r.text[:80]}")

journal_path = HUB.CTX.data_path("ingested.jsonl")
jr = wait_for(lambda: journal_path.exists() and "ci" in journal_path.read_text())
check("hub: delivery journaled in the fs jail",
      bool(jr) and '"hook": "ci"' in journal_path.read_text(), "")

r = client.post("/ingest/webhook-hub?hook=ci&key=" + HUB_KEY, content=body,
                headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
check("hub: bad HMAC -> hook rejects (500)", r.status_code == 500,
      str(r.status_code))
r = client.post("/ingest/webhook-hub?hook=ci&key=" + HUB_KEY, content=body,
                headers={})
check("hub: missing signature header -> rejected", r.status_code == 500, "")
r = client.post("/ingest/webhook-hub?hook=ghost&key=" + HUB_KEY, content=body)
check("hub: unknown hook id -> rejected", r.status_code == 500, "")

# dedupe: identical body to the log hook twice -> second skipped
same = json.dumps({"n": 1}).encode()
same_sig = _hmac_sig(same, "whsec-noise")
r1 = client.post("/ingest/webhook-hub?hook=noise&key=" + HUB_KEY, content=same,
                 headers={"X-Hub-Signature-256": same_sig})
r2 = client.post("/ingest/webhook-hub?hook=noise&key=" + HUB_KEY, content=same,
                 headers={"X-Hub-Signature-256": same_sig})
check("hub: first delivery accepted", r1.status_code == 200, str(r1.status_code))
dup_line = wait_for(lambda: "skipped duplicate" in journal_path.read_text())
check("hub: duplicate suppressed (dedupe window)", bool(dup_line), "")

# task mode with placeholder injection
payload = json.dumps({"ref": "main", "id": 42}).encode()
r = client.post("/ingest/webhook-hub?hook=deploy&key=" + HUB_KEY, content=payload,
                headers={"X-Hub-Signature-256": _hmac_sig(payload, "whsec-deploy")})
task_id = None
for _ in range(50):
    row = db.one("SELECT id, tree FROM tasks WHERE name='Webhook deploy' "
                 "ORDER BY id DESC LIMIT 1")
    if row:
        task_id = row["id"]
        break
    time.sleep(0.1)
check("hub: task mode submitted a REAL task", bool(task_id), "")
tree_txt = row["tree"] if row else ""
tree_obj = json.loads(tree_txt) if tree_txt else {}
hub_msg = str(((tree_obj.get("params") or {}).get("message")) if tree_obj else "")
check("hub: {{hook_json}} injected with the payload",
      "hub payload" in hub_msg and '"ref": "main"' in hub_msg and "42" in hub_msg,
      hub_msg[:120])

# hourly cap on the deploy hook (max_per_hour=2; one used above)
r = client.post("/ingest/webhook-hub?hook=deploy&key=" + HUB_KEY,
                content=json.dumps({"n": 2}).encode(),
                headers={"X-Hub-Signature-256": _hmac_sig(json.dumps({"n": 2}).encode(), "whsec-deploy")})
r = client.post("/ingest/webhook-hub?hook=deploy&key=" + HUB_KEY,
                content=json.dumps({"n": 3}).encode(),
                headers={"X-Hub-Signature-256": _hmac_sig(json.dumps({"n": 3}).encode(), "whsec-deploy")})
check("hub: per-hook hourly cap -> refused (500)",
      r.status_code == 500 and "plugin hook failed (ref " in r.text,
      r.text[:80])

# IP allowlist (unit-level on the helper)
event_ip = make_event(b"{}", ip="203.0.113.9")
check("hub: allow_ips blocks strangers",
      not HUB._allow_ip(event_ip, "10.0.0.0/8"), "")
check("hub: allow_ips admits insiders",
      HUB._allow_ip(make_event(b"{}", ip="10.1.2.3"), "10.0.0.0/8"), "")

# daily cap on the door (kv injection, then reset)
today = time.strftime("%Y-%m-%d")
db.kv_set(f"ingest_count:webhook-hub:{today}", "500")
r = client.post("/ingest/webhook-hub?hook=noise&key=" + HUB_KEY,
                content=json.dumps({"n": 4}).encode(),
                headers={"X-Hub-Signature-256": _hmac_sig(json.dumps({"n": 4}).encode(), "whsec-noise")})
check("door: daily ingest cap -> 429", r.status_code == 429, str(r.status_code))
db.kv_set(f"ingest_count:webhook-hub:{today}", "0")

# hub_tail readback
rctx = {"vars": {}}
ok, msg = HUB.action_hub_tail({"n": 5}, rctx)
events = (rctx.get("vars") or {}).get("hub", {}).get("events", [])
check("hub: hub_tail reads the journal back",
      ok and len(events) >= 3 and events[-1].get("hook"), msg[:70])

# ------------------------------------------------------ discourse-bridge
print("discourse-bridge: webhooks in, reads out")
manager.set_secret("discourse-bridge", "webhook_secret", "disc-webhook-secret")
manager.set_secret("discourse-bridge", "api_key", "disc-admin-key-xyz")
db.kv_set("plugin_config:discourse-bridge:base_url", DISC_URL)
db.kv_set("plugin_config:discourse-bridge:task_agent_id", str(HUB_AGENT))
db.kv_set("plugin_config:discourse-bridge:task_tree_json", json.dumps(
    {"act": "notify_admin",
     "params": {"message": "New forum hit {{topic_id}}: {{topic_title}}"}}))
db.kv_set("plugin_config:discourse-bridge:watch_keywords", "urgent")
DBR_KEY = manager.ingest_key("discourse-bridge")

dw_body = json.dumps({"topic": {"id": 42, "title": "Urgent: gateway down",
                                "slug": "urgent-gateway-down",
                                "category_id": 7},
                      "post": {"raw": "help", "cooked": "<p>help</p>",
                               "username": "sailor"}}).encode()
dwsig = "sha256=" + hmac_mod.new(b"disc-webhook-secret", dw_body,
                                 hashlib.sha256).hexdigest()
r = client.post("/ingest/discourse-bridge?key=" + DBR_KEY, content=dw_body,
                headers={"Content-Type": "application/json",
                         "X-Discourse-Event": "topic_created",
                         "X-Discourse-Event-Id": "evt-1001",
                         "X-Discourse-Event-Signature": dwsig})
check("dbr: signed Discourse webhook accepted", r.status_code == 200,
      str(r.status_code))

dbr_journal = DBR.CTX.data_path("events.jsonl")
jr = wait_for(lambda: dbr_journal.exists() and "topic_created" in dbr_journal.read_text())
check("dbr: event journaled with watch hit",
      bool(jr) and '"matched": true' in dbr_journal.read_text(), "")

trow = wait_for(lambda: db.one(
    "SELECT tree FROM tasks WHERE name LIKE 'Discourse reaction%' "
    "ORDER BY id DESC LIMIT 1"))
check("dbr: reaction task submitted on watch hit", bool(trow), "")
check("dbr: {{topic_id}}/{{topic_title}} injected",
      bool(trow) and "42" in trow["tree"] and "gateway down" in trow["tree"],
      (trow["tree"][:120] if trow else ""))

# bad signature
r = client.post("/ingest/discourse-bridge?key=" + DBR_KEY, content=dw_body,
                headers={"X-Discourse-Event-Signature": "sha256=" + "0" * 64})
check("dbr: bad signature -> rejected (500)", r.status_code == 500, "")
# duplicate event id + body -> skipped
r = client.post("/ingest/discourse-bridge?key=" + DBR_KEY, content=dw_body,
                headers={"X-Discourse-Event-Id": "evt-1001",
                         "X-Discourse-Event-Signature": dwsig})
dup = wait_for(lambda: "skipped duplicate" in dbr_journal.read_text())
check("dbr: duplicate event suppressed", bool(dup) and r.status_code == 200,
      str(r.status_code))
# non-matching keyword -> recorded, no task
now_t = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
StubDiscourse.latest = {"topic_list": {"topics": [
    {"id": 51, "title": "Calm intro thread", "slug": "calm-intro",
     "category_id": 7, "posts_count": 2, "created_at": now_t},
    {"id": 50, "title": "Old announcement", "slug": "old-ann",
     "category_id": 3, "posts_count": 9,
     "created_at": time.strftime("%Y-%m-%dT%H:%M:%S",
                                 time.localtime(time.time() - 72 * 3600))},
]}}
calm_body = json.dumps({"topic": {"id": 51, "title": "Calm intro thread",
                                  "slug": "calm-intro", "category_id": 7},
                        "post": {"raw": "hello", "cooked": "hello",
                                 "username": "guest"}}).encode()
csig = "sha256=" + hmac_mod.new(b"disc-webhook-secret", calm_body,
                                hashlib.sha256).hexdigest()
before_tasks = db.one("SELECT COUNT(*) c FROM tasks WHERE name LIKE "
                      "'Discourse reaction%'")["c"]
r = client.post("/ingest/discourse-bridge?key=" + DBR_KEY, content=calm_body,
                headers={"X-Discourse-Event-Id": "evt-1002",
                         "X-Discourse-Event-Signature": csig})
check("dbr: non-matching webhook accepted (recorded only)",
      r.status_code == 200, str(r.status_code))
after_tasks = db.one("SELECT COUNT(*) c FROM tasks WHERE name LIKE "
                     "'Discourse reaction%'")["c"]
check("dbr: no reaction task on a calm event", after_tasks == before_tasks,
      f"{before_tasks} -> {after_tasks}")

# reads against the stub
StubDiscourse.topic = {"id": 42, "title": "Urgent: gateway down",
                       "slug": "urgent-gateway-down", "posts_count": 2,
                       "category_id": 7,
                       "post_stream": {"posts": [
                           {"username": "sailor", "post_number": 1,
                            "cooked": "<p>The gateway is down!</p>"},
                           {"username": "harbor", "post_number": 2,
                            "cooked": "<p>Restarting now.</p>"}]}}
StubDiscourse.search = {"topics": [{"id": 42, "title": "Urgent: gateway down"}],
                        "posts": [{"topic_id": 42, "username": "sailor",
                                   "blurb": "<b>gateway</b> down"}]}

rctx = {"vars": {}}
ok, msg = DBR.action_discourse_latest({"max": 5}, rctx)
got = (rctx.get("vars") or {}).get("discourse", {})
check("dbr: discourse_latest lists stub topics",
      ok and len(got.get("topics", [])) == 2 and "[#51]" in got.get("text", ""),
      msg[:70])

rctx = {"vars": {}}
ok, msg = DBR.action_discourse_search({"query": "gateway"}, rctx)
got = (rctx.get("vars") or {}).get("discourse", {})
check("dbr: discourse_search returns results + clean blurb",
      ok and got.get("results") and "gateway down" in got.get("text", "")
      and "<b>" not in got.get("text", ""), msg[:70])

rctx = {"vars": {}}
ok, msg = DBR.action_discourse_topic({"topic_id": 42}, rctx)
got = (rctx.get("vars") or {}).get("discourse", {})
check("dbr: discourse_topic strips HTML into {discourse.text}",
      ok and "sailor: The gateway is down!" in got.get("text", "")
      and "<p>" not in got.get("text", ""), msg[:70])
check("dbr: topic meta lands in {discourse.topic}",
      got.get("topic", {}).get("id") == 42, json.dumps(got.get("topic", {}))[:80])

rctx = {"vars": {}}
ok, msg = DBR.action_discourse_digest({"hours": 24, "max_chars": 3000}, rctx)
got = (rctx.get("vars") or {}).get("discourse", {}).get("digest", {})
check("dbr: digest counts only fresh topics (old stays out)",
      ok and got.get("count") == 1 and "Calm intro" in got.get("text", "")
      and "Old announcement" not in got.get("text", ""), msg[:70])
rctx = {"vars": {}}
DBR.action_discourse_digest({"hours": 240, "max_chars": 250}, rctx)
check("dbr: digest max_chars respected",
      len((rctx["vars"]["discourse"]["digest"]["text"])) <= 250, "")

# ------------------------------------------------------------- notify-hub
print("notify-hub (TarelGo Notify Hub): queue + 4 channels")
channels = {
    "telegram": [{"id": "tg-main", "token": "123:ABC-STUB", "chat_id": "111",
                  "api_base": TG_URL},
                 {"id": "tg-bad", "token": "123:FAIL", "chat_id": "111",
                  "api_base": FAIL_URL}],
    "discord": [{"id": "dc-main", "webhook_url": DC_URL + "/webhook/x"}],
    "smtp": [{"id": "mail", "host": "smtp.example.com", "port": 587,
              "user": "bot@example.com", "password": "pw-xyz",
              "to": "admin@example.com", "mode": "starttls"}],
    "discourse": [{"id": "pm", "base_url": DISC_URL,
                   "api_key": "disc-admin-key-xyz", "username": "system",
                   "target_usernames": "architect"}],
}
manager.set_secret("notify-hub", "channels_json", json.dumps(channels))


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port=0, timeout=None):
        self.host, self.port = host, port

    def ehlo(self):
        pass

    def starttls(self, context=None):
        self.tls = True

    def login(self, u, p):
        self.creds = (u, p)

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)

    def quit(self):
        pass


NOTIFY.smtplib.SMTP = FakeSMTP
NOTIFY.smtplib.SMTP_SSL = FakeSMTP

q_before = wait_for(lambda: NOTIFY._channels_all() and
                    len(NOTIFY._channels_all()) == 5)
check("notify: channels_json parsed (5 channels across 4 types)",
      bool(q_before), str([e["id"] for e in NOTIFY._channels_all()]))

rctx = {"vars": {}}
ok, msg = NOTIFY.action_notify_send(
    {"title": "Patrol", "text": "gateway down on node-7", "tag": "patrol"},
    rctx)
check("notify: telegram send queued", ok and "queued" in msg, msg[:70])
first_sent = wait_for(lambda: any("gateway down" in (t or "")
                                  for _, t in StubTG.messages))
check("notify: worker delivered to the TG stub",
      bool(first_sent), str(StubTG.messages[-1:]))

ok, msg = NOTIFY.action_notify_send(
    {"title": "Patrol", "text": "gateway down on node-7", "tag": "patrol"},
    rctx)
check("notify: identical message -> Skipped duplicate",
      ok and "Skipped duplicate" in msg, msg[:80])

ok, msg = NOTIFY.action_notify_send(
    {"channel": "dc-main", "title": "Deploy", "text": "build 42 is green"},
    rctx)
dc = wait_for(lambda: any("build 42 is green" in (c or "")
                          for c in StubDiscord.contents))
check("notify: discord webhook delivered", ok and bool(dc), msg[:70])

rctx = {"vars": {}}
ok, msg = NOTIFY.action_notify_send(
    {"channel": "mail", "title": "Nightly report", "text": "all calm"},
    rctx)
mail = wait_for(lambda: FakeSMTP.sent)
check("notify: smtp channel sent via smtplib",
      ok and bool(mail), msg[:70])
m = FakeSMTP.sent[-1]
check("notify: mail subject/to correct",
      m["Subject"] == "Nightly report" and "admin@example.com" in m["To"],
      f"{m['Subject']} -> {m['To']}")

rctx = {"vars": {}}
ok, msg = NOTIFY.action_notify_send(
    {"channel": "pm", "title": "Forum digest", "text": "2 new topics today"},
    rctx)
pm = wait_for(lambda: StubDiscourse.pms)
check("notify: discourse PM delivered to the forum stub",
      ok and bool(pm), msg[:70])
pm0 = StubDiscourse.pms[-1]
check("notify: PM carries Api-Key + archetype + target",
      pm0["api_key"] == "disc-admin-key-xyz"
      and pm0["api_username"] == "system"
      and pm0["body"].get("archetype") == "private_message"
      and pm0["body"].get("target_usernames") == "architect",
      json.dumps(pm0["body"])[:120])

ok, msg = NOTIFY.action_notify_send({"channel": "ghost", "text": "x"}, rctx)
check("notify: unknown channel refused", not ok and "not found" in msg, msg[:70])

# queue cap
db.kv_set("plugin_config:notify-hub:queue_max", "1")
with NOTIFY._db() as con, con:
    con.execute("INSERT INTO messages(channel_id, ctype, title, text)"
                " VALUES('tg-main', 'telegram', 'blocker', 'x')")
rctx = {"vars": {}}
ok, msg = NOTIFY.action_notify_send({"text": "second"}, rctx)
check("notify: queue cap refuses loudly",
      not ok and "queue is full" in msg, msg[:80])
db.kv_set("plugin_config:notify-hub:queue_max", "500")
with NOTIFY._db() as con, con:
    con.execute("DELETE FROM messages WHERE title='blocker'")

# retries + failure parking (telegram channel pointed at the 500 stub)
rctx = {"vars": {}}
ok, msg = NOTIFY.action_notify_send(
    {"channel": "tg-bad", "text": "will fail"}, rctx)
row = None
for _ in range(60):
    with NOTIFY._db() as con:
        row = con.execute(
            "SELECT id, attempts, status, next_attempt, channel_id, title, text, tag "
            "FROM messages WHERE text='will fail' AND status='pending'").fetchone()
    if row and int(row["attempts"]) >= 1:
        break
    time.sleep(0.1)
check("notify: first failure schedules a retry",
      bool(row) and int(row["attempts"]) >= 1,
      json.dumps(dict(row)) if row else "")
if row:
    NOTIFY._deliver_one(dict(row))
row2 = None
for _ in range(30):
    with NOTIFY._db() as con:
        row2 = con.execute(
            "SELECT attempts, status FROM messages WHERE text='will fail' "
            "ORDER BY attempts DESC LIMIT 1").fetchone()
    if row2 and int(row2["attempts"]) >= 2:
        break
    time.sleep(0.1)
check("notify: retry round bumps the attempt counter",
      bool(row2) and int(row2["attempts"]) >= 2,
      json.dumps(dict(row2)) if row2 else "")

rctx = {"vars": {}}
NOTIFY.action_notify_status({}, rctx)
stats = (rctx.get("vars") or {}).get("notify", {}).get("stats", {})
check("notify: status reports queue + channels",
      "pending" in stats and "sent_today" in stats
      and len(stats.get("channels", [])) == 5, json.dumps(stats)[:140])

# ------------------------------------------------------------- telegram-link
print("telegram-link: the assistant bot")
manager.set_secret("telegram-link", "bot_token", "777:TGL-STUB")
manager.set_config_values("telegram-link", {
    "chat_id": "111", "allowed_users": "1",
    "ask_agent_id": str(HUB_AGENT),
    "ask_tree_json": json.dumps({"act": "tl_send",
                                 "params": {"message": "echo: {text}"}}),
})
greet = wait_for(lambda: any("assistant bot connected" in (t or "")
                             for _, t in StubTG.messages), timeout=10)
check("tl: greeting lands in the stub chat", bool(greet), "")

TL._handle_message({"chat": {"id": 111}, "from": {"id": 1}, "text": "/help"})
helped = wait_for(lambda: any("assistant bot" in (t or "")
                              for _, t in StubTG.messages[-3:]))
check("tl: /help answers with the menu", bool(helped), "")

before_n = len(StubTG.messages)
TL._handle_message({"chat": {"id": 111}, "from": {"id": 999},
                    "text": "/status"})
refused = wait_for(lambda: any("Not allowed" in (t or "")
                               for _, t in StubTG.messages[before_n:]))
check("tl: non-allowlisted user refused", bool(refused), "")

before_n = len(StubTG.messages)
TL._handle_message({"chat": {"id": 999}, "from": {"id": 1}, "text": "/help"})
time.sleep(0.6)
check("tl: foreign chat dropped silently", len(StubTG.messages) == before_n,
      f"{before_n} -> {len(StubTG.messages)}")

TL._handle_message({"chat": {"id": 111}, "from": {"id": 1}, "text": "/status"})
roster = wait_for(lambda: any("Pride (" in (t or "") and "Hub-Aiki" in (t or "")
                              for _, t in StubTG.messages[-3:]))
check("tl: /status lists approvals + the pride roster", bool(roster), "")

TL._handle_message({"chat": {"id": 111}, "from": {"id": 1},
                    "text": "/task abc"})
usage = wait_for(lambda: any("usage: /task" in (t or "")
                             for _, t in StubTG.messages[-3:]))
check("tl: /task without a numeric id -> usage", bool(usage), "")

ok, detail = PluginContext("tgl-test", {"tasks": True}).tasks_submit(
    HUB_AGENT, "unit task", {"act": "notify_admin",
                             "params": {"message": "roster probe"}})
tl_task_id = int(detail.split("#")[1].split()[0])
wait_for(lambda: db.one("SELECT id FROM runs WHERE task_id=?", [tl_task_id]))
TL._handle_message({"chat": {"id": 111}, "from": {"id": 1},
                    "text": f"/task {tl_task_id}"})
task_ans = wait_for(lambda: any(f"Task #{tl_task_id}" in (t or "")
                                for _, t in StubTG.messages[-3:]))
check("tl: /task reports the last runs", bool(task_ans), "")

TL._handle_message({"chat": {"id": 111}, "from": {"id": 1},
                    "text": "/remind +5m brew the tea"})
rem = wait_for(lambda: any("Reminder set" in (t or "")
                           for _, t in StubTG.messages[-3:]))
check("tl: /remind +5m accepted", bool(rem), "")
TL._handle_message({"chat": {"id": 111}, "from": {"id": 1}, "text": "/remind"})
listed = wait_for(lambda: any("Pending reminders" in (t or "")
                              for _, t in StubTG.messages[-3:]))
check("tl: /remind lists pending", bool(listed), "")
rows = TL._load_reminders()
check("tl: reminder persisted in the fs jail",
      bool(rows) and any("brew the tea" in r["text"] for r in rows),
      json.dumps(rows)[:100])
# force-due and fire
for r in rows:
    r["ts"] = time.time() - 10
TL._save_reminders(rows)
TL._fire_due()
fired = wait_for(lambda: any("REMINDER: brew the tea" in (t or "")
                             for _, t in StubTG.messages[-3:]))
check("tl: due reminder fires into the chat", bool(fired), "")
check("tl: fired reminder removed from the file",
      not any("brew the tea" in r["text"] for r in TL._load_reminders()), "")

TL._handle_message({"chat": {"id": 111}, "from": {"id": 1},
                    "text": "/ask what is the gateway status"})
asked = wait_for(lambda: db.one("SELECT tree FROM tasks WHERE name LIKE "
                                "'ask from telegram%' ORDER BY id DESC LIMIT 1"),
                 timeout=6)
check("tl: /ask submits a REAL task", bool(asked), "")
ask_task = db.one("SELECT id FROM tasks WHERE name LIKE 'ask from telegram%' "
                  "ORDER BY id DESC LIMIT 1")
echo = wait_for(lambda: any("echo: " in (t or "")
                            for _, t in StubTG.messages), timeout=10)
check("tl: /ask answer lands in the chat (tl_send echo)", bool(echo),
      str([t for _, t in StubTG.messages[-3:]]))

# ------------------------------------------------- HITL: announce + approve
print("telegram-link: the HITL transport chain")
hitl_ctx = PluginContext("tgl-hitl", {"tasks": True, "approvals": True})
ok, msg = hitl_ctx.tasks_submit(
    HUB_AGENT, "hitl unit chain",
    {"op": "THEN", "items": [
        {"act": "wait_approval",
         "params": {"prompt": "Publish the forum digest?",
                    "timeout_hours": 24}},
        {"act": "tl_send", "params": {"message": "approved branch executed"}},
    ]})
check("hitl: waiting chain submitted", ok, msg[:80])
hitl_task = int(msg.split("#")[1].split()[0])
wait_for(lambda: db.one(
    "SELECT id FROM runs WHERE task_id=? AND status='waiting'", [hitl_task]))
pending = wait_for(lambda: hitl_ctx.approvals_pending())
check("hitl: approval row is pending", bool(pending), "")

TL._announce_pending()
announced = wait_for(lambda: any("PENDING #" in (t or "")
                                 for _, t in StubTG.messages), timeout=6)
check("hitl: pending verdict announced with the draft", bool(announced), "")

apid = pending[0]["id"]
before_ok = db.one("SELECT status FROM runs WHERE task_id=?", [hitl_task])["status"]
TL._handle_message({"chat": {"id": 111}, "from": {"id": 1},
                    "text": f"approve {apid}"})
resumed = wait_for(lambda: db.one(
    "SELECT status FROM runs WHERE task_id=? AND status='ok'", [hitl_task]))
check("hitl: approve resumes the run to ok",
      before_ok == "waiting" and bool(resumed), f"{before_ok} -> ok")
done = wait_for(lambda: any("approved branch executed" in (t or "")
                            for _, t in StubTG.messages), timeout=8)
check("hitl: the resumed tree executed the tl_send branch", bool(done), "")

# ------------------------------------------------- door hardening leftover
print("door: plugin disable cuts the webhook")
manager.disable("webhook-hub")
r = client.post("/ingest/webhook-hub?hook=noise&key=" + HUB_KEY, content=b"{}")
check("door: disabled plugin -> 404", r.status_code == 404, str(r.status_code))
manager.enable("webhook-hub")
r = client.post("/ingest/webhook-hub?hook=noise&key=" + HUB_KEY,
                content=json.dumps({"n": 5}).encode(),
                headers={"X-Hub-Signature-256": _hmac_sig(json.dumps({"n": 5}).encode(), "whsec-noise")})
check("door: re-enabled plugin works again", r.status_code == 200,
      str(r.status_code))

# ---------------------------------------------------------------- wrap-up
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.5.0 Wave A suite passed")
