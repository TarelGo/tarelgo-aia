"""aiki-hands offline test suite (no kernel, no bridge, no pyautogui)."""
import base64
import json
import time
import urllib.request

import pytest

from conftest import PNG_B64, make_template

GOOD_STEPS = [
    {"type": "move", "x": 100, "y": 100, "duration_ms": 100,
     "relative": False},
    {"type": "click", "x": 100, "y": 100, "button": "left", "clicks": 1,
     "duration_ms": 120},
    {"type": "wait", "ms": 200},
]


# ---------------------------------------------------------------- manifest
def test_manifest_is_strict_and_wired(ah):
    import yaml
    from pathlib import Path
    mpath = Path(ah.__file__).resolve().parent / "plugin.yaml"
    m = yaml.safe_load(mpath.read_text(encoding="utf-8"))
    assert m["name"] == "aiki-hands"
    assert m["version"] == "1.0.0"
    assert m["api"].startswith(">=2.")
    assert m["default_on"] is False
    assert m["entry"] == "plugin.py"
    assert len(m["actions"]) == 16
    import re
    for act in m["actions"]:
        assert re.match(r"^[a-z][a-z0-9_]{1,39}$", act["name"])
        assert act.get("description")
        fn = act.get("function")
        assert fn and callable(getattr(ah, fn, None)), fn
    for ev in m["events"]:
        assert ev.startswith("custom.aikihands.")
    perms = m["permissions"]
    assert perms["fs"] is True
    assert perms["tasks"] is True and perms["approvals"] is True
    assert "ah_bridge_token" in perms["secrets"]
    for key in perms["config"]:
        assert key.get("tip"), key["key"]


# ----------------------------------------------------------------- validation
def test_every_step_type_validates(ah):
    steps = [
        {"type": "move", "x": 10, "y": 20},
        {"type": "move", "x": -5, "y": 9, "relative": True},
        {"type": "click", "button": "right", "clicks": 2},
        {"type": "drag", "x1": 1, "y1": 2, "x2": 3, "y2": 4},
        {"type": "scroll", "dx": 0, "dy": -3},
        {"type": "tap", "keys": "ctrl+shift+t"},
        {"type": "text", "text": "hello\nworld"},
        {"type": "wait", "ms": 1000},
        {"type": "shot", "label": "proof"},
        {"type": "loop", "repeat": 3,
         "steps": [{"type": "scroll", "dy": 1}]},
    ]
    out, expanded, err = ah._validate_steps(steps, 200, 600)
    assert not err, err
    assert len(out) == 10
    assert expanded == 12  # 9 flat + 3 loop iterations


def test_validation_refuses_the_bad_stuff(ah):
    bad = [
        [{"type": "fly"}],
        [{"type": "move", "x": 10, "y": 20, "evil": 1}],
        [{"type": "move", "x": "big", "y": 20}],
        [{"type": "move", "x": 99999, "y": 20}],
        [{"type": "click", "x": 1, "button": "laser"}],
        [{"type": "click", "x": 1}],
        [{"type": "scroll", "dx": 0, "dy": 0}],
        [{"type": "scroll", "dy": 99}],
        [{"type": "tap", "keys": "ctrl+evil+shell"}],
        [{"type": "tap", "keys": "ctrl+s+x+y"}],
        [{"type": "text", "text": ""}],
        [{"type": "text", "text": "x" * 501}],
        [{"type": "text", "text": "bad\x00char"}],
        [{"type": "wait", "ms": 5}],
        [{"type": "wait", "ms": 999999}],
        [{"type": "loop", "repeat": 1, "steps": [{"type": "wait",
                                                  "ms": 50}]}],
        [{"type": "loop", "repeat": 3,
          "steps": [{"type": "loop", "repeat": 2,
                     "steps": [{"type": "wait", "ms": 50}]}]}],
        [{"type": "loop", "repeat": 3, "steps": []}],
        [],
        "not-a-list",
    ]
    for steps in bad:
        _, _, err = ah._validate_steps(steps, 200, 600)
        assert err, f"must refuse: {steps!r}"


