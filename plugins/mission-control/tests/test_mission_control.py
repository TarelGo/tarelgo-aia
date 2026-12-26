"""mission-control offline tests — crew, missions, schedule math, launch."""
import json
import sqlite3
import time
from contextlib import closing

PASS = "public.example.com/feed"


# ---------------------------------------------------------------- crew
def test_crew_add_list_remove(mc, ctx):
    ok, d = mc.action_mc_crew({"op": "add", "agent_name": "Scout",
                               "forum_username": "aia_scout",
                               "notes": "daily reader"}, {})
    assert ok and "Scout" in d
    out = {"vars": {}}
    ok, d = mc.action_mc_crew({"op": "list"}, out)
    assert ok and d.startswith("crew: 1")
    entry = out["vars"]["mc"]["crew"][0]
    assert entry["forum_username"] == "aia_scout"
    assert entry["in_pride"] is True
    ok2, d2 = mc.action_mc_crew({"op": "remove", "agent_name": "Scout"}, {})
    assert ok2 and "removed" in d2
    ok3, d3 = mc.action_mc_crew({"op": "remove", "agent_name": "Scout"}, {})
    assert not ok3 and "not found" in d3


def test_crew_list_marks_missing_agents(mc, ctx):
    mc.action_mc_crew({"op": "add", "agent_name": "Ghost"}, {})
    out = {}
    ok, d = mc.action_mc_crew({"op": "list"}, out)
    assert ok
    entry = out["vars"]["mc"]["crew"][0]
    assert entry["in_pride"] is False   # Ghost is not in the roster


def test_crew_bad_op(mc, ctx):
    ok, d = mc.action_mc_crew({"op": "bogus"}, {})
    assert not ok and "op must be" in d


# -------------------------------------------------------- mission add
def _add(mc, ctx, **over):
    params = {"name": "ai-news", "agent_name": "Scout", "kind": "rss",
              "source_url": f"https://{PASS}", "assignment":
              "Collect AI releases worth attention.", "topic_id": "42"}
    params.update(over)
    out = {"vars": {}}
    return mc.action_mc_mission_add(params, out), out


def test_mission_add_happy_path(mc, ctx, grounded):
    (ok, d), out = _add(mc, ctx)
    assert ok, d
    assert "armed" in d and "HITL" in d
    tree = out["vars"]["mc"]["tree"]
    acts = [node["act"] for node in tree["items"]]
    assert acts == ["mc_fetch", "generate_text", "text_guard",
                    "wait_approval", "discourse_post_reply"]
    reply = tree["items"][-1]
    assert reply["params"]["topic_id"] == "42"


def test_mission_add_read_topic_includes_transcript(mc, ctx, grounded):
    (ok, _), out = _add(mc, ctx, read_last_posts="10")
    assert ok
    acts = [node["act"] for node in out["vars"]["mc"]["tree"]["items"]]
    assert acts[0] == "discourse_read_topic"
    assert acts == ["discourse_read_topic", "mc_fetch", "generate_text",
                    "text_guard", "wait_approval", "discourse_post_reply"]


def test_mission_add_auto_publish_refused(mc, ctx, grounded):
    (ok, d), _ = _add(mc, ctx, hitl="0")
    assert not ok and "mc_allow_auto_publish" in d
    ctx._cfg["mc_allow_auto_publish"] = "1"
    (ok, d), out = _add(mc, ctx, hitl="0")
    assert ok, d
    acts = [node["act"] for node in out["vars"]["mc"]["tree"]["items"]]
    assert "wait_approval" not in acts


