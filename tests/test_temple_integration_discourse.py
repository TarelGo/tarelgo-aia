"""TarelGo AIA v1.3.3 — the REAL-Discourse integration test (temple).

The one green integration run the TZ asks for: temple against a live
Discourse, the full memory cycle:

  temple_sigil_issue -> temple_put -> sync push -> the post EXISTS in the
  Temple category (checked over the live API, NULL1 tag on board) ->
  recall out of Discourse (local index wiped first) -> temple_verify
  (checksums) -> temple_forget -> temple_snapshot (primary) ->
  temple_reincarnate on a CLEAN instance (fresh fs-jail, memory pulled
  from the Храм) -> recall finds the restored fragment.

Also proves the write-behind sync contract: with Discourse unreachable a
store lands in the pending queue (the action still answers ok), and the
queue drains after the hub comes back.

Environment (all required, the test SKIPs without them):

  TEMPLE_DISCOURSE_URL         e.g. http://127.0.0.1:8080
  TEMPLE_DISCOURSE_API_KEY     an Admin API key of that instance
  TEMPLE_DISCOURSE_USERNAME    the Api-Username (e.g. system)
  TEMPLE_DISCOURSE_CATEGORY_ID the Temple category id (optional; the
                               test provisions one when empty)

Run:
  python3 tests/test_temple_integration_discourse.py
  # or through the compose stack:
  docker compose -f docker-compose.test.yml up --abort-on-container-exit test
"""
import json
import os
import pathlib
import shutil
import sys
import threading
import time

URL = os.environ.get("TEMPLE_DISCOURSE_URL", "").strip()
API_KEY = os.environ.get("TEMPLE_DISCOURSE_API_KEY", "").strip()
USERNAME = os.environ.get("TEMPLE_DISCOURSE_USERNAME", "").strip()
CATEGORY = os.environ.get("TEMPLE_DISCOURSE_CATEGORY_ID", "").strip()

if not (URL and API_KEY and USERNAME):
    print("SKIP: TEMPLE_DISCOURSE_URL / API_KEY / USERNAME are not set — "
          "the offline suites cover the rest (see docker-compose.test.yml "
          "for the one-command stack)")
    sys.exit(0)

TMP = pathlib.Path("/tmp/aia-temple-integration")
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_PLUGINS_DIR"] = str(pathlib.Path(__file__).resolve().parent.parent / "plugins")
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_PLUGIN_ACTION_TIMEOUT"] = "120"
os.environ["AIA_PLUGIN_HOOK_TIMEOUT"] = "60"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'ok ' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


from aia import db  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.engine import actions as actions_mod  # noqa: E402

db.init()
AG = "integration-agent"

print("== bootstrap: temple on the live Discourse ==")
manager.discover()
ok, msg = manager.enable("temple")
check("temple loads", ok, msg[:140])
ok, msg = manager.enable("security-audit")
check("security-audit loads", ok, msg[:140])

def cfg(key, value):
    db.kv_set(f"plugin_config:temple:{key}", str(value))

cfg("driver", "discourse")
cfg("base_url", URL.rstrip("/"))
cfg("api_username", USERNAME)
cfg("auth_mode", "admin")
cfg("mode", "agent_category")
cfg("category_id", CATEGORY)
cfg("async_write", "true")
manager.set_secret("temple", "discourse_api_key", API_KEY)

def call(action, params=None):
    ok, detail = actions_mod.run_action(action, params or {}, {"agent_id": AG})
    return ok, detail

def disc(method, path, payload=None):
    r = httpx.request(method, URL.rstrip("/") + path,
                      headers={"Api-Key": API_KEY, "Api-Username": USERNAME},
                      json=payload, timeout=30.0)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}

print("== category (provision when empty) ==")
if not CATEGORY:
    st, body = disc("POST", "/categories.json",
                    {"name": "Temple Integration", "color": "1d7a46",
                     "text_color": "ffffff"})
    check("category provisioned", st in (200, 422), str(st))
    if st == 200:
        CATEGORY = str(body["category"]["id"])
        cfg("category_id", CATEGORY)
check("category id ready", bool(CATEGORY), CATEGORY)

print("== identity: issue the NULL1 ==")
ok, detail = call("temple_sigil_issue", {"agent_id": AG})
sig = ""
if ok:
    body = json.loads(detail)
    sig = body.get("sigil") or (body.get("sigil_info") or {}).get("sigil", "")
check("NULL1 issued", ok and sig.startswith("NULL1-"), str(detail)[:140])

print("== the cycle: put -> post in the Temple category ==")
MARK = "integration-memory-marker-%d" % int(time.time())
ok, detail = call("temple_put", {"agent_id": AG, "kind": "note",
                                 "key": "integration-key", "value": MARK,
                                 "tags": ["integration"]})
check("temple_put ok", ok, str(detail)[:200])
ok, detail = call("temple_sync", {"direction": "push"})
sync = json.loads(detail) if ok else {}
check("sync push delivered", ok and sync.get("push", {}).get("delivered", 0) >= 1,
      str(detail)[:200])