def test_expanded_cap_is_enforced(ah):
    big = [{"type": "loop", "repeat": 20,
            "steps": [{"type": "wait", "ms": 50}] * 40}]
    _, _, err = ah._validate_steps(big, 200, 600)
    assert "expand" in err and "600" in err


def test_steps_pretty_and_key_aliases(ah):
    out, _, _ = ah._validate_steps(
        [{"type": "tap", "keys": "control+return"},
         {"type": "text", "text": "hi"}], 10, 100)
    assert out[0]["keys"] == "ctrl+enter"
    pretty = ah._steps_pretty(out)
    assert "tap ctrl+enter" in pretty and "type 2 chars" in pretty


# ------------------------------------------------------------- template ops
def test_template_crud_cycle(ah, ctx):
    row = make_template(ah, ctx, name="crud", tags="demo, routine")
    assert row["status"] == "armed"
    assert row["step_count"] == 3
    assert row["version"] == 1
    # duplicate refused
    ok, detail = ah.ah_template_add({"name": "crud", "steps": "[ ]"}, {})
    assert not ok and "exists" in detail
    # edit bumps version
    out = {}
    ok, detail = ah.ah_template_set({"op": "edit", "template": "crud",
                                     "notes": "changed"}, out)
    assert ok and ah._template_by_name("crud")["version"] == 2
    # clone lands paused
    ok, _ = ah.ah_template_set({"op": "clone", "template": "crud",
                                "name": "crud-copy"}, {})
    assert ok
    clone = ah._template_by_name("crud-copy")
    assert clone["status"] == "paused"
    # pause / resume / remove
    ah.ah_template_set({"op": "pause", "template": "crud"}, {})
    assert ah._template_by_name("crud")["status"] == "paused"
    ah.ah_template_set({"op": "resume", "template": "crud"}, {})
    assert ah._template_by_name("crud")["status"] == "armed"
    ok, _ = ah.ah_template_set({"op": "remove", "template": "crud"}, {})
    assert ok and ah._template_by_name("crud") is None


def test_template_add_refuses_bad_fields(ah, ctx):
    cases = [
        {"name": "Bad Name", "steps": json.dumps(GOOD_STEPS)},
        {"name": "ok-name", "steps": "[]"},
        {"name": "ok-name", "steps": json.dumps([{"type": "fly"}])},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "fail_policy": "explode"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "schedule_mode": "hourly"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "schedule_mode": "daily", "days": "9,10"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "schedule_mode": "daily", "window_start": "25:00"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "schedule_mode": "interval"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "report_topic_id": "abc"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "report_agent": "Ghost"},
        {"name": "ok-name", "steps": json.dumps(GOOD_STEPS),
         "status": "flying"},
    ]
    for params in cases:
        ok, detail = ah.ah_template_add(params, {})
        assert not ok, params
    assert ah._template_by_name("ok-name") is None


def test_template_list_and_get(ah, ctx):
    make_template(ah, ctx, name="alpha", tags="one")
    make_template(ah, ctx, name="beta", tags="two",
                  schedule_mode="daily", days="1,3,5",
                  window_start="07:15")
    out = {}
    ok, detail = ah.ah_template_list({"tag": "two"}, out)
    assert ok and len(out["vars"]["ah"]["templates"]) == 1
    assert "beta" in out["vars"]["ah"]["text"]
    ok, _ = ah.ah_template_list({"status": "armed"}, {})
    out = {}
    ok, _ = ah.ah_template_get({"template": "beta"}, out)
    data = out["vars"]["ah"]["template"]
    assert data["schedule_mode"] == "daily"
    assert "move" in data["steps_pretty"]
    assert data["last_runs"] == []