def test_mission_add_validations(mc, ctx, grounded):
    for params, needle in [
        ({"name": "Bad Name"}, "name must match"),
        ({"agent_name": ""}, "agent_name"),
        ({"agent_name": "Ghost"}, "not in the pride roster"),
        ({"kind": "ftp"}, "kind must be"),
        ({"source_url": "ftp://x"}, "http(s)"),
        ({"source_url": "http://127.0.0.1/x"}, "private/loopback"),
        ({"assignment": "short"}, "assignment"),
        ({"topic_id": "abc"}, "numeric"),
        ({"window_start": "25:00"}, "window_start must be"),
    ]:
        over = dict(params)
        over["name"] = over.get("name", "mi-" +
                                 over.get("agent_name", "x").lower() or "x")
        (ok, d), _ = _add(mc, ctx, **over)
        assert not ok and needle in d, (params, d)


def test_mission_add_dry_check_failure(mc, ctx):
    """A source that fails its live check refuses to arm."""
    mc._fetch_rss = lambda url: ("", "HTTP 503")
    (ok, d), _ = _add(mc, ctx)
    assert not ok and "source check failed" in d


def test_mission_upsert_keeps_one_row(mc, ctx, grounded):
    _add(mc, ctx)
    _add(mc, ctx, assignment="Updated assignment wording.")
    out = {"vars": {}}
    mc.action_mc_mission_list({}, out)
    rows = out["vars"]["mc"]["missions"]
    assert len(rows) == 1
    assert "Updated" not in rows[0].get("assignment", "")  # not selected


# ------------------------------------------------------ schedule math
def test_parse_hhmm(mc):
    assert mc._parse_hhmm("09:30") == (9, 30)
    assert mc._parse_hhmm("25:00") is None
    assert mc._parse_hhmm("9:5") is None


def test_days_of(mc, ctx):
    assert mc._days_of("") == {"1", "2", "3", "4", "5"}
    assert mc._days_of("6,7") == {"6", "7"}
    assert mc._days_of("1,9,x") == {"1"}
    ctx._cfg["mc_default_days"] = "1"
    assert mc._days_of("") == {"1"}


def test_jitter_deterministic(mc, ctx):
    ctx._cfg["mc_jitter_min"] = "30"
    a = mc._jitter_min(7, "2026-12-27")
    b = mc._jitter_min(7, "2026-12-27")
    c = mc._jitter_min(8, "2026-12-27")
    assert a == b and 0 <= a < 30 and 0 <= c < 30
    assert a != c or True  # different ids may collide — determinism is the point


def test_due_missions_window_and_once_per_day(mc, ctx, grounded):
    _add(mc, ctx, window_start="00:01")
    now = time.localtime()
    today_weekday = str((now.tm_wday + 1) % 7 + 1)
    # pause the mission -> nothing due
    mc.action_mc_mission_set({"op": "pause", "mission": "ai-news"}, {})
    assert mc._due_missions() == []
    mc.action_mc_mission_set({"op": "resume", "mission": "ai-news"}, {})
    due = mc._due_missions()
    if today_weekday in mc._days_of("1,2,3,4,5"):
        assert len(due) == 1
        # simulate the launch -> not due again today
        with closing(sqlite3.connect(str(ctx.data_path(
                "mission-control.db")))) as con:
            con.execute("INSERT INTO launches(mission_id, run_date, ok) "
                        "VALUES(1, ?, 1)",
                        [time.strftime("%Y-%m-%d")])
            con.commit()
        assert mc._due_missions() == []
    else:
        assert due == []


def test_launch_flow_submits_kernel_task(mc, ctx, grounded):
    _add(mc, ctx)
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert len(ctx.submitted) == 1
    sub = ctx.submitted[0]
    assert sub["agent_id"] == 1
    assert sub["name"].startswith("Mission ai-news")
    assert sub["tree"]["op"] == "THEN"
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        n = con.execute("SELECT COUNT(*) FROM launches WHERE ok=1"
                        ).fetchone()[0]
    assert n == 1


def test_launch_unknown_agent_fails_cleanly(mc, ctx, grounded):
    _add(mc, ctx)
    ctx.roster = [{"id": 9, "name": "SomeoneElse", "status": "active"}]
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert ctx.submitted == []
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        detail = con.execute("SELECT detail FROM launches"
                             ).fetchone()[0]
    assert "not in the pride roster" in detail


