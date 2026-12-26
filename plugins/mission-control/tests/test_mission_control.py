"""mission-control 2.0 offline tests — crew, missions, squads, kinds,
orders, fleet, deck sidecar, ingest, utilities, schedule math, launch."""
import json
import sqlite3
import time
import urllib.request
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


def test_persona_line_uses_crew_notes(mc, ctx):
    mc.action_mc_crew({"op": "add", "agent_name": "Scout",
                       "notes": "the deep reader"}, {})
    crew = mc._crew_notes()
    assert "the deep reader" in mc._persona_line("Scout", crew)
    assert mc._persona_line("Nobody", crew) == ""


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


# ------------------------------------------------------------ kinds v2
def test_mission_add_kind_tg_normalizes_url(mc, ctx, grounded):
    (ok, d), out = _add(mc, ctx, kind="tg", source_url="t.me/cats_daily")
    assert ok, d
    out2 = {"vars": {}}
    mc.action_mc_mission_list({}, out2)
    row = out2["vars"]["mc"]["missions"][0]
    assert row["source_url"] == "https://t.me/s/cats_daily"


def test_mission_add_kind_tg_invalid(mc, ctx, grounded):
    (ok, d), _ = _add(mc, ctx, kind="tg", source_url="https://example.com/x")
    assert not ok and "t.me" in d


def test_mission_add_kind_topic_needs_no_source(mc, ctx):
    (ok, d), out = _add(mc, ctx, kind="topic", source_url="",
                        read_last_posts="5")
    assert ok, d
    acts = [n["act"] for n in out["vars"]["mc"]["tree"]["items"]]
    assert acts == ["discourse_read_topic", "generate_text", "text_guard",
                    "wait_approval", "discourse_post_reply"]


def test_mission_add_kind_topic_requires_topic_id(mc, ctx):
    (ok, d), _ = _add(mc, ctx, kind="topic", source_url="", topic_id="")
    assert not ok and "topic_id is required" in d


def test_mission_add_kind_search_needs_searxng(mc, ctx, grounded):
    (ok, d), _ = _add(mc, ctx, kind="search", source_url="cat videos 2026")
    assert not ok and "mc_searxng_url" in d
    ctx._cfg["mc_searxng_url"] = "http://127.0.0.1:8888"
    (ok, d), _ = _add(mc, ctx, kind="search", source_url="cat videos 2026")
    assert ok, d


def test_search_carveout_only_for_configured_host(mc, ctx):
    ok, why = mc._host_allowed("127.0.0.1", "search")
    assert not ok and "private" in why  # no searxng configured
    ctx._cfg["mc_searxng_url"] = "http://127.0.0.1:8888"
    ok, why = mc._host_allowed("127.0.0.1", "search")
    assert ok  # the ONE carve-out
    ok, why = mc._host_allowed("127.0.0.1", "url")
    assert not ok  # same host, other kind — still refused
    ok, why = mc._host_allowed("192.168.1.5", "search")
    assert not ok


def test_mission_add_kind_relay(mc, ctx, grounded):
    (ok, d), out = _add(mc, ctx, kind="relay", source_url="",
                        relay_source="cats-line")
    assert ok, d
    tree = out["vars"]["mc"]["tree"]
    acts = [n["act"] for n in tree["items"]]
    assert acts == ["relay_scan", "generate_text", "text_guard",
                    "wait_approval", "relay_repost"]
    repost = tree["items"][-1]
    assert repost["params"]["source"] == "cats-line"
    assert repost["params"]["caption"] == "{text}"


def test_mission_add_kind_relay_needs_source_name(mc, ctx, grounded):
    (ok, d), _ = _add(mc, ctx, kind="relay", source_url="")
    assert not ok and "relay_source" in d