def test_export_import_roundtrip(ah, ctx):
    make_template(ah, ctx, name="exp1", schedule_mode="interval",
                  every_min=30)
    out = {}
    ok, detail = ah.ah_template_export({"template": "exp1"}, out)
    assert ok and "exp1" in out["vars"]["ah"]["export"]
    blob = out["vars"]["ah"]["export"]
    ah.ah_template_set({"op": "remove", "template": "exp1"}, {})
    ok, detail = ah.ah_template_import({"json": blob}, out)
    assert ok and out["vars"]["ah"]["added"] == ["exp1"]
    row = ah._template_by_name("exp1")
    assert row["status"] == "paused" and row["every_min"] == 30
    # bad kind refused
    ok, detail = ah.ah_template_import(
        {"json": json.dumps({"kind": "other"})}, {})
    assert not ok and "not an aiki-hands export" in detail
    # bad rows refused with a report
    bad = {"kind": "aiki-hands-templates", "templates": [
        {"name": "no-steps"}, {"name": "Bad!"}]}
    ok, detail = ah.ah_template_import({"json": json.dumps(bad)}, {})
    assert ok and out.get("vars", {}).get("ah", {}).get("refused") is not \
        None and "refused: 2" in detail or "2 refused" in detail


# ------------------------------------------------------------------ runs
def test_run_happy_path(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="happy")
    out = {}
    ok, detail = ah.ah_run({"template": "happy"}, out)
    assert ok and "queued" in detail
    run_id = int(detail.split("#")[1].split()[0])
    ah._execute_run(run_id)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=?",
                               [run_id]).fetchone())
        steps = [dict(r) for r in con.execute(
            "SELECT * FROM run_steps WHERE run_id=? ORDER BY idx",
            [run_id]).fetchall()]
    assert row["status"] == "done"
    assert row["steps_total"] == 3 and row["steps_done"] == 3
    assert len(steps) == 3
    assert all(s["ok"] for s in steps)
    assert "DONE" in row["report"]
    assert bridge_ok.do_calls and bridge_ok.do_calls[0]["step"]["type"] \
        == "move"
    events = [e for e, _ in ctx.events]
    assert "custom.aikihands.run" in events


def test_run_fail_stop_policy(ah, ctx):
    ctx.bridge_mode = "fail"
    make_template(ah, ctx, name="stoper")
    ah.ah_run({"template": "stoper"}, {})
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
        steps = con.execute("SELECT * FROM run_steps WHERE run_id=1"
                            ).fetchall()
    assert row["status"] == "failed"
    assert row["steps_done"] == 1 and row["steps_failed"] == 1
    assert len(steps) == 1  # stop at the first failure
    assert "FAIL" in row["report"] and "simulated" in row["report"]


def test_run_fail_continue_policy_walks_everything(ah, ctx):
    ctx.bridge_mode = "fail"
    make_template(ah, ctx, name="walker", fail_policy="continue")
    ah.ah_run({"template": "walker"}, {})
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
        steps = con.execute("SELECT * FROM run_steps WHERE run_id=1"
                            ).fetchall()
    assert row["status"] == "failed"
    assert len(steps) == 3  # all steps attempted despite failures


def test_run_retry_policy_recovers(ah, ctx):
    calls = {"n": 0}

    def flaky_once(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "error": "transient", "detail": "",
                    "ms": 1}
        return {"ok": True, "detail": "recovered", "ms": 2}

    ctx.do_behavior = flaky_once
    make_template(ah, ctx, name="flaky", fail_policy="retry",
                  retry_max=2)
    ah.ah_run({"template": "flaky"}, {})
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "done"
    assert row["retries"] == 1
    assert "recovered" in row["report"]


def test_run_failsafe_error_is_reported(ah, ctx):
    ctx.bridge_mode = "failsafe"
    make_template(ah, ctx, name="panic")
    ah.ah_run({"template": "panic"}, {})
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "failed"
    assert "FAILSAFE" in row["report"]


