"""TarelGo AIA — action trees with logical operators.

A task is a JSON tree. Node forms:
  {"act": "<action>", "params": {...}}   executor: does something
  {"cond": "<condition>"}                condition: true/false fact probe
  {"op": "...", "items": [...]}          operator over child nodes

Operators (frozen v0.2.0):
  Executors: THEN (sequence, stop on first fail), AND (all must succeed),
             OR (until first success — fallback chains), XOR (exactly one,
             chosen at random — the "1 human action per day" pattern)
  Guards:    IF(cond, then, else?) — branch, NOT(cond) — inverter,
             NOR(conds...) — none true, NAND(conds...) — not all true

Constraints: operator nesting depth is configurable (AIA_TREE_MAX_DEPTH,
default 3, cap 5); guards (IF/NOT/NOR/NAND) accept conditions or other guard
operators, never executors.

v0.3.0: the executor is a stepwise interpreter with an explicit stack, so a
wait_approval node can PAUSE the whole run: the stack is serialized into
runs.state, the run waits, and a human verdict resumes it exactly where it
stopped — including mid-THEN, mid-OR and inside IF branches. Semantics are
identical to the v0.2.0 recursive evaluator (verified by tests).

v0.3.4: execution fuse — a run may execute at most TREE_MAX_ACTIONS actions
(default 30, AIA_TREE_MAX_ACTIONS); on exceeding it the run fails loudly
instead of burning quota/credits. Params of every action are template-
rendered ({dotted.path}) right before execution, so core AND plugin actions
share one interpolation engine.

v0.4.2: two AI-safety upgrades in the interpreter itself.
  - Watchdog: every action runs under a hard wall-clock cap
    (AIA_ACTION_WATCHDOG_SEC, default 240). A hung action (slow provider,
    dead socket) is abandoned, fails loudly and the engine moves on — one
    stuck action can no longer freeze the whole pride. The abandoned worker
    thread terminates when its own HTTP timeout fires; every outbound call
    in AIA carries one.
  - "Propose, don't publish": an action may raise ApprovalNeeded(rerun=True).
    The run pauses exactly as with wait_approval; if the human verdict is
    APPROVE, the interpreter re-runs the SAME action node instead of just
    integrating the verdict — the action sees ctx['_approved_proposal'] and
    completes its postponed work (e.g. discourse_post_reply finally posts
    the saved draft). Reject/expiry integrates as False, nothing runs.
"""
import json
import random
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout

from .. import config

OPS = set(config.TREE_OPS)
EXECUTORS = {"THEN", "AND", "OR", "XOR"}
GUARDS = {"IF", "NOT", "NOR", "NAND"}
MAX_DEPTH = config.TREE_MAX_DEPTH   # configurable, capped at 5 (v0.3.4)
MAX_STEPS = 10000  # defensive cap: a corrupt state can never spin forever
MAX_ACTIONS = config.TREE_MAX_ACTIONS  # per-run fuse (v0.3.4)

CONDITIONS = [
    "always_true",
    "posted_today",
    "commented_today",
    "liked_today",
    "has_new_replies",
    "is_banned",
    "ran_already_today",
    "endpoint_ok",
]


class TreeError(ValueError):
    pass


# ------------------------------------------------------------------ validation
def _validate(node, depth: int = 0) -> str:
    """Validate node, return kind: 'act' | 'cond' | 'op'."""
    if not isinstance(node, dict):
        raise TreeError("node must be an object")
    if "act" in node:
        from .actions import known  # late import, avoids cycle

        if not known(node["act"]):
            raise TreeError(f"unknown action: {node['act']}")
        if not isinstance(node.get("params", {}), dict):
            raise TreeError("params must be an object")
        return "act"
    if "cond" in node:
        if node["cond"] not in CONDITIONS:
            raise TreeError(f"unknown condition: {node['cond']}")
        return "cond"
    op = node.get("op")
    if op not in OPS:
        raise TreeError(f"unknown operator: {op}")
    if depth >= MAX_DEPTH:
        raise TreeError(f"operator nesting exceeds {MAX_DEPTH} levels")
    items = node.get("items")
    if not isinstance(items, list) or not items:
        raise TreeError(f"operator {op} requires a non-empty items list")
    if op == "IF" and len(items) not in (2, 3):
        raise TreeError("IF requires [condition, then, else?]")
    if op == "NOT" and len(items) != 1:
        raise TreeError("NOT requires exactly one item")
    if op in ("NOR", "NAND") and len(items) < 1:
        raise TreeError(f"{op} requires at least one item")
    kinds = {_validate(i, depth + 1) for i in items}
    if op in ("NOT", "NOR", "NAND") and "act" in kinds:
        raise TreeError(f"guard operator {op} accepts conditions only, not executors")
    if op == "IF" and _validate(items[0], depth + 1) == "act":
        raise TreeError("IF condition must be a condition, not an executor")
    return "op"