def test_mission_add_priority_and_tags(mc, ctx, grounded):
    (ok, d), out = _add(mc, ctx, priority="7", tags="News, Daily")
    assert ok
    out2 = {"vars": {}}
    mc.action_mc_mission_list({}, out2)
    row = out2["vars"]["mc"]["missions"][0]
    assert row["priority"] == 7 and row["tags"] == "news,daily"


# ------------------------------------------------------------- squads
def test_squad_mission_two_agents_two_flights(mc, ctx, grounded):
    mc.action_mc_crew({"op": "add", "agent_name": "Scout",
                       "notes": "the deep reader"}, {})
    (ok, d), _ = _add(mc, ctx, agents="Scout, Scribe")
    assert ok and "[Scout,Scribe]" in d.replace(" ", "")
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert len(ctx.submitted) == 2
    agents = [s["name"].split()[-1] for s in ctx.submitted]
    assert agents == ["Scout", "Scribe"]
    for s in ctx.submitted:
        assert s["agent_id"] in (1, 2)
    # the persona line from crew notes lands in the prompt
    prompt = ctx.submitted[0]["tree"]["items"][1]["params"]["prompt"]
    assert "the deep reader" in prompt
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con:
        rows = con.execute("SELECT agent_name, ok FROM launches"
                           ).fetchall()
    assert sorted(r[0] for r in rows) == ["Scout", "Scribe"]
    assert all(r[1] == 1 for r in rows)


def test_squad_all_expands_active_only(mc, ctx, grounded):
    ctx.roster.append({"id": 3, "name": "Sleeper", "breed": "aiki",
                       "status": "paused"})
    (ok, d), _ = _add(mc, ctx, agents="all", agent_name="")
    assert ok, d
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert len(ctx.submitted) == 2  # Sleeper is paused -> not expanded
    assert {s["name"].split()[-1] for s in ctx.submitted} == \
        {"Scout", "Scribe"}


def test_squad_spec_validation(mc, ctx, grounded):
    (ok, d), _ = _add(mc, ctx, agents="Scout,Ghost", agent_name="")
    assert not ok and "'Ghost' is not in the pride" in d
    many = ",".join(f"a{i}" for i in range(13))
    (ok, d), _ = _add(mc, ctx, agents=many, agent_name="")
    assert not ok and "at most 12" in d


def test_priority_reaches_tasks_submit(mc, ctx, grounded):
    _add(mc, ctx, priority="5")
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert ctx.submitted[0]["priority"] == 5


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
    a = mc._jitter_min("mc:7:2026-12-27")
    b = mc._jitter_min("mc:7:2026-12-27")
    c = mc._jitter_min("mc:8:2026-12-27")
    assert a == b and 0 <= a < 30 and 0 <= c < 30


def test_quiet_hours_parse(mc, ctx):
    ctx._cfg["mc_quiet_hours"] = "garbage"
    inside, why = mc._quiet_now()
    assert not inside and "bad mc_quiet_hours" in why
    ctx._cfg["mc_quiet_hours"] = "23:00-07:00"
    inside, why = mc._quiet_now()
    assert why == ""  # valid format; the in/out answer is time-dependent
    ctx._cfg["mc_quiet_hours"] = ""
    assert mc._quiet_now() == (False, "")


def test_due_missions_window_and_once_per_day(mc, ctx, grounded):
    _add(mc, ctx, window_start="00:01")
    now = time.localtime()
    today_weekday = str((now.tm_wday + 1) % 7 + 1)
    mc.action_mc_mission_set({"op": "pause", "mission": "ai-news"}, {})
    assert mc._due_missions() == []
    mc.action_mc_mission_set({"op": "resume", "mission": "ai-news"}, {})
    due = mc._due_missions()
    if today_weekday in mc._days_of("1,2,3,4,5"):
        assert len(due) == 1
        with closing(sqlite3.connect(str(ctx.data_path(
                "mission-control.db")))) as con:
            con.execute("INSERT INTO launches(mission_id, run_date, ok) "
                        "VALUES(1, ?, 1)",
                        [time.strftime("%Y-%m-%d")])
            con.commit()
        assert mc._due_missions() == []
    else:
        assert due == []