def test_run_screenshots_saved(ah, ctx):
    ctx.bridge_mode = "shot"
    steps = [{"type": "shot", "label": "proof"},
             {"type": "wait", "ms": 50}]
    make_template(ah, ctx, name="shooter", steps=steps)
    ah.ah_run({"template": "shooter"}, {})
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
        shots = [dict(r) for r in con.execute(
            "SELECT shot FROM run_steps WHERE run_id=1 AND shot!=''"
            ).fetchall()]
    assert row["shots"] == 1 and len(shots) == 1
    assert shots[0]["shot"].startswith("shots/run-1/")
    raw = ctx.data_path(shots[0]["shot"])
    assert raw.is_file() and len(raw.read_bytes()) > 0


def test_oversized_shot_is_dropped(ah, ctx):
    big = base64.b64encode(b"x" * (900 * 1024)).decode()
    rel = ah._save_shot(99, 1, "big", big)
    assert rel == ""  # above ah_max_screenshot_kb default 800 KB


def test_run_pause_resume_and_cancel(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="ctrl")
    ah.ah_run({"template": "ctrl"}, {})  # run 1

    def pause_then_ok(payload):
        if payload["idx"] == 2:
            ah.ah_run_control({"run": payload["run_id"], "op": "pause"},
                              {})
        return {"ok": True, "detail": "ok", "ms": 1}

    ctx.do_behavior = pause_then_ok
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "paused"
    assert row["steps_done"] == 2  # step 2 executed, then the pause landed
    # resume from cursor
    ok, _ = ah.ah_run_control({"run": 1, "op": "resume"}, {})
    assert ok
    ctx.do_behavior = None
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "done" and row["steps_total"] == 3
    # cancel path
    ah.ah_run({"template": "ctrl"}, {})  # run 2
    ah.ah_run_control({"run": 2, "op": "cancel"}, {})
    ah._execute_run(2)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=2").fetchone())
    assert row["status"] == "cancelled"
    # resume of a finished run refused
    ok, detail = ah.ah_run_control({"run": 2, "op": "resume"}, {})
    assert not ok and "cancelled" in detail


def test_kill_switch_blocks_and_freezes(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="loyal")
    ctx.kill_switch = True
    ok, detail = ah.ah_run({"template": "loyal"}, {})
    assert not ok and "kill switch" in detail
    ctx.kill_switch = False
    ah.ah_run({"template": "loyal"}, {})  # run 1

    def kill_mid_run(payload):
        if payload["idx"] == 2:
            ctx.kill_switch = True
        return {"ok": True, "detail": "ok", "ms": 1}

    ctx.do_behavior = kill_mid_run
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "paused"
    assert "kill switch" in row["detail"]
    ctx.kill_switch = False


def test_daily_cap_and_force(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="capped", max_runs_day=1)
    ok, _ = ah.ah_run({"template": "capped"}, {})
    assert ok
    ah._execute_run(1)
    ok, detail = ah.ah_run({"template": "capped"}, {})
    assert not ok and "flew 1x today" in detail
    ok, detail = ah.ah_run({"template": "capped", "force": "1"}, {})
    assert ok and "queued" in detail
    # fleet-wide cap
    ctx._cfg["ah_max_runs_per_day"] = "1"
    ok, detail = ah.ah_run({"template": "capped", "force": "1"}, {})
    assert not ok and "daily run cap" in detail


def test_scheduled_run_of_paused_template_is_refused(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="sleepy", schedule_mode="daily",
                  days="1,2,3,4,5,6,7", window_start="00:00")
    ah.ah_template_set({"op": "pause", "template": "sleepy"}, {})
    template = ah._template_by_name("sleepy")
    ok, detail = ah._enqueue_run(template, "scheduled", "scheduler")
    assert ok  # the run is queued anyway (caps/kill checked first)
    ah._execute_run(1)
    with ah._con() as con:
        row = dict(con.execute("SELECT * FROM runs WHERE id=1").fetchone())
    assert row["status"] == "cancelled"
    assert "paused" in row["detail"]