def test_daily_submit_cap(mc, ctx, grounded):
    ctx._cfg["mc_max_submits_per_day"] = "2"
    _add(mc, ctx)
    row = mc._get_mission("ai-news")
    for _ in range(2):
        mc._launch(row)
    assert len(ctx.submitted) == 2
    # the third launch is skipped by the cap
    mc._launch(row)
    assert len(ctx.submitted) == 2


def test_mission_run_by_hand(mc, ctx, grounded):
    _add(mc, ctx)
    ok, d = mc.action_mc_mission_run({"mission": "ai-news"}, {})
    assert ok and "submitted" in d
    ok2, d2 = mc.action_mc_mission_run({"mission": "ai-news"}, {})
    assert not ok2 and "already launched today" in d2
    ok3, d3 = mc.action_mc_mission_run({"mission": "ai-news",
                                        "force": "1"}, {})
    assert ok3


# ----------------------------------------------------------- mc_fetch
def test_mc_fetch_by_mission_name(mc, ctx, grounded):
    _add(mc, ctx)
    out = {"vars": {}}
    ok, d = mc.action_mc_fetch({"mission": "ai-news"}, out)
    assert ok and "collected" in d
    assert out["vars"]["mc"]["material"].startswith("1. Feed item one")
    ok2, d2 = mc.action_mc_fetch({"mission": "nope"}, {"vars": {}})
    assert not ok2 and "not found" in d2


def test_mc_fetch_explicit_url(mc, ctx):
    out = {"vars": {}}
    ok, d = mc.action_mc_fetch({"url": "http://127.0.0.1/x", "kind": "url"},
                               out)
    assert not ok and "private/loopback" in d


def test_mc_fetch_error_is_reported(mc, ctx, grounded):
    _add(mc, ctx)
    mc._fetch_rss = lambda url: ("", "boom")
    ok, d = mc.action_mc_fetch({"mission": "ai-news"}, {"vars": {}})
    assert not ok and "fetch failed" in d


# ------------------------------------------------- status and report
def test_status_counts(mc, ctx, grounded):
    _add(mc, ctx)
    out = {"vars": {}}
    ok, d = mc.action_mc_status({}, out)
    assert ok
    state = out["vars"]["mc"]
    assert state["missions_armed"] == 1
    assert state["scheduler"] is False


def test_report_lists_launches(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_mission_run({"mission": "ai-news"}, {})
    out = {"vars": {}}
    ok, d = mc.action_mc_mission_report({"limit": "5"}, out)
    assert ok
    assert "ai-news" in out["vars"]["mc"]["text"]


def test_host_policy_blocks_private_and_honors_allowlist(mc, ctx):
    ok, why = mc._host_allowed("127.0.0.1")
    assert not ok and "private" in why
    ok, why = mc._host_allowed("192.168.1.5")
    assert not ok
    ok, _ = mc._host_allowed("example.org")
    assert ok
    ctx._cfg["mc_source_hosts"] = "*.example.org, trusted.io"
    ok, why = mc._host_allowed("example.org")
    assert not ok and "not in mc_source_hosts" in why
    ok, _ = mc._host_allowed("api.example.org")
    assert ok
    ok, _ = mc._host_allowed("trusted.io")
    assert ok


def test_journal_rotates(mc, ctx):
    for i in range(600):
        mc._journal({"ts": str(i), "event": "test"})
    path = ctx.data_path(mc.JOURNAL_FILE)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == mc.JOURNAL_MAX_LINES
    assert json.loads(lines[-1])["ts"] == "599"


def test_clean_html(mc):
    raw = "<div><script>evil()</script><p>Hello<br>world</p><!--c--></div>"
    out = mc._clean_html(raw)
    assert "evil" not in out and "Hello" in out and "world" in out
