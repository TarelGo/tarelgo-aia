"""TarelGo AIA v1.0.0 — unit suite: the Command Deck.

Fronts, one suite:

  - humanizers — bytes/uptime/tokens formatting the deck readout relies on;
  - tier-1 tiles — the dashboard renders the captain's every-visit tiles
    inline with the right numbers: pride state, AIKI/NEURO counts, 24h
    ok/fail with the rate bar, the HITL queue, the 7d token spend, deck
    flags (scheduler / plugins / paused squads);
  - the lazy door — GET /partials/dash/<section>: no session -> bounced to
    login, unknown section -> 404 (hardcoded whitelist, fail-closed), every
    whitelisted section renders for an authenticated session, POST is not a
    door (405);
  - plugins summary math — enabled/loaded/degraded/error counts, the 24-chip
    cap with "+N more", the AIA_PLUGINS=0 kernel-gate warning;
  - schedule labeling — in-window first, closed/rest days labeled and
    ordered, counters "done/limit" from the binding;
  - system readout — uptime, DB size, backup counting; no secrets on the tile.

Run:  python3 tests/test_local_v100.py     (expect ALL GREEN)
"""
import os
import pathlib
import shutil
import sys
import time
from datetime import datetime

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v100-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-100"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "0"

shutil.rmtree("/tmp/aia-v100-unit", ignore_errors=True)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


PANEL = "/" + os.environ["AIA_ADMIN_PATH"]

from aia import config, db  # noqa: E402

db.init()

# app first: it wires every route module (routes_ops included); the deck
# helpers are then just names on a fully initialized module.
from aia.web.app import app, BOOT_TS  # noqa: E402
from aia.web.app import PANEL as PANEL_APP  # noqa: E402
from aia.web.routes_ops import (  # noqa: E402
    _human_size, _human_tokens, _human_uptime, _partial_schedule,
    _partial_plugins, _partial_system,
)

print("U. Deck humanizers")
check("size: B/KB/MB", _human_size(512) == "512 B" and _human_size(2048) == "2.0 KB"
      and _human_size(3 * 1024 * 1024) == "3.0 MB",
      f"{_human_size(512)} / {_human_size(2048)} / {_human_size(3 * 1024 * 1024)}")
check("uptime: m/h/d", _human_uptime(30 * 60) == "30m" and _human_uptime(3.5 * 3600) == "3h 30m"
      and _human_uptime(26 * 3600) == "1d 2h",
      f"{_human_uptime(30 * 60)} / {_human_uptime(3.5 * 3600)} / {_human_uptime(26 * 3600)}")
check("tokens: raw/k/M", _human_tokens(950) == "950" and _human_tokens(12345) == "12.3k"
      and _human_tokens(5_400_000) == "5.4M",
      f"{_human_tokens(950)} / {_human_tokens(12345)} / {_human_tokens(5_400_000)}")

print("P. Plugin fleet summary math (DB-level, the kernel gate is AIA_PLUGINS=0)")
db.ex("DELETE FROM plugins")
for i in range(26):
    db.ex("INSERT INTO plugins(name, version, status, enabled) VALUES(?,?,?,?)",
          [f"plug-{i:02d}", "1.0.0", "loaded" if i % 2 == 0 else "degraded",
           1 if i < 20 else 0])
db.ex("INSERT INTO plugins(name, version, status, enabled) VALUES('plug-err', '1.1.0', 'error', 1)")
s = _partial_plugins(None)["plugins"]
check("fleet: total + enabled counted", s["total"] == 27 and s["enabled"] == 21,
      f"total={s['total']} enabled={s['enabled']}")
check("fleet: status split", s["loaded"] == 13 and s["degraded"] == 13 and s["error"] == 1,
      f"loaded={s['loaded']} degraded={s['degraded']} error={s['error']}")
check("fleet: chip cap at 24 + '+N more'", len(s["chips"]) == 24 and s["more"] == 3,
      f"chips={len(s['chips'])} more={s['more']}")
check("fleet: kernel-gate flag on", s["off"] is True)

