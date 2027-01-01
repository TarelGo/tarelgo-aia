# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — task-composer plugin (Plugin API 1.3, free pack).

The PROMPT-PLUGIN: complex tasks from a fuzzy goal, in two halves that
need each other.

  The PROMPT half (`compose_guide`) emits the versioned house prompt —
  the composer contract. The LLM (AIA in a chat, an AIKI worker, a
  NEURO advisor) reads it together with the goal and drafts the plan as
  ONE JSON action tree. The prompt is data, not vibes: it ships inside
  the plugin, it is versioned, it is tested, and it can only be changed
  by a plugin release — exactly like a skill contract.

  The CODE half (`compose_validate`, `compose_submit`) never trusts the
  draft. Validation mirrors the frozen kernel contract (see
  aia/engine/tree.py): executor ops THEN/AND/OR/XOR, guard ops
  IF/NOT/NOR/NAND (guards take conditions and guards only, never
  executors), the eight kernel conditions, act/params shapes, the
  composer's depth and step caps. On top sits the house rule in code:
  a plan whose side-effect actions (_post, _send, _grant, ...) have no
  wait_approval node is refused (require_hitl=true, the default) —
  silence never approves, and neither does an unprompted plan.

  `compose_submit` resolves the target agent from the pride roster
  (params.agent > config default_agent > first active aia-breed agent),
  then calls ctx.tasks_submit — a REAL kernel task, a REAL run, with
  every kernel guard in force: the full tree validator, the daily
  submissions cap, the kill switch, HITL pauses inside the tree. The
  plugin adds the paperwork only: a one-line JSONL journal (who
  composed what, when, how many steps; never the parameters).

The intended chat loop (NEURO or AIA, see README):

    generate_text  (prompt = {composer_prompt} + the goal)
      -> compose_validate          (draft = {text})
      -> wait_approval             (the plan, human-readable)
      -> compose_submit            (approved plan -> a real task)

The plugin is stdlib-only, ships disabled, and refuses loudly when the
kernel lacks API 1.3 (tasks/pride) instead of misbehaving.
"""
import json
import re
import time

CTX = None

# The frozen kernel contract (aia/engine/tree.py, v0.2.0 — copied here so
# validation works BEFORE submission; the kernel stays the authority).
EXECUTORS = {"THEN", "AND", "OR", "XOR"}
GUARDS = {"IF", "NOT", "NOR", "NAND"}
CONDITIONS = {
    "always_true", "posted_today", "commented_today", "liked_today",
    "has_new_replies", "is_banned", "ran_already_today", "endpoint_ok",
}
ACT_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")

# Actions that touch the outside world (substring match on the act name).
SIDE_EFFECT_RE = re.compile(
    r"_post|_comment|_send|_publish|publish|_grant|_revoke|_issue|_create"
    r"|_delete|_wipe|_mint|_submit|_resolve|_restore|_import")

DEPTH_MIN, DEPTH_MAX = 1, 5
STEPS_MIN, STEPS_MAX = 1, 30
ERR_CAP = 5


def _p(params: dict, key: str) -> str:
    v = params.get(key, "")
    return str(v).strip() if v is not None else ""


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return min(max(int(float(_cfg(key) or default)), lo), hi)
    except (TypeError, ValueError):
        return default


def _cfg(key: str) -> str:
    try:
        return CTX.config(key) if CTX else ""
    except Exception:  # noqa: BLE001 — config must never crash an action
        return ""


# ------------------------------------------------------------- the prompt
COMPOSER_PROMPT_VERSION = "2026-12.1"
COMPOSER_PROMPT = """You are a task composer for TarelGo AIA, an orchestrator that runs
JSON "action trees". Your job: turn the GOAL below into ONE action tree
that a machine will execute and a human will review.