def validate(tree: dict) -> None:
    if not isinstance(tree, dict):
        raise TreeError("tree must be a JSON object")
    _validate(tree, 0)


def count_acts(node) -> int:
    if not isinstance(node, dict):
        return 0
    if "act" in node:
        return 1
    return sum(count_acts(i) for i in node.get("items", []))


# ------------------------------------------------------------------ evaluation
def eval_cond(name: str, facts: dict) -> bool:
    if name == "always_true":
        return True
    return bool(facts.get(name, False))


def _new_frame(node: dict) -> dict:
    fr = {"node": node, "results": [], "idx": 0,
          "chosen": None, "phase": None, "paused": False}
    if "op" in node:
        fr["tr"] = {"op": node["op"], "items": []}
    return fr


def _integrate(frames: list, ok: bool, tr):
    """Pop the finished top frame and feed its result to the parent.
    Returns (ok, root_trace) when the stack is empty, else None."""
    frames.pop()
    if not frames:
        return ok, tr
    parent = frames[-1]
    parent["results"].append(ok)
    parent["tr"]["items"].append(tr)
    return None


def _run_guarded(run_action, name: str, params, ctx: dict):
    """v0.4.2 watchdog: run one action under a hard wall-clock cap
    (config.ACTION_WATCHDOG_SEC, default 240s, AIA_ACTION_WATCHDOG_SEC).
    On timeout the action fails with a loud detail and the engine continues;
    the abandoned worker thread dies when its own HTTP timeout fires. The
    cap is read per call so tests (and future runtime tuning) can adjust it.
    wait_approval never hangs, so it skips the thread hop entirely."""
    if name == "wait_approval":
        return run_action(name, params, ctx)
    limit = max(1, int(config.ACTION_WATCHDOG_SEC))
    ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aia-act")
    try:
        fut = ex.submit(run_action, name, params, ctx)
        try:
            return fut.result(timeout=limit)
        except FuturesTimeout:
            return False, (f"watchdog: action '{name}' exceeded {limit}s and "
                           f"was abandoned (tune AIA_ACTION_WATCHDOG_SEC)")
    finally:
        # never join the worker: a timed-out action must not block the engine
        ex.shutdown(wait=False, cancel_futures=False)