print("S. Schedule labeling from scheduler.snapshot()")
now = datetime.now()
wd = str(now.isoweekday())
db.ex("INSERT INTO agents(name, breed, status, daily_limit) VALUES('alpha-hunter','aiki','active',2)")
db.ex("INSERT INTO agents(name, breed, status, daily_limit) VALUES('omega-hunter','aiki','active',1)")
db.ex("INSERT INTO endpoints(label) VALUES('forum-gate')")
aid_a = db.one("SELECT id FROM agents WHERE name='alpha-hunter'")["id"]
aid_o = db.one("SELECT id FROM agents WHERE name='omega-hunter'")["id"]
eid = db.one("SELECT id FROM endpoints WHERE label='forum-gate'")["id"]
# full-day window (always inside), 2 runs/day; a closed window (00:01-00:02)
db.ex("INSERT INTO bindings(agent_id, endpoint_id, window_start, window_end, jitter_min, runs_per_day, days) "
      "VALUES(?,?, '00:00', '23:59', 0, 2, ?)", [aid_a, eid, ",".join(str(i) for i in range(1, 8))])
db.ex("INSERT INTO bindings(agent_id, endpoint_id, window_start, window_end, jitter_min, runs_per_day, days) "
      "VALUES(?,?, '00:01', '00:02', 0, 1, ?)", [aid_o, eid, ",".join(str(i) for i in range(1, 8))])
sched = _partial_schedule(None)["sched"]
check("schedule: two bindings labeled", len(sched) == 2, str([r["agent"] for r in sched]))
check("schedule: in-window first", sched[0]["agent"] == "alpha-hunter", sched[0]["agent"])
check("schedule: counter 'done/limit' from the binding", sched[0]["today"] == "0/2",
      sched[0]["today"])
check("schedule: in-window label", sched[0]["label"] == "IN WINDOW", sched[0]["label"])
check("schedule: closed window labeled from the vocabulary",
      sched[1]["label"] in ("MISSED", "DONE TODAY", "IN WINDOW"), sched[1]["label"])

print("W. The Command Deck web door")
from fastapi.testclient import TestClient  # noqa: E402
from aia import security  # noqa: E402

check("panel path wired", PANEL_APP == PANEL, PANEL_APP)
from aia import crypto  # noqa: E402
crypto.fernet()  # lazily mint data/master.key (0600) — the same bootstrap a boot performs
security.set_admin("the-kernel-is-sacred-passphrase")
sess_token = security.new_session()
csrf = security.csrf_for_session(security.read_session(sess_token))
# v1.8.1: the Deck bounces the very first visit into the welcome tour —
# this suite tests the DECK, so the tour is already finished here.
db.kv_set("tour_done", "1")

anon = TestClient(app)
r = anon.get(PANEL + "/dashboard", follow_redirects=False)
loc = r.headers.get("location", "")
check("deck: no session -> bounced", r.status_code in (302, 303) and "/login" in loc,
      f"{r.status_code} {loc}")
r = anon.get(PANEL + "/partials/dash/runs", follow_redirects=False)
check("lazy door: no session -> bounced", r.status_code in (302, 303)
      and "/login" in r.headers.get("location", ""), str(r.status_code))
r = anon.get(PANEL + "/partials/dash/evil", follow_redirects=False)
check("lazy door: unknown section bounces before anything else", r.status_code in (302, 303),
      str(r.status_code))

# seed the numbers the tier-1 tiles must show
db.ex("INSERT INTO agents(name, breed, status, squad) VALUES('prime','aia','active','')")   # the master AIA
db.ex("INSERT INTO agents(name, breed, status, squad) VALUES('swarm-a','aiki','active','alpha')")
db.ex("INSERT INTO agents(name, breed, status, squad) VALUES('swarm-b','neuro','active','bravo')")
db.ex("INSERT INTO agents(name, breed, status) VALUES('hunter-q','aiki','active')")
db.ex("INSERT INTO runs(agent_id, mode, status, tokens) VALUES(1,'run','ok',100)")
db.ex("INSERT INTO runs(agent_id, mode, status, tokens) VALUES(1,'run','ok',200)")
db.ex("INSERT INTO runs(agent_id, mode, status, tokens) VALUES(1,'run','ok',50)")
db.ex("INSERT INTO runs(agent_id, mode, status, tokens) VALUES(1,'run','fail',0)")
db.ex("INSERT INTO runs(agent_id, mode, status, tokens) VALUES(1,'run','waiting',0)")
db.ex("INSERT INTO approvals(prompt, status) VALUES('publish or not?','pending')")
db.kv_set("paused_squads", "alpha")
db.event("info", "test", "seed event for the bell")
(config.BACKUP_DIR / "backup-20260101-000000-test.db").write_bytes(b"x")

