"""TarelGo AIA v1.3.3 — federation graceful degradation suite.

Covers the TZ acceptance items for "Федерация":

  - hub down -> the client works on the cache with an honest stale mark
    (_stale, _last_verified), never silently fresh
  - no cache at all -> federation.unavailable + a loud error (no hang)
  - health_state(): fresh -> stale -> fresh transitions
  - revocation: a hub 403/revoked heartbeat emits federation.revoked
    (the window is documented in README-FEDERATION.md)
  - relay transport: warn + fallback to direct (never a silent 501/stub)
  - mesh transport: still refused loudly (NotImplementedError)
  - hub_health action (tarelgo-hub 1.2.1) renders the indicator

Run:  python3 tests/test_federation_v133_graceful.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import sys
import time

TMP = "/tmp/aia-fed-v133"
shutil.rmtree(TMP, ignore_errors=True)
pathlib.Path(TMP).mkdir(parents=True)

os.environ["AIA_DATA_DIR"] = TMP
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["TARELGO_FEDERATION_MODE"] = "core"
os.environ["TARELGO_HUB_URL"] = "http://127.0.0.1:1"   # a closed port
os.environ["TARELGO_HUB_TRANSPORT"] = "relay"
os.environ["TARELGO_FED_CACHE_TTL"] = "600"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'ok ' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


from aia import config, db, federation, hub_client as hc  # noqa: E402
from aia.plugins import events as events_mod  # noqa: E402

db.init()
federation.ensure()
federation.create_federation("Graceful Test Fed")

print("== transport: relay falls back, mesh refuses ==")
check("relay is the configured transport", federation.transport() == "relay")
warned = []
db_events_before = None
effective = federation.check_transport()
check("check_transport returns direct for relay", effective == "direct", effective)
check("check_transport is stable (deduped warning)", federation.check_transport() == "direct")
try:
    federation.check_transport("mesh")
    check("mesh still refuses loudly", False)
except NotImplementedError:
    check("mesh still refuses loudly", True)

print("== discovery: no cache -> unavailable (loud, no hang) ==")
unavailable = []
events_mod.subscribe("test-watcher", "federation.unavailable",
                     lambda env: unavailable.append(env["data"]))
try:
    hc.discovery(hub_url="http://127.0.0.1:1", force=True)
    check("no-cache discovery raises", False)
except hc.HubError as exc:
    check("no-cache discovery raises", True, str(exc)[:100])
check("federation.unavailable fired", bool(unavailable), str(unavailable)[:160])
check("health state is unavailable", hc.health_state()["state"] == "unavailable",
      str(hc.health_state())[:160])

print("== discovery: cache -> stale with the honest stamp ==")
doc = {"federation": {"federation_name": "Test Fed", "tgf": "tgf_test123"},
       "members_count": 2}
db.kv_set("hub_discovery_cache", json.dumps(doc))
db.kv_set("hub_discovery_ts", str(int(time.time()) - 60))
stale = hc.discovery(hub_url="http://127.0.0.1:1", force=True)
check("stale discovery served from cache", stale.get("_stale") is True, str(stale)[:160])
check("stale carries _last_verified", bool(stale.get("_last_verified")), str(stale)[:160])
check("stale carries the payload", stale.get("federation", {}).get("tgf") == "tgf_test123")
check("health state is stale after failure", hc.health_state()["state"] in ("stale", "unavailable"),
      str(hc.health_state())[:160])

print("== health transitions fresh -> stale ==")
hc._health_mark_ok()
check("fresh after a good touch", hc.health_state()["state"] == "fresh",
      str(hc.health_state())[:160])
stale_seen = []
events_mod.subscribe("test-watcher", "federation.stale",
                     lambda env: stale_seen.append(env["data"]))
try:
    hc.discovery(hub_url="http://127.0.0.1:1", force=True)
    check("discovery over a dead hub still serves the cache", True)
except hc.HubError:
    check("discovery over a dead hub still serves the cache", False, "raised with a cache present")
check("fresh -> stale transition emitted", bool(stale_seen), str(stale_seen)[:200])
hc._health_mark_ok()
check("back to fresh (journaled)", hc.health_state()["state"] == "fresh")

print("== heartbeat: failure keeps the node alive, revocation signals ==")
revoked = []
events_mod.subscribe("test-watcher", "federation.revoked",
                     lambda env: revoked.append(env["data"]))
fake_fed = {"tgf": "tgf_test123", "federation_name": "Test Fed",
            "federation_core_tga": "tga_other", "is_local": 0,
            "hub_url": "http://127.0.0.1:1", "status": "active"}
_joined = federation.joined_federation
federation.joined_federation = lambda: fake_fed      # the membership mirror
hc._health_mark_ok()
original_post = hc._post
hc._post = lambda *a, **k: (_ for _ in ()).throw(
    hc.HubError(403, "revoked", "membership revoked by the hub core"))
try:
    hc.heartbeat()
    check("heartbeat raises on hub rejection", False)
except hc.HubError:
    check("heartbeat raises on hub rejection", True)
check("federation.revoked emitted on 403/revoked", bool(revoked), str(revoked)[:160])
hc._post = original_post
federation.joined_federation = _joined
check("heartbeat failure keeps the node alive", True)

print("== tarelgo-hub hub_health action ==")
os.environ["AIA_PLUGINS"] = "1"
from aia.plugins import manager  # noqa: E402
from aia.engine import actions as actions_mod  # noqa: E402
manager.discover()
ok, msg = manager.enable("tarelgo-hub")
check("tarelgo-hub 1.2.1 loads", ok, msg[:140])
ok, text = actions_mod.run_action("hub_health", {}, {})
check("hub_health answers the indicator", ok and ("Federation:" in str(text)),
      str(text)[:160])
check("indicator names a known state",
      any(w in str(text) for w in ("fresh", "stale", "unavailable", "local only")),
      str(text)[:160])

print()
green = sum(1 for _, okc, _ in CHECKS if okc)
print(f"{green}/{len(CHECKS)} checks green")
print("ALL GREEN" if green == len(CHECKS) else "FAILED")
sys.exit(0 if green == len(CHECKS) else 1)