def execute(node, ctx: dict, run_action, state: dict | None = None):
    """Execute a tree for real — resumable across HITL pause points.

    ctx carries facts/acts/tokens; run_action(act, params, ctx) returns
    (ok, detail) and may raise ApprovalNeeded to pause the run.

    Returns (status, ok, trace, state) where status is:
      "done"   — the tree fully evaluated; ok is the root result
      "paused" — a wait_approval is pending; `state` holds the serialized
                 interpreter stack, `trace` is the partial trace so far
    """
    from .actions import ApprovalNeeded, render_params  # late import, avoids cycle
    facts = ctx.setdefault("facts", {})
    acts = ctx.setdefault("acts", [])

    if state:
        frames = state.get("frames") or []
        if not frames:
            return "done", False, {"error": "empty saved state"}, {"frames": []}
    else:
        frames = [_new_frame(node)]

    steps = 0
    while True:
        steps += 1
        if steps > MAX_STEPS:
            raise TreeError("interpreter step limit exceeded")

        top = frames[-1]

        # -- a paused wait_approval frame: integrate the verdict, or report
        if top.get("paused"):
            verdict = top.get("verdict")
            if verdict is None:
                return "paused", False, {"op": "WAIT", "approval_id": top.get("approval_id")}, \
                    {"frames": frames, "approval_id": top.get("approval_id")}
            if verdict and top.pop("rerun", False):
                # v0.4.2 "propose, don't publish": the human approved —
                # re-run the same action node; it sees the one-shot
                # ctx['_approved_proposal'] flag and completes its work.
                top["paused"] = False
                ctx["_approved_proposal"] = {"approval_id": top.get("approval_id")}
                continue
            detail = top.get("verdict_detail", "")
            res = _integrate(frames, bool(verdict),
                             {"act": "wait_approval", "ok": bool(verdict), "detail": detail})
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        n = top["node"]
        kind = "cond" if "cond" in n else ("act" if "act" in n else "op")

        if kind == "cond":
            ok = eval_cond(n["cond"], facts)
            res = _integrate(frames, ok, {"cond": n["cond"], "ok": ok})
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if kind == "act":
            if len(acts) >= MAX_ACTIONS:
                raise TreeError(
                    f"execution limit: more than {MAX_ACTIONS} actions in one run "
                    f"(tune AIA_TREE_MAX_ACTIONS)")
            try:
                ok, detail = _run_guarded(run_action, n["act"],
                                          render_params(n.get("params", {}), ctx), ctx)
            except ApprovalNeeded as exc:
                top["paused"] = True
                top["approval_id"] = exc.approval_id
                if exc.rerun:
                    top["rerun"] = True
                acts.append({"act": n["act"], "ok": None, "wait": exc.approval_id})
                return "paused", False, {"act": n["act"], "ok": None, "wait": exc.approval_id}, \
                    {"frames": frames, "approval_id": exc.approval_id}
            # the rerun flag is one-shot: consumed by the action itself, and
            # cleared here so a LATER action never inherits the approval
            ctx.pop("_approved_proposal", None)
            acts.append({"act": n["act"], "ok": ok})
            res = _integrate(frames, ok,
                             {"act": n["act"], "ok": ok, "detail": str(detail)[:300]})
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        # ------------------------------ operator frames
        op = n["op"]
        items = n["items"]

        if op == "THEN":
            if top["results"] and not top["results"][-1]:
                res = _integrate(frames, False, top["tr"])
            elif top["idx"] >= len(items):
                res = _integrate(frames, True, top["tr"])
            else:
                frames.append(_new_frame(items[top["idx"]]))
                top["idx"] += 1
                continue
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if op == "AND":
            if top["idx"] >= len(items):
                res = _integrate(frames, all(top["results"]), top["tr"])
            else:
                frames.append(_new_frame(items[top["idx"]]))
                top["idx"] += 1
                continue
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if op == "OR":
            if top["results"] and top["results"][-1]:
                res = _integrate(frames, True, top["tr"])
            elif top["idx"] >= len(items):
                res = _integrate(frames, any(top["results"]), top["tr"])
            else:
                frames.append(_new_frame(items[top["idx"]]))
                top["idx"] += 1
                continue
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if op == "XOR":
            if top["chosen"] is None:
                top["chosen"] = random.randrange(len(items))
                top["tr"]["chosen"] = top["chosen"]
                frames.append(_new_frame(items[top["chosen"]]))
                continue
            res = _integrate(frames, top["results"][0], top["tr"])
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if op == "IF":
            if top["phase"] is None:
                top["phase"] = "cond"
                frames.append(_new_frame(items[0]))
                continue
            if top["phase"] == "cond":
                cond_ok = top["results"][0]
                top["phase"] = "branch"
                branch = items[1] if cond_ok else (items[2] if len(items) > 2 else None)
                if branch is None:
                    res = _integrate(frames, True, top["tr"])
                    if res:
                        return "done", res[0], res[1], {"frames": frames}
                    continue
                frames.append(_new_frame(branch))
                continue
            res = _integrate(frames, top["results"][-1], top["tr"])
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        if op in ("NOT", "NOR", "NAND"):
            if top["idx"] < len(items):
                frames.append(_new_frame(items[top["idx"]]))
                top["idx"] += 1
                continue
            vals = top["results"]
            ok = (not vals[0]) if op == "NOT" else \
                 (not any(vals)) if op == "NOR" else (not all(vals))
            res = _integrate(frames, ok, top["tr"])
            if res:
                return "done", res[0], res[1], {"frames": frames}
            continue

        raise TreeError(f"unhandled operator {op}")


def serialize_state(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False)


def dry_run(node, facts: dict):
    """Evaluate the tree against current facts WITHOUT side effects.
    Returns (predicted_ok, trace). Plugin actions that are declared but not
    loaded predict False with the reason in the trace."""
    from .actions import availability  # late import, avoids cycle

    def go(n, depth=0):
        if "cond" in n:
            ok = eval_cond(n["cond"], facts)
            return ok, {"cond": n["cond"], "ok": ok}
        if "act" in n:
            ok, note = availability(n["act"])
            d = {"act": n["act"], "ok": ok, "dry": True}
            if note:
                d["detail"] = note
            return ok, d
        op = n["op"]
        items = n["items"]
        tr = {"op": op, "items": []}

        def rec(child):
            ok, sub = go(child, depth + 1)
            tr["items"].append(sub)
            return ok, sub

        if op == "THEN":
            for it in items:
                ok, _ = rec(it)
                if not ok:
                    return False, tr
            return True, tr
        if op == "AND":
            all_ok = True
            for it in items:
                ok, _ = rec(it)
                all_ok = all_ok and ok
            return all_ok, tr
        if op == "OR":
            any_ok = False
            for it in items:
                ok, _ = rec(it)
                any_ok = any_ok or ok
                if ok:
                    break
            return any_ok, tr
        if op == "XOR":
            chosen = random.choice(items)
            ok, _ = rec(chosen)
            tr["chosen"] = items.index(chosen)
            return ok, tr
        if op == "IF":
            cond_ok, _ = rec(items[0])
            branch = items[1] if cond_ok else (items[2] if len(items) > 2 else None)
            if branch is None:
                return True, tr
            ok, _ = rec(branch)
            return ok, tr
        vals = []
        for it in items:
            if "cond" in it or "op" in it:
                ok, _ = rec(it)
                vals.append(ok)
            else:
                vals.append(False)
        if op == "NOT":
            return not vals[0], tr
        if op == "NOR":
            return not any(vals), tr
        if op == "NAND":
            return not all(vals), tr
        raise TreeError(f"unhandled operator {op}")

    ok, trace = go(node)
    return ok, trace