client = TestClient(app)
client.cookies.set(security.SESSION_COOKIE, sess_token, path=PANEL)

r = client.get(PANEL + "/dashboard")
check("deck: dashboard renders", r.status_code == 200, str(r.status_code))
for mark in ("COMMAND DECK", "PRIDE", "AIKI HUNTERS", "NEURO BRAINS", "RUNS · 24H",
             "HITL QUEUE", "TOKENS · 24H", "EVENT BELL", "PLUGIN FLEET",
             "NEXT WINDOWS", "ORDER TO AIA", "RECENT RUNS", "SYSTEM READOUT",
             "LLM PROVIDER"):
    check(f"deck: tile '{mark}' present", mark in r.text)
check("deck: 24h numbers 3/1 of 4, rate 75", "3<span class=\"t-dim\">/1</span>" in r.text
      and "ok/fail of 4" in r.text and 'width: 75%' in r.text)
check("deck: HITL queue shows 1 approval + 1 waiting", "1 approval(s) · 1 waiting" in r.text
      and 'tile-alert' in r.text)
check("deck: tokens 7d shown (7d line on the tokens tile)", "7d " in r.text and "350" in r.text)
check("deck: flags (sched off, plugins warn, 1 squad paused)", "SCHED OFF" in r.text
      and "PLUGINS OFF" in r.text and "SQUADS PAUSED: 1" in r.text)
check("deck: every lazy tile points at the partial door",
      all(f'hx-get="{PANEL}/partials/dash/{s}"' in r.text
          for s in ("plugins", "schedule", "events", "orders", "runs", "system")))
check("deck: kill switch button inline", "STOP ALL" in r.text)

r = client.post(PANEL + "/killswitch", data={"_csrf": csrf}, follow_redirects=False)
check("deck: kill switch engages", r.status_code == 302, str(r.status_code))
r = client.get(PANEL + "/dashboard")
check("deck: STOPPED state flips the tile", "STOPPED" in r.text and "RESUME PRIDE" in r.text)
client.post(PANEL + "/killswitch", data={"_csrf": csrf}, follow_redirects=False)

print("D. The lazy door: whitelist, methods, content")
r = client.get(PANEL + "/partials/dash/not-a-section")
check("lazy door: unknown section -> 404 fail-closed", r.status_code == 404, str(r.status_code))
r = client.post(PANEL + "/partials/dash/runs", data={"_csrf": csrf})
check("lazy door: POST is not a door", r.status_code == 405, str(r.status_code))
for s in ("plugins", "schedule", "events", "orders", "runs", "system"):
    r = client.get(PANEL + "/partials/dash/" + s)
    check(f"lazy door: '{s}' renders", r.status_code == 200 and len(r.text) > 30,
          f"{r.status_code} len={len(r.text)}")
r = client.get(PANEL + "/partials/dash/plugins")
check("plugin tile: kernel-gate warning shown", "AIA_PLUGINS=0" in r.text)
r = client.get(PANEL + "/partials/dash/events")
check("event tile: seeded event visible", "seed event for the bell" in r.text)
r = client.get(PANEL + "/partials/dash/runs")
check("runs tile: 4 recent runs with statuses", r.text.count("badge") >= 4 and "trace" in r.text)
r = client.get(PANEL + "/partials/dash/orders")
check("orders tile: the order form + CSRF", 'action="' + PANEL + '/orders/add"' in r.text
      and 'name="_csrf"' in r.text)
r = client.get(PANEL + "/partials/dash/system")
check("system tile: kernel version + uptime", f"v{config.VERSION}" in r.text and "Uptime" in r.text)
check("system tile: db size humanized", "Database" in r.text and " B" in r.text or "KB" in r.text)
check("system tile: the seeded backup counted", "20260101-000000-test" in r.text)
check("system tile: no secrets leak", "sacred-passphrase" not in r.text)
check("uptime: BOOT_TS is real", time.time() - BOOT_TS < 600)

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — the Command Deck holds the line.")