def test_retry_failed_launch(mc, ctx, grounded):
    """One failed launch today -> exactly one retry after the delay."""
    _add(mc, ctx, window_start="00:01")
    ctx._cfg["mc_retry_failed"] = "1"
    now = time.localtime()
    today_weekday = str((now.tm_wday + 1) % 7 + 1)
    if today_weekday not in mc._days_of("1,2,3,4,5"):
        return  # the retry math runs on flying days only
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        con.execute("INSERT INTO launches(mission_id, agent_name,"
                    " run_date, ok, ts) VALUES(1, 'Scout', ?, 0, ?)",
                    [time.strftime("%Y-%m-%d"), time.time() - 3600])
    due = mc._due_missions()
    assert len(due) == 1 and due[0].get("_retry") is True
    # a second launch record (even failed) closes the retry window
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        con.execute("INSERT INTO launches(mission_id, agent_name,"
                    " run_date, ok, ts) VALUES(1, 'Scout', ?, 0, ?)",
                    [time.strftime("%Y-%m-%d"), time.time() - 60])
    assert mc._due_missions() == []


def test_retry_disabled_by_default(mc, ctx, grounded):
    _add(mc, ctx, window_start="00:01")
    now = time.localtime()
    today_weekday = str((now.tm_wday + 1) % 7 + 1)
    if today_weekday not in mc._days_of("1,2,3,4,5"):
        return
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        con.execute("INSERT INTO launches(mission_id, agent_name,"
                    " run_date, ok, ts) VALUES(1, 'Scout', ?, 0, ?)",
                    [time.strftime("%Y-%m-%d"), time.time() - 3600])
    assert mc._due_missions() == []


def test_daily_submit_cap(mc, ctx, grounded):
    ctx._cfg["mc_max_submits_per_day"] = "2"
    _add(mc, ctx)
    row = mc._get_mission("ai-news")
    for _ in range(2):
        mc._launch(row)
    assert len(ctx.submitted) == 2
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


def test_launch_unknown_agent_fails_cleanly(mc, ctx, grounded):
    _add(mc, ctx)
    ctx.roster = [{"id": 9, "name": "SomeoneElse", "status": "active"}]
    row = mc._get_mission("ai-news")
    mc._launch(row)
    assert ctx.submitted == []
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con:
        detail = con.execute("SELECT detail FROM launches"
                             ).fetchone()[0]
    assert "not in the pride roster" in detail


# ------------------------------------------------------------ clone
def test_mission_clone_lands_paused(mc, ctx, grounded):
    _add(mc, ctx)
    ok, d = mc.action_mc_mission_set({"op": "clone",
                                      "mission": "ai-news"}, {})
    assert ok and "ai-news-copy" in d
    row = mc._get_mission("ai-news-copy")
    assert row["status"] == "paused"
    assert row["kind"] == "rss" and row["topic_id"] == 42
    ok2, d2 = mc.action_mc_mission_set({"op": "clone",
                                        "mission": "ai-news"}, {})
    assert not ok2 and "already exists" in d2


# ------------------------------------------------------- mc_fetch v2
def test_mc_fetch_by_mission_name(mc, ctx, grounded):
    _add(mc, ctx)
    out = {"vars": {}}
    ok, d = mc.action_mc_fetch({"mission": "ai-news"}, out)
    assert ok and "collected" in d
    assert out["vars"]["mc"]["material"].startswith("1. Feed item one")
    ok2, d2 = mc.action_mc_fetch({"mission": "nope"}, {"vars": {}})
    assert not ok2 and "not found" in d2


def test_mc_fetch_kind_guards(mc, ctx, grounded):
    _add(mc, ctx, kind="topic", source_url="")
    ok, d = mc.action_mc_fetch({"mission": "ai-news"}, {"vars": {}})
    assert not ok and "discourse_read_topic" in d
    _add(mc, ctx, name="cargo-run", kind="relay", source_url="",
         relay_source="cats-line", topic_id="")
    ok, d = mc.action_mc_fetch({"mission": "cargo-run"}, {"vars": {}})
    assert not ok and "relay_scan" in d


