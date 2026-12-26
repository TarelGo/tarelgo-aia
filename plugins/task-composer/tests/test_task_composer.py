"""Offline tests for task-composer v3 — fake kernel context, no network.

Covers: the composer prompt contract, the SKILL catalog (bundled + admin
overrides), the mirror validation of the frozen tree contract, the HITL
house rule, the execute-on-approve gate (pending / executed / rejected /
expired), the journal (no params), the event bus, agent resolution,
compose_status — and the v3 PLANNING BOARD: the delta-op contract
(card.add/card.move/card.rename/card.delete/steps.set/board.*), the
auto-mirror (validate -> Draft, submit -> Queued, gate verdicts ->
Running/Draft), and the board.py sidecar HTTP surface (static page,
ETag/304, CAS 409, token guard).
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

# The plan fixtures live here (not in conftest) on purpose: when the whole
# pack is tested from its root, an explicit `from conftest import ...`
# resolves to whichever plugin's conftest pytest imported first.
GOOD_PLAN = {
    "op": "THEN",
    "items": [
        {"act": "page_check", "params": {"url": "https://example.com/pricing"}},
        {"act": "generate_text", "params": {"prompt": "summarize {read_text}"}},
        {"act": "notify_send", "params": {"channel": "telegram",
                                          "message": "{text}"}},
    ],
}

SIDE_EFFECT_PLAN = {
    "op": "THEN",
    "items": [
        {"act": "generate_text", "params": {"prompt": "draft"}},
        {"act": "wait_approval", "params": {"prompt": "post?", "via": "telegram"}},
        {"act": "tg_post", "params": {"text": "{text}"}},
    ],
}

SIDE_EFFECT_NO_HITL = {
    "op": "THEN",
    "items": [
        {"act": "generate_text", "params": {"prompt": "draft"}},
        {"act": "tg_post", "params": {"text": "{text}"}},
    ],
}


# ------------------------------------------------------------ compose_guide
def test_guide_renders_versioned_prompt(composer, ctx):
    ok, detail = composer.action_compose_guide(
        {"goal": "watch the competitor price"}, {})
    assert ok
    assert "2026-12.2" in detail
    assert "composer_prompt" in detail


def test_guide_puts_prompt_into_run_ctx(composer, ctx):
    run_ctx = {}
    ok, detail = composer.action_compose_guide(
        {"goal": "watch the competitor price"}, run_ctx)
    assert ok
    prompt = run_ctx["composer_prompt"]
    assert run_ctx["composer_prompt_version"] == "2026-12.2"
    assert "OUTPUT CONTRACT" in prompt
    assert "watch the competitor price" in prompt
    assert "SKILL CATALOG" in prompt          # v2: the catalog is in
    assert "post-to-discourse" in prompt      # a real bundled skill line
    assert "GOAL:" in prompt


def test_guide_injects_skill_template(composer, ctx):
    run_ctx = {}
    ok, detail = composer.action_compose_guide(
        {"goal": "monitor prices", "skill": "watch-page-changes"}, run_ctx)
    assert ok
    assert "PLAN TEMPLATE (skill: watch-page-changes)" in run_ctx["composer_prompt"]
    assert "page_check" in run_ctx["composer_prompt"]
    assert run_ctx["facts"]["composer_skill_template"] == "watch-page-changes"


def test_guide_unknown_skill_refuses_with_hint(composer, ctx):
    ok, detail = composer.action_compose_guide(
        {"goal": "x", "skill": "no-such-skill"}, {})
    assert not ok
    assert "unknown skill 'no-such-skill'" in detail


def test_guide_without_ctx_refuses(composer):
    ok, detail = composer.action_compose_guide({"goal": "x"}, {})
    assert not ok
    assert "not initialized" in detail


def test_prompt_clips_goal(composer, ctx):
    run_ctx = {}
    composer.action_compose_guide({"goal": "a very long goal " * 500}, run_ctx)
    assert len(run_ctx["composer_prompt"]) <= 9000


# ------------------------------------------------------------ compose_skills
def test_skills_lists_catalog(composer, ctx):
    run_ctx = {}
    ok, detail = composer.action_compose_skills({}, run_ctx)
    assert ok
    lines = run_ctx["composer_skills"].splitlines()
    assert len(lines) == 47
    assert run_ctx["facts"]["composer_skills_count"] == 47
    assert any(l.startswith("- post-to-discourse — ") for l in lines)


def test_skills_filter_and_category(composer, ctx):
    run_ctx = {}
    ok, detail = composer.action_compose_skills({"filter": "solana"}, run_ctx)
    assert ok
    for line in run_ctx["composer_skills"].splitlines():
        assert "solana" in line.lower()
    ok, detail = composer.action_compose_skills({"category": "meta"}, run_ctx)
    assert ok
    assert run_ctx["composer_skills"] == ("- plan-task-with-template-composer — "
        "Turn a task in words into a Trail — the composer's meta skill.")


def test_skills_admin_dir_wins_over_bundled(composer, ctx):
    skills_dir = ctx.data_path("skills/my-own-skill")
    import os
    os.makedirs(skills_dir, exist_ok=True)
    with open(os.path.join(skills_dir, "SKILL.md"), "w",
              encoding="utf-8") as fh:
        fh.write("---\nname: my-own-skill\ndescription: My own skill.\n"
                 "category: content\n---\n\n# my-own-skill\n\nBody.")
    run_ctx = {}
    composer.action_compose_skills({}, run_ctx)
    assert "my-own-skill" in run_ctx["composer_skills"]
    assert run_ctx["facts"]["composer_skills_count"] == 48


def test_skills_disabled_refuses(composer, ctx):
    ctx.set("skills_enabled", "false")
    ok, detail = composer.action_compose_skills({}, {})
    assert not ok
    assert "disabled" in detail


def test_skills_rejects_bad_name(composer, ctx):
    import os
    skills_dir = ctx.data_path("skills/Bad_Name")
    os.makedirs(skills_dir, exist_ok=True)
    with open(os.path.join(skills_dir, "SKILL.md"), "w",
              encoding="utf-8") as fh:
        fh.write("---\nname: Bad_Name\ndescription: x\n---\n\nbody")
    run_ctx = {}
    composer.action_compose_skills({}, run_ctx)
    assert "Bad_Name" not in run_ctx["composer_skills"]


# --------------------------------------------------------- compose_validate
def _validate(composer, ctx, plan, run_ctx=None, params_goal=None):
    params = {"plan": json.dumps(plan)}
    if params_goal:
        params["goal"] = params_goal
    run_ctx = run_ctx if run_ctx is not None else {}
    return composer.action_compose_validate(params, run_ctx)


def test_validate_good_readonly_plan(composer, ctx):
    run_ctx = {}
    ok, detail = _validate(composer, ctx, GOOD_PLAN, run_ctx)
    assert ok, detail
    assert "3 step(s)" in detail
    assert "read-only plan" in detail
    assert run_ctx["composer_tree"] == GOOD_PLAN
    assert run_ctx["facts"]["composer_steps"] == 3


def test_validate_reads_llm_output_with_fences_and_prose(composer, ctx):
    draft = ("Here is the plan:\n```json\n" + json.dumps(GOOD_PLAN, ensure_ascii=False)
             + "\n```\nFix it if needed.")
    run_ctx = {"llm_output": draft}
    ok, detail = composer.action_compose_validate({}, run_ctx)
    assert ok, detail
    assert run_ctx["composer_tree"] == GOOD_PLAN


def test_validate_emits_plan_validated(composer, ctx):
    _validate(composer, ctx, GOOD_PLAN)
    assert ctx.emitted("custom.tarelgo.composer.plan_validated")


def test_validate_refuses_guard_with_executor(composer, ctx):
    plan = {"op": "NOT", "items": [
        {"act": "notify_send", "params": {}}]}
    ok, detail = _validate(composer, ctx, plan)
    assert not ok
    assert "conditions only" in detail


def test_validate_refuses_unknown_condition_and_op(composer, ctx):
    ok, detail = _validate(composer, ctx, {"cond": "raining_today"})
    assert not ok and "unknown condition" in detail
    ok, detail = _validate(composer, ctx, {"op": "XNOR", "items": [{"cond": "always_true"}]})
    assert not ok and "unknown operator" in detail


def test_validate_refuses_depth_and_step_caps(composer, ctx):
    deep = {"op": "THEN", "items": [
        {"op": "OR", "items": [
            {"op": "AND", "items": [
                {"op": "OR", "items": [
                    {"cond": "always_true"},
                    {"act": "notify_admin", "params": {"message": "x"}}]}]}]},
        {"act": "notify_admin", "params": {"message": "y"}}]}
    ok, detail = _validate(composer, ctx, deep)
    assert not ok and "nesting exceeds" in detail
    ctx.set("max_depth", "5")
    ok, detail = _validate(composer, ctx, deep)
    assert ok, detail

    many = {"op": "THEN", "items": [
        {"act": "notify_admin", "params": {"message": "x"}} for _ in range(13)]}
    ok, detail = _validate(composer, ctx, many)
    assert not ok and "too many executor actions" in detail


def test_validate_hitl_house_rule(composer, ctx):
    ok, detail = _validate(composer, ctx, SIDE_EFFECT_NO_HITL)
    assert not ok
    assert "side-effect action(s)" in detail
    assert "NO wait_approval" in detail
    assert ctx.emitted("custom.tarelgo.composer.plan_refused")

    # warn mode accepts and flags
    ctx.set("require_hitl", "warn")
    run_ctx = {}
    ok, detail = _validate(composer, ctx, SIDE_EFFECT_NO_HITL, run_ctx)
    assert ok
    assert "WARN" in detail
    assert run_ctx["facts"]["composer_hitl"] is False


def test_validate_no_plan_found(composer, ctx):
    ok, detail = composer.action_compose_validate({}, {})
    assert not ok
    assert "no plan found" in detail


def test_validate_broken_json(composer, ctx):
    ok, detail = composer.action_compose_validate(
        {"plan": "a plan with no json at all"}, {})
    assert not ok
    assert "no JSON object" in detail


# ---------------------------------------------------------- compose_submit
def _submit(composer, ctx, plan, params=None, run_ctx=None):
    run_ctx = run_ctx if run_ctx is not None else {}
    return composer.action_compose_submit(
        dict({"plan": json.dumps(plan)}, **(params or {})), run_ctx)


def test_submit_readonly_direct_with_brand_prefix(composer, ctx):
    ok, detail = _submit(composer, ctx, GOOD_PLAN, {"agent": "Hunter-01"})
    assert ok, detail
    assert len(ctx.submitted) == 1
    assert ctx.submitted[0]["agent_id"] == 2
    assert ctx.submitted[0]["name"].startswith("tarelgo: ")
    assert ctx.emitted("custom.tarelgo.composer.task_submitted")
    line = ctx.journal_lines()[0]
    assert line["sig"] == "tarelgo:composer:v3"
    assert line["agent"] == "Hunter-01"
    assert line["via"] == "direct"
    assert "tree" not in line          # the v1 rule: params never journaled


def test_submit_resolves_default_agent_order(composer, ctx):
    _submit(composer, ctx, GOOD_PLAN)                    # first active aia
    assert ctx.submitted[0]["agent_id"] == 1
    ctx.set("default_agent", "Hunter-01")
    _submit(composer, ctx, GOOD_PLAN)
    assert ctx.submitted[1]["agent_id"] == 2


def test_submit_refuses_unknown_and_inactive_agent(composer, ctx):
    ok, detail = _submit(composer, ctx, GOOD_PLAN, {"agent": "Nobody"})
    assert not ok and "no agent named" in detail
    ok, detail = _submit(composer, ctx, GOOD_PLAN, {"agent": "Ghost"})
    assert not ok and "paused" in detail


def test_submit_kernel_refusal_emits_event(composer, ctx):
    ctx._tasks_ok = False
    ok, detail = _submit(composer, ctx, GOOD_PLAN)
    assert not ok
    assert "cap reached" in detail
    assert ctx.emitted("custom.tarelgo.composer.task_refused")


def test_submit_refuses_side_effects_without_hitl(composer, ctx):
    ok, detail = _submit(composer, ctx, SIDE_EFFECT_NO_HITL)
    assert not ok
    assert "side effects without wait_approval" in detail


# ------------------------------------------------------------------- gate
def test_submit_gate_auto_pends_and_executes(composer, ctx):
    ctx.set("require_hitl", "warn")            # let it past the house rule
    run_ctx = {}
    ok, detail = _submit(composer, ctx, SIDE_EFFECT_NO_HITL,
                         {"agent": "Hunter-01"}, run_ctx)
    assert ok
    assert "plan gated" in detail
    assert "tarelgo-composer-hitl" in detail
    assert len(ctx.requests) == 1
    assert ctx.requests[0]["prompt"].startswith("tarelgo:composer:v3")
    assert ctx.submitted == []                 # nothing went through yet
    assert ctx.emitted("custom.tarelgo.composer.gate_pending")
    assert len(ctx.gates_file()["gates"]) == 1

    ctx.verdict(ctx.requests[0]["id"], "approved")
    composer._gate_cycle()
    assert len(ctx.submitted) == 1
    assert ctx.submitted[0]["name"].startswith("tarelgo: ")
    assert ctx.emitted("custom.tarelgo.composer.gate_executed")
    assert ctx.emitted("custom.tarelgo.composer.task_submitted")
    assert ctx.gates_file()["gates"] == []     # store cleaned
    line = ctx.journal_lines()[0]
    assert line["via"] == "gate"


def test_submit_gate_rejected(composer, ctx):
    ctx.set("require_hitl", "warn")
    _submit(composer, ctx, SIDE_EFFECT_NO_HITL, {"agent": "Hunter-01"})
    ctx.verdict(ctx.requests[0]["id"], "rejected")
    composer._gate_cycle()
    assert ctx.submitted == []
    assert ctx.emitted("custom.tarelgo.composer.gate_rejected")
    assert ctx.gates_file()["gates"] == []
    assert any(a["event"] == "gate.rejected" for a in ctx.audit_lines())


def test_submit_gate_expired_is_reject(composer, ctx):
    ctx.set("require_hitl", "warn")
    _submit(composer, ctx, SIDE_EFFECT_NO_HITL, {"agent": "Hunter-01"})
    # TTL passed long ago (expires_at + grace in the past)
    gates = ctx.gates_file()["gates"]
    gates[0]["expires_at"] = time.time() - 3 * 3600
    import json as _json
    from pathlib import Path as _P
    _P(ctx.data_path("gates.json")).write_text(
        _json.dumps({"gates": gates}), encoding="utf-8")
    composer._gate_cycle()
    assert ctx.submitted == []
    rejected = ctx.emitted("custom.tarelgo.composer.gate_rejected")
    assert rejected and "REJECT" in rejected[0]["reason"]


def test_submit_gate_missing_approval_is_reject(composer, ctx):
    ctx.set("require_hitl", "warn")
    _submit(composer, ctx, SIDE_EFFECT_NO_HITL, {"agent": "Hunter-01"})
    ctx.verdict(ctx.requests[0]["id"], "missing")
    composer._gate_cycle()
    assert ctx.submitted == []
    assert ctx.emitted("custom.tarelgo.composer.gate_rejected")


def test_submit_gate_forced_by_params(composer, ctx):
    ok, detail = _submit(composer, ctx, GOOD_PLAN, {"gate": "true"})
    assert ok and "plan gated" in detail
    assert ctx.submitted == []


def test_submit_gate_config_true_gates_everything(composer, ctx):
    ctx.set("submit_gate", "true")
    ok, detail = _submit(composer, ctx, GOOD_PLAN)
    assert ok and "plan gated" in detail


def test_submit_gate_off_submits_side_effects_without_hitl(composer, ctx):
    ctx.set("require_hitl", "warn")
    ctx.set("submit_gate", "false")
    ok, detail = _submit(composer, ctx, SIDE_EFFECT_NO_HITL)
    assert ok
    assert len(ctx.submitted) == 1
    assert ctx.journal_lines()[0]["via"] == "direct"


# ----------------------------------------------------------- compose_status
def test_status_formats_runs(composer, ctx):
    _submit(composer, ctx, GOOD_PLAN)
    task_id = 500 + len(ctx.submitted)
    run_ctx = {}
    ok, detail = composer.action_compose_status(
        {"task": str(task_id)}, run_ctx)
    assert ok
    assert f"task #{task_id}" in detail
    assert "failed" in detail
    assert "watchdog" in detail
    assert "composer_task_runs" in run_ctx


def test_status_empty_and_bad_input(composer, ctx):
    ok, detail = composer.action_compose_status({"task": "999"}, {})
    assert ok and "no runs yet" in detail
    ok, detail = composer.action_compose_status({}, {})
    assert not ok and "params.task" in detail


# ------------------------------------------------------------ thread + misc
def test_gate_thread_lifecycle(composer, ctx):
    assert composer.TARELGO.thread is not None
    assert composer.TARELGO.thread.is_alive()
    assert composer.TARELGO.thread.name == "tarelgo-composer-hitl"
    thread = composer.TARELGO.thread
    composer.on_unload(ctx)
    assert composer.TARELGO.thread is None
    assert not thread.is_alive()


def test_on_load_logs_bundled_skills(composer, ctx):
    levels = [lvl for (lvl, _) in ctx.logs if lvl == "info"]
    assert levels
    assert any("47 bundled skill" in msg for (_, msg) in ctx.logs)


def test_tarelgo_brand_constants(composer):
    assert composer.TARELGO.event_ns == "custom.tarelgo.composer"
    assert composer.TARELGO.log_tag == "[tarelgo:task-composer]"
    assert composer.TARELGO_COMPOSER_SIGNATURE == "tarelgo:composer:v3"
    assert composer.PLUGIN_VERSION == "3.0.0"


def test_actions_never_raise_without_ctx(composer):
    for fn in (composer.action_compose_guide, composer.action_compose_skills,
               composer.action_compose_validate,
               composer.action_compose_submit,
               composer.action_compose_status,
               composer.action_compose_board):
        ok, detail = fn({}, {})
        assert not ok


# ====================================================== v3 planning board ==
REORDER_PLAN = {
    "op": "THEN",
    "items": [
        {"act": "page_check", "params": {"url": "https://example.com"}},
        {"act": "generate_text", "params": {"prompt": "summarize"}},
        {"act": "tg_post", "params": {"text": "{text}"}},
    ],
}
NESTED_PLAN = {
    "op": "OR",
    "items": [
        {"act": "page_check", "params": {}},
        {"act": "notify_admin", "params": {"message": "x"}},
    ],
}


def _cards(composer):
    state, _err = composer._board_load()
    return state["cards"]


# --------------------------------------------------- the delta-op contract
def test_board_add_card_with_plan_derives_steps(composer, ctx):
    ok, detail, state = composer.board_apply("card.add", {
        "title": "watch competitor price",
        "goal": "watch the competitor price",
        "plan": json.dumps(REORDER_PLAN)})
    assert ok, detail
    assert "added to draft" in detail
    card = state["cards"][0]
    assert card["lane"] == "draft"
    assert [s["act"] for s in card["steps"]] == \
        ["page_check", "generate_text", "tg_post"]
    assert card["plan"] == REORDER_PLAN
    assert state["rev"] == 1


def test_board_add_card_validates_plan(composer, ctx):
    ok, detail, _state = composer.board_apply("card.add", {
        "title": "bad plan", "plan": '{"op":"THEN","items":[{"act":"BAD NAME!"}]}'})
    assert not ok
    assert "plan refused" in detail
    ok, detail, _state = composer.board_apply("card.add", {})
    assert not ok and "needs params.title" in detail


def test_board_steps_set_reorders_then_items(composer, ctx):
    _ok, _d, state = composer.board_apply(
        "card.add", {"title": "reorder me", "plan": json.dumps(REORDER_PLAN)})
    card = state["cards"][0]
    ok, detail, state = composer.board_apply("steps.set", {
        "card": card["id"], "steps": ["s3", "s1", "s2"]})
    assert ok, detail
    plan = state["cards"][0]["plan"]
    assert [it["act"] for it in plan["items"]] == \
        ["tg_post", "page_check", "generate_text"]
    # step ids are regenerated in the new order, risk flags survive
    steps = state["cards"][0]["steps"]
    assert [s["id"] for s in steps] == ["s1", "s2", "s3"]
    assert [s["act"] for s in steps] == \
        ["tg_post", "page_check", "generate_text"]
    assert steps[0]["risk"] and not steps[1]["risk"]


def test_board_steps_set_rejects_bad_permutations(composer, ctx):
    _ok, _d, state = composer.board_apply(
        "card.add", {"title": "perm", "plan": json.dumps(REORDER_PLAN)})
    card = state["cards"][0]
    for bad in (["s1", "s2"], ["s1", "s2", "s2"], ["x1", "s2", "s3"],
                ["s3", "s1", "s1"]):
        ok, detail, _s = composer.board_apply(
            "steps.set", {"card": card["id"], "steps": bad})
        assert not ok, bad


def test_board_steps_set_refuses_nested_plan(composer, ctx):
    _ok, _d, state = composer.board_apply(
        "card.add", {"title": "nested", "plan": json.dumps(NESTED_PLAN)})
    card = state["cards"][0]
    ok, detail, _s = composer.board_apply(
        "steps.set", {"card": card["id"], "steps": ["s2", "s1"]})
    assert not ok
    assert "THEN-sequences are reorderable" in detail


def test_board_move_rename_delete_clear_reset(composer, ctx):
    _ok, _d, state = composer.board_apply(
        "card.add", {"title": "a", "plan": json.dumps(REORDER_PLAN)})
    card = state["cards"][0]
    ok, detail, state = composer.board_apply(
        "card.move", {"card": card["id"], "lane": "queued", "index": 0})
    assert ok and "-> queued" in detail
    assert state["cards"][0]["lane"] == "queued"
    ok, detail, state = composer.board_apply(
        "card.rename", {"card": card["id"], "title": "renamed plan"})
    assert ok and state["cards"][0]["title"] == "renamed plan"
    ok, detail, state = composer.board_apply(
        "card.delete", {"card": card["id"]})
    assert ok and state["cards"] == []
    for op, params in (("card.move", {"card": "c-ghost", "lane": "done"}),
                       ("card.rename", {"card": "c-ghost", "title": "x"}),
                       ("card.delete", {"card": "c-ghost"}),
                       ("steps.set", {"card": "c-ghost", "steps": []}),
                       ("no.such.op", {})):
        ok, detail, _s = composer.board_apply(op, params)
        assert not ok
        assert "no card" in detail or "unknown op" in detail


def test_board_move_reorders_within_lane(composer, ctx):
    state = None
    for title in ("one", "two", "three"):
        _ok, _d, state = composer.board_apply("card.add", {"title": title})
    ok, _d, state = composer.board_apply(
        "card.move", {"card": state["cards"][2]["id"], "lane": "draft",
                      "index": 0})
    assert ok
    assert [c["title"] for c in state["cards"]] == ["three", "one", "two"]
    assert [c["order"] for c in state["cards"]] == [0, 1, 2]


def test_board_clear_done_and_full_guard(composer, ctx):
    _ok, _d, state = composer.board_apply("card.add", {"title": "x"})
    card = state["cards"][0]
    composer.board_apply("card.move", {"card": card["id"], "lane": "done"})
    ok, detail, state = composer.board_apply("board.clear_done", {})
    assert ok and "1 done card(s) cleared" in detail
    assert state["cards"] == []
    for i in range(composer.BOARD_CARDS_MAX):
        composer.board_apply("card.add", {"title": f"card {i}"})
    ok, detail, _s = composer.board_apply("card.add", {"title": "over the top"})
    assert not ok and "board is full" in detail
    composer.board_apply("board.reset", {})
    state, _err = composer._board_load()
    assert state["cards"] == []


def test_board_lane_validation(composer, ctx):
    ok, detail, _s = composer.board_apply(
        "card.add", {"title": "x", "lane": "running"})
    assert not ok and "draft or queued" in detail
    _ok, _d, state = composer.board_apply("card.add", {"title": "x"})
    ok, detail, _s = composer.board_apply(
        "card.move", {"card": state["cards"][0]["id"], "lane": "heaven"})
    assert not ok and "lane must be one of" in detail


def test_compose_board_action_surface(composer, ctx):
    run_ctx = {}
    ok, detail = composer.action_compose_board({}, run_ctx)
    assert ok and detail.startswith("board rev 0")
    assert "draft 0" in detail
    assert run_ctx["facts"]["composer_board_rev"] == 0
    ok, detail = composer.action_compose_board(
        {"op": "card.add", "title": "from the Trail",
         "plan": json.dumps(REORDER_PLAN)}, run_ctx)
    assert ok and "board card.add" in detail
    assert run_ctx["facts"]["composer_board_rev"] == 1
    assert len(json.loads(run_ctx["composer_board"])["cards"]) == 1
    ok, detail = composer.action_compose_board({"op": "no.such.op"}, {})
    assert not ok and "refused" in detail
    ctx.set("board_enabled", "false")
    ok, detail = composer.action_compose_board({}, {})
    assert not ok and "board_enabled=false" in detail


# -------------------------------------------------------------- auto-mirror
def test_validate_upserts_draft_card(composer, ctx):
    ok, detail = _validate(composer, ctx, GOOD_PLAN,
                           params_goal="watch the competitor price")
    assert ok
    cards = _cards(composer)
    assert len(cards) == 1
    assert cards[0]["lane"] == "draft"
    assert cards[0]["title"] == "tarelgo: watch the competitor price"
    assert cards[0]["steps"][0]["act"] == "page_check"
    # a second validate of the SAME plan refreshes the card, not duplicates
    _validate(composer, ctx, GOOD_PLAN,
              params_goal="watch the competitor price")
    assert len(_cards(composer)) == 1


def test_submit_moves_card_to_queued_direct(composer, ctx):
    _validate(composer, ctx, GOOD_PLAN,
              params_goal="watch the competitor price")
    ok, detail = composer.action_compose_submit(
        {"plan": json.dumps(GOOD_PLAN),
         "goal": "watch the competitor price", "agent": "Hunter-01"}, {})
    assert ok, detail
    card = _cards(composer)[0]
    assert card["lane"] == "queued"
    assert card["gated"] is False
    assert card["task_id"] == 501          # parsed from the kernel reply
    assert card["agent"] == "Hunter-01"


def test_submit_gate_moves_card_and_verdicts_follow(composer, ctx):
    ctx.set("require_hitl", "warn")
    ok, detail = composer.action_compose_submit(
        {"plan": json.dumps(SIDE_EFFECT_NO_HITL), "agent": "Hunter-01"}, {})
    assert ok and "plan gated" in detail
    card = _cards(composer)[0]
    assert card["lane"] == "queued" and card["gated"] is True
    assert card["approval_id"] == ctx.requests[0]["id"]
    # approve -> Running
    ctx.verdict(ctx.requests[0]["id"], "approved")
    composer._gate_cycle()
    card = _cards(composer)[0]
    assert card["lane"] == "running"
    # a rejected gate drops the card back to Draft with the badge
    ok, _detail = composer.action_compose_submit(
        {"plan": json.dumps(SIDE_EFFECT_NO_HITL), "agent": "Hunter-01"}, {})
    assert ok
    approval_id = ctx.requests[1]["id"]
    ctx.verdict(approval_id, "rejected")
    composer._gate_cycle()
    card = _cards(composer)[0]
    assert card["lane"] == "draft" and card["rejected"] is True
    assert card["gated"] is False


def test_board_mirror_respects_config_switches(composer, ctx):
    ctx.set("board_auto_draft", "false")
    _validate(composer, ctx, GOOD_PLAN, params_goal="goal one")
    assert _cards(composer) == []
    ctx.set("board_auto_draft", "true")
    ctx.set("board_enabled", "false")
    _validate(composer, ctx, GOOD_PLAN, params_goal="goal two")
    assert _cards(composer) == []
    ok, detail = composer.action_compose_board({}, {})
    assert not ok


def test_board_mirror_never_breaks_composition(composer, ctx):
    # a hostile data dir must not fail the action
    os.environ["TARELGO_BOARD_DATA_DIR"] = "/proc/definitely/not/writable"
    try:
        ok, detail = _validate(composer, ctx, GOOD_PLAN,
                               params_goal="goal three")
        assert ok, detail
    finally:
        os.environ.pop("TARELGO_BOARD_DATA_DIR", None)


# --------------------------------------------------- board.py HTTP sidecar
@pytest.fixture()
def board_server(composer, ctx):
    """The REAL sidecar handler on an ephemeral port, wired to the fake ctx."""
    import importlib.util as _iu
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = _iu.spec_from_file_location(
        f"tarelgo_board_{id(ctx)}", os.path.join(here, "board.py"))
    mod = _iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._PLUGIN = composer
    mod._OPTS["token"] = ""
    os.environ["TARELGO_BOARD_DATA_DIR"] = str(ctx._tmp)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    os.environ.pop("TARELGO_BOARD_DATA_DIR", None)


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _post(url, payload, headers=None):
    body = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_board_page_served_and_cached(board_server):
    code, headers, body = _get(board_server + "/")
    assert code == 200
    assert b"tarelgo:composer:v3" in body
    assert b"pointerdown" in body and b"/api/op" in body
    assert headers["Cache-Control"].startswith("public")
    etag = headers["ETag"]
    code, _h, raw = _get(board_server + "/", {"If-None-Match": etag})
    assert code == 304 and raw == b""
    code, _h, _b = _get(board_server + "/api/health")
    assert code == 200


def test_board_state_endpoints(board_server):
    code, headers, body = _get(board_server + "/api/state")
    assert code == 200
    doc = json.loads(body)
    assert doc["rev"] == 0 and doc["cards"] == []
    etag = headers["ETag"]
    assert etag == '"tarelgo-board-r0"'
    code, _h, raw = _get(board_server + "/api/state",
                         {"If-None-Match": etag})
    assert code == 304 and raw == b""
    # a delta op bumps the revision; the old etag no longer matches
    code, _h, body = _post(board_server + "/api/op",
                           {"op": "card.add", "title": "from HTTP",
                            "rev": 0})
    assert code == 200
    doc = json.loads(body)
    assert doc["rev"] == 1 and doc["state"]["cards"][0]["title"] == "from HTTP"
    code, _h, raw = _get(board_server + "/api/state",
                         {"If-None-Match": '"tarelgo-board-r0"'})
    assert code == 200          # changed — a full body, not a 304


def test_board_op_cas_and_refusals(composer, board_server):
    composer.board_apply("card.add", {"title": "seed"})
    state, _err = composer._board_load()
    rev = state["rev"]
    # stale revision -> 409 with the current document
    code, _h, body = _post(board_server + "/api/op",
                           {"op": "card.rename", "card": state["cards"][0]["id"],
                            "title": "stale", "rev": rev - 1})
    assert code == 409
    doc = json.loads(body)
    assert doc["rev"] == rev and doc["state"]["cards"][0]["title"] == "seed"
    # correct revision -> applied
    code, _h, body = _post(board_server + "/api/op",
                           {"op": "card.rename", "card": state["cards"][0]["id"],
                            "title": "fresh", "rev": rev})
    assert code == 200 and json.loads(body)["detail"].endswith("renamed")
    # refused op -> 422 with the reason
    code, _h, body = _post(board_server + "/api/op",
                           {"op": "card.add", "rev": rev + 1})
    assert code == 422 and "params.title" in json.loads(body)["error"]
    # unknown op -> 422
    code, _h, body = _post(board_server + "/api/op",
                           {"op": "wat", "rev": rev + 1})
    assert code == 422 and "unknown op" in json.loads(body)["error"]


def test_board_token_guard(composer, ctx):
    import importlib.util as _iu
    # rebuild the server with a token enforced
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = _iu.spec_from_file_location(
        f"tarelgo_board_token_{id(ctx)}", os.path.join(here, "board.py"))
    mod = _iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._PLUGIN = composer
    mod._OPTS["token"] = "s3cret"
    os.environ["TARELGO_BOARD_DATA_DIR"] = str(ctx._tmp)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        code, _h, _b = _get(url + "/api/state")
        assert code == 401
        code, _h, _b = _post(url + "/api/op", {"op": "board.reset", "rev": 0})
        assert code == 401
        code, _h, _b = _get(url + "/api/state",
                            {"X-Board-Token": "s3cret"})
        assert code == 200
        code, _h, _b = _get(url + "/api/state",
                            {"Authorization": "Bearer s3cret"})
        assert code == 200
        code, _h, _b = _post(url + "/api/op", {"op": "board.reset", "rev": 0},
                             {"Authorization": "Bearer s3cret"})
        assert code == 200
        # the page itself is served without a token (the page asks for it)
        code, _h, _b = _get(url + "/")
        assert code == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        os.environ.pop("TARELGO_BOARD_DATA_DIR", None)


def test_board_longpoll_wakes_on_change(composer, board_server):
    import time as _t
    results = {}

    def poll():
        results["t0"] = _t.monotonic()
        code, _h, body = _get(board_server + "/api/state?rev=0&wait=8")
        results["code"] = code
        results["doc"] = json.loads(body) if code == 200 else None
        results["t1"] = _t.monotonic()

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    _t.sleep(0.4)
    composer.board_apply("card.add", {"title": "wake up"})
    thread.join(timeout=10)
    assert results["code"] == 200
    assert results["doc"]["rev"] == 1
    assert results["doc"]["cards"][0]["title"] == "wake up"
    assert results["t1"] - results["t0"] < 3.0   # woke early, did not wait 8 s


def test_board_ui_file_is_clean_and_selfcontained():
    ui = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "ui", "board.html")
    text = open(ui, encoding="utf-8").read()
    script = text.split("<script>")[1].split("</script>")[0]
    # relative API paths only — the page never hardcodes a host
    assert "http://" not in script and "https://" not in script
    assert "fetch(" in script and "/api/state" in script and "/api/op" in script
    import re as _re
    assert not _re.search(r"[\u0400-\u04FF]", text)
    # no CDN / no external assets — the page is fully self-contained
    assert "cdn" not in text and "unpkg" not in text and "jsdelivr" not in text