# ------------------------------------------------------------------ report
def test_report_filed_by_reporter_agent(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="reported", report_topic_id="42",
                  report_agent="Scout")
    ah.ah_run({"template": "reported"}, {})
    ah._execute_run(1)
    assert len(ctx.submitted) == 1
    sub = ctx.submitted[0]
    assert sub["agent_id"] == 1
    assert sub["name"].startswith("Hands report reported")
    items = sub["tree"]["items"]
    assert items[0]["act"] == "generate_text"
    assert "run #1" in items[0]["params"]["prompt"]
    assert items[1]["act"] == "text_guard"
    assert items[2] == {"act": "discourse_post_reply",
                        "params": {"topic_id": "42"}}
    with ah._con() as con:
        row = dict(con.execute("SELECT task_id FROM runs WHERE id=1"
                               ).fetchone())
    assert row["task_id"].startswith("task #")
    assert "custom.aikihands.report" in [e for e, _ in ctx.events]


def test_report_unknown_agent_stays_in_journal(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="orphan", report_topic_id="42",
                  report_agent="Scout")
    ctx.roster = []  # the reporter agent left the pride
    ah.ah_run({"template": "orphan"}, {})
    ah._execute_run(1)
    assert ctx.submitted == []
    lines = ctx.data_path("journal.jsonl").read_text(
        encoding="utf-8").splitlines()
    events = [json.loads(l).get("event") for l in lines if l.strip()]
    assert "report-refused" in events


def test_ah_report_variants(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="rep")
    ah.ah_run({"template": "rep"}, {})
    ah._execute_run(1)
    out = {}
    ok, _ = ah.ah_report({"run": "1"}, out)
    assert ok and "DONE" in out["vars"]["ah"]["report"]
    ok, detail = ah.ah_report({"template": "rep"}, out)
    assert ok and "last 1 run(s)" in detail
    ok, _ = ah.ah_report({"run": "999"}, {})
    assert not ok


# ------------------------------------------------------------------ HITL
def test_hitl_defers_scheduled_launches(ah, ctx, bridge_ok):
    ctx._cfg["ah_require_hitl"] = "1"
    make_template(ah, ctx, name="gated", schedule_mode="daily",
                  days="1,2,3,4,5,6,7", window_start="00:00")
    template = ah._template_by_name("gated")
    ok, detail = ah._defer_launch(template, "scheduled")
    assert ok and "approval #" in detail
    aid = detail.split("#")[1].split()[0]
    assert ctx.last_approval_prompt.startswith(
        "aiki-hands: run template 'gated'")
    # pending verdict -> nothing flies
    ah._hitl_tick()
    assert ah._next_queued_run() is None
    # approve -> queued with the hitl trigger
    ctx.approvals[aid] = "approved"
    ah._hitl_tick()
    run_id = ah._next_queued_run()
    assert run_id is not None
    with ah._con() as con:
        row = dict(con.execute("SELECT trigger FROM runs WHERE id=?",
                               [run_id]).fetchone())
    assert row["trigger"] == "hitl"
    assert "custom.aikihands.hitl" in [e for e, _ in ctx.events]


def test_hitl_reject_and_ttl_silence(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="gated2")
    template = ah._template_by_name("gated2")
    ok, detail = ah._defer_launch(template, "scheduled")
    aid = detail.split("#")[1].split()[0]
    ctx.approvals[aid] = "rejected"
    ah._hitl_tick()
    assert ah._next_queued_run() is None
    with ah._con() as con:
        left = con.execute("SELECT COUNT(*) c FROM kv WHERE key LIKE "
                           "'hitl:%'").fetchone()["c"]
    assert left == 0
    # TTL silence
    ok, detail = ah._defer_launch(template, "scheduled")
    aid = detail.split("#")[1].split()[0]
    with ah._con() as con, con:
        con.execute("UPDATE kv SET value=? WHERE key=?",
                    [json.dumps({"template_id": template["id"],
                                 "template_name": template["name"],
                                 "trigger": "scheduled",
                                 "expires": time.time() - 10}),
                     f"hitl:{aid}"])
    ah._hitl_tick()
    with ah._con() as con:
        left = con.execute("SELECT COUNT(*) c FROM kv WHERE key LIKE "
                           "'hitl:%'").fetchone()["c"]
    assert left == 0 and ah._next_queued_run() is None