def test_mc_fetch_explicit_url(mc, ctx):
    out = {"vars": {}}
    ok, d = mc.action_mc_fetch({"url": "http://127.0.0.1/x", "kind": "url"},
                               out)
    assert not ok and "private/loopback" in d


def test_mc_fetch_tg_kind(mc, ctx, grounded):
    out = {"vars": {}}
    ok, d = mc.action_mc_fetch({"url": "t.me/cats", "kind": "tg"}, out)
    assert ok and "Cat post" in out["vars"]["mc"]["material"]


def test_mc_fetch_error_is_reported(mc, ctx, grounded):
    _add(mc, ctx)
    mc._fetch_rss = lambda url: ("", "boom")
    ok, d = mc.action_mc_fetch({"mission": "ai-news"}, {"vars": {}})
    assert not ok and "fetch failed" in d


# --------------------------------------------- orders (say/broadcast)
def test_mc_say_one_agent_with_topic(mc, ctx):
    ok, d = mc.action_mc_say({"agents": "Scout",
                              "prompt": "Check the deployment logs now",
                              "topic_id": "77"}, {})
    assert ok, d
    assert len(ctx.submitted) == 1
    sub = ctx.submitted[0]
    assert sub["agent_id"] == 1
    assert sub["name"].startswith("Order to Scout")
    acts = [n["act"] for n in sub["tree"]["items"]]
    assert acts == ["generate_text", "text_guard", "wait_approval",
                    "discourse_post_reply"]
    assert sub["tree"]["items"][-1]["params"]["topic_id"] == "77"
    prompt = sub["tree"]["items"][0]["params"]["prompt"]
    assert "Check the deployment logs" in prompt


def test_mc_say_without_topic_no_post_node(mc, ctx):
    ok, d = mc.action_mc_say({"agents": "Scribe",
                              "prompt": "Draft three names for the pet"},
                             {})
    assert ok, d
    acts = [n["act"] for n in ctx.submitted[0]["tree"]["items"]]
    assert acts == ["generate_text", "text_guard", "wait_approval"]


def test_mc_say_validations(mc, ctx):
    ok, d = mc.action_mc_say({"prompt": "hello there, agent"}, {})
    assert not ok and "agents=" in d
    ok, d = mc.action_mc_say({"agents": "Scout", "prompt": "short"}, {})
    assert not ok and "prompt is required" in d
    ok, d = mc.action_mc_say({"agents": "Scout", "prompt":
                              "publish without me",
                              "hitl": "0"}, {})
    assert not ok and "mc_allow_auto_publish" in d


def test_mc_broadcast_all_active_agents(mc, ctx):
    ctx.roster.append({"id": 3, "name": "Sleeper", "breed": "aiki",
                       "status": "paused"})
    ok, d = mc.action_mc_broadcast({"agents": "all",
                                    "briefing": "New forum rules land "
                                                "tomorrow, please review",
                                    "label": "standup"}, {})
    assert ok, d
    assert len(ctx.submitted) == 2
    names = [s["name"] for s in ctx.submitted]
    assert all("Briefing 'standup'" in n for n in names)
    persona = ctx.submitted[0]["tree"]["items"][0]["params"]["prompt"]
    assert "SQUAD BRIEFING" in persona


def test_mc_broadcast_refuses_empty_pride(mc, ctx):
    ctx.roster = []
    ok, d = mc.action_mc_broadcast({"agents": "all",
                                    "briefing": "nobody is home here"}, {})
    assert not ok and "ACTIVE agents" in d