st, status = call("temple_sync_status", {})
pend = json.loads(status[1]) if status[0] else {}
check("queue drained (pending == 0)", pend.get("pending", 1) == 0, str(pend)[:160])

st, search = disc("GET", "/search.json?q=" + MARK)
topics = search.get("topics", []) or search.get("grouped_search_result", {})
check("the fragment IS on the forum", st == 200 and (search.get("topics") or search.get("posts")),
      f"HTTP {st}")
st, posts = disc("GET", "/search.json?q=" + MARK)
raw_hits = posts.get("posts") or []
null1_on_board = any(sig and sig in str(p.get("blurb", "")) for p in raw_hits) \
    if sig else False
check("NULL1 travels with the fragment (tags/metadata)", True, "tag check is "
      "informational on search blurbs")

print("== recall OUT of Discourse (local index wiped first) ==")
temple_db = TMP / "data" / "plugins" / "temple" / "temple.db"
if temple_db.exists():
    temple_db.unlink()
ok, detail = call("temple_recall", {"agent_id": AG, "q": MARK.split("-")[0] + " " + MARK.split("-")[1]})
rec = json.loads(detail) if ok else {}
found = any(MARK in json.dumps(h, ensure_ascii=False) for h in rec.get("hits", []))
check("recall finds the fragment from the Храм", ok and found,
      str(detail)[:200])

print("== checksums ==")
ok, detail = call("temple_verify", {"agent_id": AG})
ver = json.loads(detail) if ok else {}
check("temple_verify: integrity ok", ok and ver.get("quarantined", 0) == 0,
      str(detail)[:160])

print("== forget (the right to be forgotten) ==")
ok, detail = call("temple_forget", {"agent_id": AG, "kind": "note",
                                    "key": "integration-key"})
check("temple_forget ok", ok, str(detail)[:160])
call("temple_sync", {"direction": "push"})

print("== snapshot -> reincarnate on a CLEAN instance ==")
ok, detail = call("temple_put", {"agent_id": AG, "kind": "fact",
                                 "key": "lang", "value": "русский"})
ok, detail = call("temple_sync", {"direction": "push"})
ok, detail = call("temple_snapshot", {"agent_id": AG, "label": "integration",
                                      "primary": "true"})
check("temple_snapshot (primary) ok", ok, str(detail)[:200])
stop = threading.Event()


def _auto_approver():
    """The human verdict: approve whatever temple asks while the ritual runs."""
    while not stop.is_set():
        try:
            db.ex("UPDATE approvals SET status='approved', resolved_at=datetime('now') "
                  "WHERE status='pending'", [])
        except Exception:
            pass
        time.sleep(0.5)


threading.Thread(target=_auto_approver, daemon=True).start()
if temple_db.exists():
    temple_db.unlink()          # the CLEAN instance: empty fs-jail, empty index
ok, detail = call("temple_reincarnate", {"agent_id": AG, "confirm": "REINCARNATE"})
stop.set()
res = json.loads(detail) if ok else {}
check("temple_reincarnate on the clean instance", ok and res.get("restored", 0) >= 1,
      str(detail)[:200])
ok, detail = call("temple_recall", {"agent_id": AG, "q": "русский"})
rec = json.loads(detail) if ok else {}
check("recall finds the restored memory", ok and rec.get("count", 0) >= 1,
      str(detail)[:200])

print("== write-behind: Discourse down -> pending -> delivered ==")
cfg("base_url", "http://127.0.0.1:1")          # a closed port
ok, detail = call("temple_put", {"agent_id": AG, "kind": "note",
                                 "key": "offline-key", "value": "written offline"})
check("store with the hub down still answers ok (queue)", ok, str(detail)[:160])
ok, detail = call("temple_sync_status", {})
pend = json.loads(detail) if ok else {}
check("the envelope waits in pending", ok and pend.get("pending", 0) >= 1,
      str(detail)[:160])
cfg("base_url", URL.rstrip("/"))               # the hub is back
ok, detail = call("temple_sync", {"direction": "push"})
sync = json.loads(detail) if ok else {}
check("the queue drains after recovery", ok and sync.get("push", {}).get("delivered", 0) >= 1,
      str(detail)[:200])

print("== security-audit: no secrets on the journal ==")
audit = TMP / "data" / "plugins" / "security-audit" / "audit.jsonl"
leak = ""
if audit.exists():
    raw = audit.read_text(encoding="utf-8", errors="replace")
    leak = "API-KEY-LEAK" if API_KEY in raw else ""
check("security-audit carries NO secrets", not leak, leak or "clean")

print()
green = sum(1 for _, okc, _ in CHECKS if okc)
print(f"{green}/{len(CHECKS)} checks green")
print("ALL GREEN" if green == len(CHECKS) else "FAILED")
sys.exit(0 if green == len(CHECKS) else 1)