# ---------------------------------------------------------------- schedule
def test_due_templates_daily_and_interval(ah, ctx):
    make_template(ah, ctx, name="daily1", schedule_mode="daily",
                  days="1,2,3,4,5,6,7", window_start="00:00")
    due = ah._due_templates()
    assert [t["name"] for t in due] == ["daily1"]
    # flown today -> not due again
    with ah._con() as con, con:
        con.execute("INSERT INTO runs(template_id, template_name,"
                    " trigger, status, created_at) VALUES(?,?,?,?,?)",
                    [1, "daily1", "scheduled", "done", time.time()])
    due = ah._due_templates()
    assert due == []
    # interval mode: not due right after a run
    make_template(ah, ctx, name="int1", schedule_mode="interval",
                  every_min=30)
    ah.ah_run({"template": "int1"}, {})
    ah._execute_run(2)
    due = ah._due_templates()
    assert [t["name"] for t in due] == []
    # ...but due when the last run is older than every_min
    with ah._con() as con, con:
        con.execute("UPDATE runs SET created_at=? WHERE template_id=?",
                    [time.time() - 3600, 2])
    due = ah._due_templates()
    assert [t["name"] for t in due] == ["int1"]
    # kill switch stops everything
    ctx.kill_switch = True
    assert ah._due_templates() == []
    ctx.kill_switch = False


def test_deck_op_queue_drains_into_actions(ah, ctx):
    make_template(ah, ctx, name="queued")
    ok, detail = ah.enqueue_request("template_set", {
        "op": "pause", "template": "queued"}, actor="panel")
    assert ok
    n = ah._drain_requests()
    assert n == 1
    assert ah._template_by_name("queued")["status"] == "paused"
    # unknown kinds queue but drain as failed
    ok, _ = ah.enqueue_request("do_everything", {}, actor="panel")
    assert ok
    ah._drain_requests()
    with ah._con() as con:
        row = con.execute("SELECT state FROM deck_requests WHERE kind="
                          "'do_everything'").fetchone()
    assert row["state"] == "failed"


# ------------------------------------------------------------------ bridge
def test_bridge_host_policy(ah, ctx):
    ok, why = ah._bridge_host_ok("http://127.0.0.1:8797")
    assert ok
    ok, why = ah._bridge_host_ok("http://localhost:8797")
    assert ok
    ok, why = ah._bridge_host_ok("http://192.168.1.20:8797")
    assert not ok and "not loopback" in why
    ctx._cfg["ah_bridge_allow_remote"] = "1"
    ok, _ = ah._bridge_host_ok("http://192.168.1.20:8797")
    assert ok


def test_bridge_call_requires_token(ah, ctx):
    del ctx.secrets["ah_bridge_token"]
    try:
        ah._bridge_call("/api/health", {})
        raise AssertionError("must refuse without a token")
    except RuntimeError as exc:
        assert "token" in str(exc)


def test_bridge_probes(ah, ctx, bridge_ok):
    out = {}
    ok, detail = ah.ah_bridge({"op": "status"}, out)
    assert ok and "TestOS" in detail and "[1920, 1080]" in detail
    ok, detail = ah.ah_bridge({"op": "screen"}, out)
    assert ok and detail.startswith("probe screenshot saved:")
    ctx.bridge_mode = "down"
    ok, detail = ah.ah_bridge({"op": "status"}, out)
    assert ok and "DOWN" in detail
    ctx.bridge_mode = "refused"
    ok, detail = ah.ah_bridge({"op": "screen"}, {})
    assert not ok


def test_bridge_bad_json_response(ah, ctx, bridge_ok):
    ctx.bridge_mode = "badjson"
    try:
        ah._bridge_call("/api/validate", {"steps": []})
        raise AssertionError("must raise on non-JSON")
    except RuntimeError as exc:
        assert "non-JSON" in str(exc)