OUTPUT CONTRACT (strict):
- Answer with ONE JSON object and NOTHING else (no prose before/after,
  no markdown except an optional ```json fence around the object).
- Shape: {"op": "THEN", "items": [...]} where every item is one of:
    {"act": "<action_name>", "params": {...}}   executor — does something
    {"cond": "<condition>"}                     fact probe (true/false)
    {"op": "...", "items": [...]}               operator over children
- Operators: THEN (sequence; stops at the first failure), AND (all must
  succeed), OR (fallback chain — until the first success), XOR (one
  branch chosen at random), IF(condition, then, else?) branch, and the
  pure guards NOT/NOR/NAND over conditions only (never executors).
- Conditions available: always_true, posted_today, commented_today,
  liked_today, has_new_replies, is_banned, ran_already_today,
  endpoint_ok.
- Params are template-rendered before execution: {text} is the upstream
  draft (the LLM output of the previous step), {facts.name} a fact.

HOUSE RULES:
1. At most {max_steps} executor actions, operator nesting at most
   {max_depth} levels deep. Split ambitions into several tasks.
2. HUMAN APPROVAL BEFORE EVERY SIDE EFFECT: put
   {"act": "wait_approval", "params": {"prompt": "<what & why>",
    "timeout_hours": 24, "via": "telegram"}}
   immediately before any action that publishes, sends, grants, issues
   or deletes (names with _post/_comment/_send/_grant/...). Silence
   never approves an action — the run REJECTS when the TTL passes.
3. Draft first: where a platform supports drafts (status: "draft"),
   publish drafts; the human promotes them.
4. NO SECRETS in the tree — no keys, tokens, passwords. Reference
   admin-configured config/secrets; a tree is stored in plaintext.
5. Use OR for fallback chains ("local LLM first, cloud backup"),
   THEN for sequences, IF for day-gates (ran_already_today).
6. Use only actions that exist in this install (kernel actions and
   ENABLED plugin actions). When unsure of a platform action, compose
   notify_send + wait_approval and let the human decide the channel.
7. Failure path: a side-effect step gets an OR fallback or at least a
   wait_approval so a failure is seen, never silent.
8. The plan must be readable by a busy human: clear task name, small
   steps, honest params.

GOAL:
{goal}
"""


def _render_prompt(goal: str) -> str:
    return (COMPOSER_PROMPT
            .replace("{max_steps}", str(_cfg_int("max_steps", 12, STEPS_MIN, STEPS_MAX)))
            .replace("{max_depth}", str(_cfg_int("max_depth", 3, DEPTH_MIN, DEPTH_MAX)))
            .replace("{goal}", (goal or "(the caller will paste the goal)").strip()[:1500]))


# ---------------------------------------------------------- json handling
def _strip_fences(text: str) -> str:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    return m.group(1).strip() if m else text


def _extract_json(text: str):
    """Parse the FIRST balanced JSON object in `text` (string-aware)."""
    if not text:
        return None, "empty draft"
    body = _strip_fences(text)
    try:
        return json.loads(body), ""
    except ValueError:
        pass
    start = body.find("{")
    if start < 0:
        return None, "no JSON object found in the draft"
    depth, in_str, esc = 0, False, False
    for i in range(start, len(body)):
        ch = body[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(body[start:i + 1]), ""
                except ValueError as exc:
                    return None, f"the draft holds a broken JSON object: {exc}"
    return None, "the JSON object in the draft is never closed"


# ------------------------------------------------------------- validation
def _walk(node, depth: int, max_depth: int, errs: list, stats: dict):
    """Mirror of the kernel's _validate (plus step counting)."""
    if len(errs) >= ERR_CAP:
        return
    if not isinstance(node, dict):
        errs.append("every node must be a JSON object")
        return
    if "act" in node:
        stats["steps"] += 1
        if not isinstance(node["act"], str) or not ACT_RE.match(node["act"]):
            errs.append(f"bad action name: {str(node['act'])[:60]!r}")
        else:
            stats["acts"].append(node["act"])
            if SIDE_EFFECT_RE.search(node["act"]):
                stats["side_effects"] += 1
        if not isinstance(node.get("params", {}), dict):
            errs.append(f"params of '{str(node.get('act'))[:40]}' must be an object")
        return
    if "cond" in node:
        if node["cond"] not in CONDITIONS:
            errs.append(f"unknown condition: {str(node['cond'])[:60]!r} "
                        "(kernel list is frozen — see the composer prompt)")
        return
    op = node.get("op")
    if op not in EXECUTORS and op not in GUARDS:
        errs.append(f"unknown operator: {str(op)[:60]!r}")
        return
    depth += 1
    if depth > max_depth:
        errs.append(f"operator nesting exceeds {max_depth} levels "
                    "(raise the max_depth config, but keep it <= the kernel's "
                    "AIA_TREE_MAX_DEPTH)")
        return
    items = node.get("items")
    if not isinstance(items, list) or not items:
        errs.append(f"operator {op} requires a non-empty items list")
        return
    if op == "IF" and len(items) not in (2, 3):
        errs.append("IF requires [condition, then, else?]")
        return
    if op == "NOT" and len(items) != 1:
        errs.append("NOT requires exactly one item")
        return
    stats["depth"] = max(stats["depth"], depth)
    kinds = set()
    for item in items:
        if isinstance(item, dict):
            if "act" in item:
                kinds.add("act")
            elif "cond" in item:
                kinds.add("cond")
            else:
                kinds.add("op")
        _walk(item, depth, max_depth, errs, stats)
    if op in ("NOT", "NOR", "NAND") and "act" in kinds:
        errs.append(f"guard operator {op} accepts conditions only, not executors")
    if (op == "IF" and items and isinstance(items[0], dict)
            and "act" in items[0]):
        errs.append("IF condition must be a condition, not an executor")


def _has_wait_approval(node) -> bool:
    if isinstance(node, dict):
        if node.get("act") == "wait_approval":
            return True
        return any(_has_wait_approval(i) for i in node.get("items", []))
    return False


def _validate_plan(tree, max_steps: int, max_depth: int) -> tuple[list, dict]:
    errs: list = []
    stats = {"steps": 0, "depth": 0, "acts": [], "side_effects": 0}
    if not isinstance(tree, dict):
        errs.append("the plan must be ONE JSON object")
        return errs, stats
    _walk(tree, 0, max_depth, errs, stats)
    if stats["steps"] > max_steps:
        errs.append(f"too many executor actions ({stats['steps']} > {max_steps}) — "
                    "split the goal into several tasks")
    if stats["steps"] == 0 and not errs:
        errs.append("the plan has no executor actions at all")
    return errs, stats


# ------------------------------------------------------------------ hooks
def on_load(ctx):
    global CTX
    CTX = ctx


# ---------------------------------------------------------------- actions
def action_compose_guide(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`compose_guide`: the versioned composer prompt -> composer_prompt."""
    if CTX is None:
        return False, "plugin context is not initialized"
    prompt = _render_prompt(_p(params, "goal"))
    run_ctx["composer_prompt"] = prompt[:9000]
    run_ctx["composer_prompt_version"] = COMPOSER_PROMPT_VERSION
    facts = run_ctx.setdefault("facts", {})
    facts["composer_prompt_version"] = COMPOSER_PROMPT_VERSION
    facts["composer_max_steps"] = _cfg_int("max_steps", 12, STEPS_MIN, STEPS_MAX)
    facts["composer_max_depth"] = _cfg_int("max_depth", 3, DEPTH_MIN, DEPTH_MAX)
    return True, (f"composer prompt v{COMPOSER_PROMPT_VERSION} -> "
                  "{{composer_prompt}}; feed it to generate_text with the goal "
                  "and validate the draft with compose_validate")


def _plan_source(params: dict, run_ctx: dict) -> tuple[str, str]:
    """Where the plan comes from: params.plan > composer_tree > llm_output."""
    raw = _p(params, "plan")
    if raw:
        return raw, "params.plan"
    tree = run_ctx.get("composer_tree")
    if isinstance(tree, dict):
        return json.dumps(tree, ensure_ascii=False), "composer_tree (validated)"
    draft = run_ctx.get("llm_output")
    if draft:
        return str(draft), "llm_output"
    return "", ""


def _hitl_mode() -> str:
    mode = (_cfg("require_hitl") or "true").lower()
    return mode if mode in ("true", "warn", "off") else "true"


def action_compose_validate(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`compose_validate`: parse + contract-check the drafted plan."""
    if CTX is None:
        return False, "plugin context is not initialized"
    raw, source = _plan_source(params, run_ctx)
    if not raw:
        return False, ("no plan found — pass params.plan, run a composer draft "
                       "first, or put the goal into llm_output")
    tree, err = _extract_json(raw)
    if tree is None:
        return False, f"cannot read the draft ({source}): {err}"
    max_steps = _cfg_int("max_steps", 12, STEPS_MIN, STEPS_MAX)
    max_depth = _cfg_int("max_depth", 3, DEPTH_MIN, DEPTH_MAX)
    errs, stats = _validate_plan(tree, max_steps, max_depth)
    if errs:
        head = "; ".join(errs[:ERR_CAP])
        return False, f"plan refused ({source}): {head}"
    hitl_ok = _has_wait_approval(tree)
    warned = bool(stats["side_effects"]) and not hitl_ok
    mode = _hitl_mode()
    if warned and mode == "true":
        return False, (f"plan refused: {stats['side_effects']} side-effect "
                       f"action(s) ({', '.join(a for a in stats['acts']
                                               if SIDE_EFFECT_RE.search(a))[:120]}"
                       ") but NO wait_approval node — add one before every "
                       "side effect (or set require_hitl=warn)")
    run_ctx["composer_tree"] = tree
    run_ctx["composer_tree_json"] = json.dumps(tree, ensure_ascii=False)[:8000]
    facts = run_ctx.setdefault("facts", {})
    facts["composer_steps"] = stats["steps"]
    facts["composer_depth"] = stats["depth"]
    facts["composer_hitl"] = hitl_ok
    facts["composer_side_effects"] = stats["side_effects"]
    facts["composer_acts"] = ", ".join(stats["acts"])[:1500]
    note = " — WARN: side effects without wait_approval" if warned else ""
    hitl_note = "ok" if hitl_ok else "absent (read-only plan)"
    detail = (f"plan ok ({source}): {stats['steps']} step(s), depth "
              f"{stats['depth']}, HITL {hitl_note}{note}")
    CTX.log("info", f"compose_validate: {detail[:180]}")
    return True, detail


def _resolve_agent(explicit: str) -> tuple[int, str, str]:
    """(agent_id, name, error). explicit: id digits or a name."""
    try:
        roster = CTX.pride_list()
    except Exception as exc:  # noqa: BLE001 — an old kernel must refuse cleanly
        return 0, "", f"pride roster unavailable: {type(exc).__name__}"
    active = [a for a in roster if a.get("status") == "active"]
    if explicit:
        if explicit.isdigit():
            for a in roster:
                if int(a.get("id", -1)) == int(explicit):
                    if a.get("status") == "active":
                        return int(a["id"]), a.get("name", ""), ""
                    return 0, "", f"agent '{a.get('name')}' is {a.get('status')} — not running"
            return 0, "", f"agent #{explicit} not found in the pride roster"
        for a in roster:
            if str(a.get("name", "")).lower() == explicit.lower():
                if a.get("status") == "active":
                    return int(a["id"]), a.get("name", ""), ""
                return 0, "", (f"agent '{a.get('name')}' is {a.get('status')} "
                               "— not running")
        return 0, "", f"no agent named '{explicit[:60]}' in the pride roster"
    wanted = _cfg("default_agent").strip()
    if wanted:
        for a in roster:
            if str(a.get("name", "")).lower() == wanted.lower():
                if a.get("status") == "active":
                    return int(a["id"]), a.get("name", ""), ""
                return 0, "", (f"configured default_agent '{a.get('name')}' is "
                               f"{a.get('status')} — activate it or clear the config")
    for breed in ("aia", "aiki", "neuro"):
        for a in active:
            if str(a.get("breed", "")).lower() == breed:
                return int(a["id"]), a.get("name", ""), ""
    if active:
        a = active[0]
        return int(a["id"]), a.get("name", ""), ""
    return 0, "", "no ACTIVE agent in the pride roster — activate one first"


def _journal(entry: dict) -> None:
    try:
        path = CTX.data_path("plans.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — paperwork must never fail a submission
        pass


def action_compose_submit(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`compose_submit`: validated plan -> a REAL kernel task."""
    if CTX is None:
        return False, "plugin context is not initialized"
    raw, source = _plan_source(params, run_ctx)
    if not raw:
        return False, ("no plan found — run compose_validate first (or pass "
                       "params.plan)")
    tree, err = _extract_json(raw)
    if tree is None:
        return False, f"cannot read the plan ({source}): {err}"
    max_steps = _cfg_int("max_steps", 12, STEPS_MIN, STEPS_MAX)
    max_depth = _cfg_int("max_depth", 3, DEPTH_MIN, DEPTH_MAX)
    errs, stats = _validate_plan(tree, max_steps, max_depth)
    if errs:
        return False, "plan refused: " + "; ".join(errs[:ERR_CAP])
    mode = _hitl_mode()
    if stats["side_effects"] and not _has_wait_approval(tree) and mode == "true":
        return False, ("plan refused: side effects without wait_approval — "
                       "submit through an approval or set require_hitl=warn")
    agent_id, agent_name, err = _resolve_agent(_p(params, "agent"))
    if err:
        return False, err
    name = _p(params, "name")[:120]
    if not name:
        hint = _p(params, "goal") or (stats["acts"][0] if stats["acts"] else "plan")
        name = ("composed: " + hint)[:112]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    if not ok:
        return False, f"kernel refused the task: {detail}"
    _journal({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "name": name,
        "agent_id": agent_id, "agent": agent_name,
        "steps": stats["steps"], "depth": stats["depth"],
        "hitl": _has_wait_approval(tree), "acts": stats["acts"][:30],
    })
    facts = run_ctx.setdefault("facts", {})
    facts["composer_agent"] = agent_name
    facts["composer_task_name"] = name
    run_ctx["composer_task"] = detail[:300]
    CTX.log("info", f"compose_submit: '{name}' -> agent {agent_name} "
                    f"({stats['steps']} steps)")
    return True, f"{detail} — composed plan journaled"