def test_orders_respect_daily_cap(mc, ctx):
    ctx._cfg["mc_max_submits_per_day"] = "1"
    ok, d = mc.action_mc_broadcast({"agents": "Scout,Scribe",
                                    "briefing": "cap is one today"}, {})
    assert ok  # one submitted, one skipped by the cap
    assert "1 submitted" in d and "cap" in d


# ------------------------------------------------------------- fleet
def test_mc_fleet_stop_resume_state(mc, ctx):
    ok, d = mc.action_mc_fleet({"op": "stop"}, {})
    assert ok and "kill_switch ON" in d
    assert ctx.kill_switch is True
    assert ("stop_all", "", "mission-control") in ctx.control_calls
    ok, d = mc.action_mc_fleet({"op": "state"}, {})
    assert ok and "ON" in d
    ok, d = mc.action_mc_fleet({"op": "resume"}, {})
    assert ok and "off" in d
    assert ctx.kill_switch is False


def test_mc_fleet_squad_ops(mc, ctx):
    ok, d = mc.action_mc_fleet({"op": "squad_pause"}, {})
    assert not ok and "squad=" in d
    ok, d = mc.action_mc_fleet({"op": "squad_pause", "squad": "forum-swarm"},
                               {})
    assert ok and "forum-swarm" in d
    ok, d = mc.action_mc_fleet({"op": "squad_resume",
                                "squad": "forum-swarm"}, {})
    assert ok and ctx.paused_squads == []


def test_mc_fleet_bad_op(mc, ctx):
    ok, d = mc.action_mc_fleet({"op": "panic"}, {})
    assert not ok and "op must be" in d


# ------------------------------------------------------------- deck
def test_deck_token_and_health(deck):
    mod, url = deck
    tok = mod.current_token()
    assert len(tok) >= 24
    assert tok == mod.current_token()  # stable per install
    with urllib.request.urlopen(url + "/api/health") as r:
        data = json.loads(r.read())
    assert data["ok"] is True and data["deck"] == "mission-control"


def test_deck_state_requires_token(deck):
    mod, url = deck
    try:
        urllib.request.urlopen(url + "/api/state")
        assert False, "state must refuse without a token"
    except urllib.error.HTTPError as e:
        assert e.code == 403
    req = urllib.request.Request(url + "/api/state",
                                 headers={"X-Deck-Token":
                                          mod.current_token()})
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
    assert data["ok"] is True
    assert "missions" in data and "crew" in data and "requests" in data
    assert data["status"]["scheduler"] is False


def test_deck_op_queues_and_drains(deck, mc, ctx, grounded):
    mod, url = deck
    _add(mc, ctx)
    body = json.dumps({"op": "mission_set",
                       "payload": {"op": "pause", "mission": "ai-news"}})
    req = urllib.request.Request(url + "/api/op", data=body.encode(),
                                 headers={"X-Deck-Token":
                                          mod.current_token(),
                                          "Content-Type":
                                          "application/json"})
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
    assert data["ok"] is True and "queued" in data["detail"]
    assert mc._get_mission("ai-news")["status"] == "armed"  # not yet
    processed = mc._drain_requests()
    assert processed == 1
    assert mc._get_mission("ai-news")["status"] == "paused"
    out = {"vars": {}}
    mc.action_mc_log_tail({"limit": "5", "event": "deck-op"}, out)
    assert out["vars"]["mc"]["log"]


def test_deck_bad_op_refused(deck):
    mod, url = deck
    body = json.dumps({"op": "nuke_everything", "payload": {}})
    req = urllib.request.Request(url + "/api/op", data=body.encode(),
                                 headers={"X-Deck-Token":
                                          mod.current_token()})
    try:
        urllib.request.urlopen(req)
        assert False, "unknown op must refuse"
    except urllib.error.HTTPError as e:
        assert e.code == 400


def test_deck_refuses_non_loopback_bind(mc, ctx):
    mod = mc._deck_mod()
    mod.set_plugin(mc)
    for bad in ("0.0.0.0", "192.168.1.10", "10.0.0.5"):
        try:
            mod.start(bind=bad, port=0)
            assert False, f"{bad} bind must refuse"
        except ValueError as e:
            assert "LOOPBACK" in str(e)


