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

Constraints: operator nesting depth <= 3; guards (IF/NOT/NOR/NAND) accept
conditions or other guard operators, never executors.
"""
import random

from .. import config

OPS = set(config.TREE_OPS)
EXECUTORS = {"THEN", "AND", "OR", "XOR"}
GUARDS = {"IF", "NOT", "NOR", "NAND"}
MAX_DEPTH = config.TREE_MAX_DEPTH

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
        from .actions import exists  # late import, avoids cycle

        if not exists(node["act"]):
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


def execute(node, ctx: dict, run_action):
    """Execute tree for real. ctx carries facts; run_action(act, params, ctx)
    returns (ok, detail). Returns (ok, trace, acts, facts)."""
    facts = ctx.setdefault("facts", {})
    acts = ctx.setdefault("acts", [])

    def go(n, depth=0):
        if "cond" in n:
            ok = eval_cond(n["cond"], facts)
            return ok, {"cond": n["cond"], "ok": ok}
        if "act" in n:
            ok, detail = run_action(n["act"], n.get("params", {}), ctx)
            acts.append({"act": n["act"], "ok": ok})
            return ok, {"act": n["act"], "ok": ok, "detail": str(detail)[:300]}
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
        # guards over conditions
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
    return ok, trace, acts, facts


def dry_run(node, facts: dict):
    """Evaluate the tree against current facts WITHOUT side effects.
    Returns (predicted_ok, trace)."""
    def go(n, depth=0):
        if "cond" in n:
            ok = eval_cond(n["cond"], facts)
            return ok, {"cond": n["cond"], "ok": ok}
        if "act" in n:
            return True, {"act": n["act"], "ok": True, "dry": True}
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