# ------------------------------------------------------------------ status
def test_ah_status_one_glance(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="st1")
    out = {}
    ok, detail = ah.ah_status({}, out)
    assert ok
    data = out["vars"]["ah"]
    assert data["armed"] == 1 and data["bridge"]["ok"] is True
    assert "aiki-hands 1.0.0" in detail and "bridge: UP" in detail
    ctx.kill_switch = True
    ok, detail = ah.ah_status({}, {})
    assert ok and "ON" in detail


def test_log_tail_and_journal(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="loggy")
    ah.ah_run({"template": "loggy"}, {})
    ah._execute_run(1)
    out = {}
    ok, detail = ah.ah_log_tail({"limit": 50}, out)
    assert ok and "queued" in out["vars"]["ah"]["text"]
    ok, detail = ah.ah_log_tail({"limit": 10, "event": "done"}, out)
    assert ok and "done" in out["vars"]["ah"]["text"]
    ok, detail = ah.ah_log_tail({"event": "no-such-event"}, out)
    assert ok and "(journal is empty)" in out["vars"]["ah"]["text"]


def test_restore_state_parks_live_runs(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="parked")
    ah.ah_run({"template": "parked"}, {})
    ah._restore_state()
    with ah._con() as con:
        row = dict(con.execute("SELECT status FROM runs WHERE id=1"
                               ).fetchone())
    assert row["status"] == "paused"


def test_runs_list_filters(ah, ctx, bridge_ok):
    make_template(ah, ctx, name="f1")
    ah.ah_run({"template": "f1"}, {})
    ah._execute_run(1)
    out = {}
    ok, _ = ah.ah_runs({"status": "done"}, out)
    assert ok and len(out["vars"]["ah"]["runs"]) == 1
    ok, _ = ah.ah_runs({"status": "failed"}, out)
    assert ok and out["vars"]["ah"]["runs"] == []
    ok, detail = ah.ah_runs({"template": "f1"}, out)
    assert ok and "#1" in out["vars"]["ah"]["text"]


# ------------------------------------------------------------------- deck
def test_deck_http_endpoints(ah, ctx, deck):
    mod, base = deck
    # health is open
    with urllib.request.urlopen(f"{base}/api/health") as resp:
        health = json.loads(resp.read())
    assert health["deck"] == "aiki-hands"
    # state without a token is refused
    try:
        urllib.request.urlopen(f"{base}/api/state")
        raise AssertionError("must refuse")
    except urllib.error.HTTPError as exc:
        assert exc.code == 403
    # root serves the SPA
    with urllib.request.urlopen(f"{base}/") as resp:
        page = resp.read().decode("utf-8")
    assert "aiki-hands deck" in page and "f-add" in page
    token = mod.current_token()
    req = urllib.request.Request(f"{base}/api/state",
                                 headers={"Authorization":
                                          f"Bearer {token}"})
    with urllib.request.urlopen(req) as resp:
        state = json.loads(resp.read())
    assert state["ok"] is True
    assert "templates" in state and "runs" in state and "bridge" in state
    # a queued op round-trips
    make_template(ah, ctx, name="deckop")
    body = json.dumps({"op": "run", "payload": {"template": "deckop"}}
                      ).encode()
    req = urllib.request.Request(f"{base}/api/op", data=body,
                                 headers={"Authorization":
                                          f"Bearer {token}",
                                          "Content-Type":
                                              "application/json"})
    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read())
    assert result["ok"] is True and result["op"] == "run"
    ah._drain_requests()
    run_id = ah._next_queued_run()
    assert run_id is not None
    # unknown op refused
    body = json.dumps({"op": "do_everything", "payload": {}}).encode()
    req = urllib.request.Request(f"{base}/api/op", data=body,
                                 headers={"Authorization":
                                          f"Bearer {token}"})
    try:
        urllib.request.urlopen(req)
        raise AssertionError("must refuse")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


def test_deck_binds_loopback_only(ah, ctx, deck):
    mod, _ = deck
    with pytest.raises(ValueError):
        mod.start(bind="0.0.0.0", port=0)