def test_deck_lifecycle_actions(mc, ctx):
    ok, d = mc.action_mc_deck({"op": "status"}, {})
    assert ok and "OFF" in d
    ok, d = mc.action_mc_deck({"op": "start"}, {})
    assert ok and "http://127.0.0.1:" in d
    ok, d = mc.action_mc_deck({"op": "status"}, {})
    assert ok and "ON" in d
    ok, d = mc.action_mc_deck({"op": "token"}, {})
    assert ok and "deck token:" in d
    ok, d = mc.action_mc_deck({"op": "open"}, {})
    assert ok and "?token=" in d
    ok, d = mc.action_mc_deck({"op": "stop"}, {})
    assert ok and "stopped" in d
    ok, d = mc.action_mc_deck({"op": "bogus"}, {})
    assert not ok and "op must be" in d


# ------------------------------------------------------------ ingest
def test_ingest_run_queues_mission(mc, ctx, grounded):
    _add(mc, ctx)
    mc.on_ingest(ctx, {"json": {"action": "run", "mission": "ai-news"},
                       "ip": "203.0.113.9"})
    out = {"vars": {}}
    mc.action_mc_log_tail({"limit": "3", "event": "ingest"}, out)
    assert out["vars"]["mc"]["log"][0]["event"] == "ingest"
    before = len(ctx.submitted)
    assert mc._drain_requests() == 1
    assert len(ctx.submitted) == before + 1


def test_ingest_refuses_garbage(mc, ctx):
    n_log = len(mc.action_mc_log_tail.__doc__ or "")
    mc.on_ingest(ctx, {"json": [1, 2], "ip": "x"})          # not a dict
    mc.on_ingest(ctx, {"json": {"action": "panic"}, "ip": "x"})  # unknown
    mc.on_ingest(ctx, {"json": {"action": "run"}, "ip": "x"})    # no mission
    out = {"vars": {}}
    ok, d = mc.action_mc_log_tail({"limit": "10", "event":
                                   "ingest-refused"}, out)
    assert ok and len(out["vars"]["mc"]["log"]) == 3
    assert ctx.submitted == []
    # the queue itself stays empty
    assert mc._drain_requests() == 0


def test_ingest_fleet_and_ping(mc, ctx):
    mc.on_ingest(ctx, {"json": {"action": "ping"}, "ip": "x"})
    mc.on_ingest(ctx, {"json": {"action": "fleet", "op": "stop"},
                       "ip": "x"})
    assert mc._drain_requests() == 1
    assert ctx.kill_switch is True


# ------------------------------------------------------- preflight etc
def test_mission_test_preflight(mc, ctx, grounded):
    _add(mc, ctx)
    out = {"vars": {}}
    ok, d = mc.action_mc_mission_test({"mission": "ai-news"}, out)
    assert ok and "preflight" in d
    test = out["vars"]["mc"]["test"]
    assert test["material_chars"] > 0
    assert test["tree"]["op"] == "THEN"
    assert test["scheduler"] is False


def test_mission_test_refuses_relay(mc, ctx, grounded):
    _add(mc, ctx, name="cargo-run", kind="relay", source_url="",
         relay_source="cats-line", topic_id="")
    ok, d = mc.action_mc_mission_test({"mission": "cargo-run"}, {})
    assert not ok and "relay_scan" in d


def test_task_status_action(mc, ctx):
    ok, d = mc.action_mc_task_status({"task": "101"}, {})
    assert ok and "task #101" in d
    ok2, d2 = mc.action_mc_task_status({"task": "abc"}, {})
    assert not ok2 and "numeric" in d2


def test_digest_counts_launches(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_mission_run({"mission": "ai-news"}, {})
    out = {"vars": {}}
    ok, d = mc.action_mc_digest({"window": "today"}, out)
    assert ok
    digest = out["vars"]["mc"]["digest"]
    assert digest["launches"] == 1
    assert digest["per_mission"]["ai-news"]["ok"] == 1
    assert "ai-news" in out["vars"]["mc"]["text"]


def test_log_tail_filters_by_event(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_mission_set({"op": "pause", "mission": "ai-news"}, {})
    out = {"vars": {}}
    ok, d = mc.action_mc_log_tail({"limit": "10", "event": "paused"}, out)
    assert ok and len(out["vars"]["mc"]["log"]) == 1


def test_export_import_round_trip(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_crew({"op": "add", "agent_name": "Scout", "notes": "r"}, {})
    out = {"vars": {}}
    ok, d = mc.action_mc_export({}, out)
    assert ok
    blob = json.dumps(out["vars"]["mc"]["export"])
    # wipe the deck, then restore
    ctx._tmp2 = None
    with closing(sqlite3.connect(str(ctx.data_path(
            "mission-control.db")))) as con, con:
        con.execute("DELETE FROM missions")
        con.execute("DELETE FROM crew")
    ok2, d2 = mc.action_mc_import({"json": blob}, out)
    assert ok2 and "1 mission(s)" in d2 and "1 crew member(s)" in d2
    assert mc._get_mission("ai-news")["status"] == "paused"  # import pauses
    ok3, d3 = mc.action_mc_import({"json": "{oops"}, out)
    assert not ok3 and "not valid JSON" in d3
    ok4, d4 = mc.action_mc_import({"json": '{"format": "other/1"}'}, out)
    assert not ok4 and "mission-control-deck/1" in d4


def test_import_refuses_path_trick(mc, ctx):
    ok, d = mc.action_mc_import({"file": "../etc/passwd"}, {})
    assert not ok and "jail" in d or "file=" in d


# ------------------------------------------------- status and report
def test_status_counts(mc, ctx, grounded):
    _add(mc, ctx)
    out = {"vars": {}}
    ok, d = mc.action_mc_status({}, out)
    assert ok
    state = out["vars"]["mc"]
    assert state["missions_armed"] == 1
    assert state["scheduler"] is False
    assert state["kill_switch"] is False  # fake ctx answers state
    assert state["deck"] == "OFF"


def test_report_lists_launches(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_mission_run({"mission": "ai-news"}, {})
    out = {"vars": {}}
    ok, d = mc.action_mc_mission_report({"limit": "5"}, out)
    assert ok
    assert "ai-news" in out["vars"]["mc"]["text"]
    entry = out["vars"]["mc"]["report"][0]
    assert entry["agent_name"] == "Scout"  # v2 records the agent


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
    for i in range(900):
        mc._journal({"ts": str(i), "event": "test"})
    path = ctx.data_path(mc.JOURNAL_FILE)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == mc.JOURNAL_MAX_LINES
    assert json.loads(lines[-1])["ts"] == "899"


def test_events_emitted(mc, ctx, grounded):
    _add(mc, ctx)
    mc.action_mc_mission_run({"mission": "ai-news"}, {})
    names = [e for e, _ in ctx.events]
    assert "custom.mc.mission" in names and "custom.mc.launch" in names
    mc.action_mc_fleet({"op": "stop"}, {})
    assert "custom.mc.fleet" in [e for e, _ in ctx.events]


def test_clean_html(mc):
    raw = "<div><script>evil()</script><p>Hello<br>world</p><!--c--></div>"
    out = mc._clean_html(raw)
    assert "evil" not in out and "Hello" in out and "world" in out


def test_normalize_tg_url(mc):
    assert mc._normalize_tg_url("t.me/cats")[0] == "https://t.me/s/cats"
    assert mc._normalize_tg_url("https://t.me/s/cats")[0] == \
        "https://t.me/s/cats"
    assert mc._normalize_tg_url("https://example.com/cats")[1]
    assert mc._normalize_tg_url("t.me/ab")[1]
