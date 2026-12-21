# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — resource-limiter v1.1 (Plugin API 2.0, default ON).

The resource governor of the security wave (Wave S2). Vulnerability
class: OWASP LLM10 — Unbounded Consumption. A poisoned tree, a runaway
recursive prompt, an injection-driven tool storm or simply a bug can burn
tokens and actions without a ceiling; the kernel's depth/action fuses
bound the TREE, nothing bounds the SPEND. This plugin bounds the spend.

Accounting model:

  - Per-run counters keyed like the guard's canaries
    (source:run_id): LLM calls, tool calls, tokens.
  - Tokens: estimated BEFORE each call (chars/4 over prompt + system +
    untrusted) so a single huge request is caught before it is paid for,
    then RECONCILED from the real usage the kernel emits on
    llm.call.finished (the estimate is replaced by the actual number —
    no double counting). Blocked/failed calls keep their estimate: a
    conservative limiter may over-count, never under-count.
  - Daily budget (opt-in): every token movement lands in the kernel kv
    store under limiter:daily:<date> — it survives restarts and covers
    ALL runs together (the model-extraction / token-flood guard).

Per-NULL1 budgets (v1.1, the sandbox wave): null1-core aggregates every
llm/tool/hitl movement PER SIGIL and maintains the atomic snapshot file
`data/plugins/null1-core/budget_snapshot.json` (sigil -> {limits, deny[],
agents map}). This plugin reads that snapshot in its hooks and BLOCKS the
next llm/tool call of an entity whose hard budget is exhausted — reason
`denied_by_null1_budget` — fail-closed regardless of this plugin's own
flag/block mode (a budget must bite at the kernel, not after it). No
plugin-to-plugin imports, no shared SQLite locks: the only contract is
the snapshot file. The soft alerts and the deny bookkeeping belong to
null1-core; the limiter is the enforcement arm only.

Enforcement points:

  before_llm_call — counts the call, adds the estimate, enforces. An LLM
                    call cannot pause for a human, so flag mode only
                    MARKS the payload (meta.security.limiter) and emits
                    custom.limiter.exceeded; block mode refuses.
  before_tool_call— counts the call, enforces. flag mode HALTs the
                    action: the run pauses exactly like wait_approval, a
                    human sees "approve to continue", an approving
                    verdict re-runs the node once (meta["_approved"]) and
                    lifts the per-run caps by `grace_tool_calls`. After
                    `max_continuations` approvals the next overflow is
                    blocked EVEN in flag mode: budgets must bite
                    eventually. block mode refuses outright.

wait_approval actions are always allowed — a human gate is free by
definition (and the null1 hard budget is checked AFTER that exemption:
the human gate must always stay reachable). The kernel's internal security
traffic (meta["_internal"], e.g. the judge) bypasses the hook chain
entirely, so the limiter never counts (and can never throttle) the
guard's own work.

Deliberate limits (honest scope for v1.x):
  - A run is identified by source:run_id; a kernel restart loses
    per-run counters (acceptable: runs are short-lived) while the daily
    budget persists.
  - Cost aggregation lives in null1-core (per-NULL1, provider prices);
    the limiter enforces, it does not price.
"""
import json
from datetime import date

from aia import config, db
from aia.plugins.hooks import allow, block, halt, modify   # verdict helpers

CTX = None

MODES = ("flag", "block")
_RUNS_CAP = 512            # tracked runs before oldest eviction
_INTERNAL_KEYS = ("_approved",)

_runs: dict = {}           # run_key -> {"llm","tool","tokens","pending","cont"}


# ------------------------------------------------------------ config
def _cfg(key: str, default: str) -> str:
    try:
        value = (CTX.config(key) if CTX else "") or ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _int_cfg(key: str, default: int) -> int:
    try:
        return max(0, int(float(_cfg(key, str(default)))))
    except (TypeError, ValueError):
        return default


def _mode() -> str:
    mode = _cfg("mode", "flag")
    return mode if mode in MODES else "flag"


def _daily_key() -> str:
    return f"limiter:daily:{date.today():%Y-%m-%d}"


def _daily() -> int:
    try:
        return max(0, int(float(db.kv_get(_daily_key()) or 0)))
    except Exception:  # noqa: BLE001 — kv trouble must not throttle runs
        return 0


def _daily_add(delta: int) -> None:
    try:
        db.kv_set(_daily_key(), str(max(0, _daily() + int(delta))))
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------ helpers
def _run_key(meta: dict) -> str:
    return (f"{meta.get('source') or 'task'}:"
            f"{meta.get('run_id') or meta.get('agent_id') or 'anon'}")


def _state(meta: dict) -> dict:
    key = _run_key(meta)
    st = _runs.get(key)
    if st is None:
        if len(_runs) >= _RUNS_CAP:   # evict the oldest tracked run
            first = next(iter(_runs))
            _runs.pop(first, None)
        st = {"llm": 0, "tool": 0, "tokens": 0, "pending": 0, "cont": 0}
        _runs[key] = st
    return st


def _rough(*texts) -> int:
    """chars/4 estimator — the same order of magnitude as the kernel's
    own rough count; only the reconciliation below needs precision."""
    return max(0, sum(len(str(t or "")) for t in texts)) // 4


def _over(st: dict, kind: str) -> tuple:
    """(limit_name, value, cap) of the FIRST breached limit, or (None,)."""
    cont = st["cont"]
    max_llm = _int_cfg("max_llm_calls_per_run", 60)
    max_tool = _int_cfg("max_tool_calls_per_run", 300)
    max_tok = _int_cfg("max_tokens_per_run", 200000)
    budget = _int_cfg("daily_token_budget", 0)
    grace = _int_cfg("grace_tool_calls", 50)
    llm_cap = (max_llm + grace * cont) if max_llm else 0
    tool_cap = (max_tool + grace * cont) if max_tool else 0
    tok_cap = (max_tok + (max_tok // 2) * cont) if max_tok else 0
    if max_tok and st["tokens"] > tok_cap:
        return ("tokens_per_run", st["tokens"], tok_cap)
    if budget and _daily() > budget:
        return ("daily_tokens", _daily(), budget)
    if kind == "llm" and max_llm and st["llm"] > llm_cap:
        return ("llm_calls_per_run", st["llm"], llm_cap)
    if kind == "tool" and max_tool and st["tool"] > tool_cap:
        return ("tool_calls_per_run", st["tool"], tool_cap)
    return (None, 0, 0)


def _emit(limit: str, value: int, cap: int, meta: dict,
          action_taken: str) -> None:
    try:
        CTX.event_emit("custom.limiter.exceeded",
                       {"limit": limit, "value": value, "cap": cap,
                        "action_taken": action_taken,
                        "run_id": meta.get("run_id"),
                        "agent_id": meta.get("agent_id"),
                        "source": meta.get("source")})
    except Exception:  # noqa: BLE001
        pass


def _enforce(st: dict, kind: str, meta: dict, action: str,
             payload: dict | None = None) -> dict:
    """Shared verdict logic. Returns a hook verdict dict; may mutate st
    (cont extension). A flagged LLM call re-emits the FULL payload (the
    earlier chain members' modifications — e.g. the guard's spotlighting
    — must survive the limiter's meta mark)."""
    limit, value, cap = _over(st, kind)
    if limit is None:
        return allow()
    mode = _mode()
    cont = st["cont"]
    max_cont = _int_cfg("max_continuations", 2)

    if kind == "tool" and action == "wait_approval":
        return allow()

    # Budgets must bite: after the last allowed continuation, block.
    if cont >= max_cont:
        _emit(limit, value, cap, meta, "blocked")
        return block(f"resource-limiter: {limit} {value}/{cap} — "
                     f"continuation budget exhausted ({cont}/{max_cont})")
    if mode == "block":
        _emit(limit, value, cap, meta, "blocked")
        return block(f"resource-limiter: {limit} {value}/{cap} "
                     f"(mode block)")
    # flag mode
    if kind == "llm":
        # an LLM call cannot pause for a human: mark and let it through
        meta["security"] = {**(meta.get("security") or {}),
                            "limiter": {"limit": limit,
                                        "value": value, "cap": cap}}
        _emit(limit, value, cap, meta, "flagged")
        return modify({**(payload or {}), "meta": meta})
    # tool call: pause for a human verdict; an approval lifts the caps
    st["cont"] = cont + 1
    _emit(limit, value, cap, meta, "halted")
    return halt(f"resource-limiter: {limit} {value}/{cap} — approve to "
                f"continue ({st['cont']}/{max_cont} continuations used)")


def _null1_deny(meta: dict) -> tuple:
    """The per-NULL1 hard budget, read from the snapshot FILE that null1-core
    maintains atomically (data/plugins/null1-core/budget_snapshot.json) —
    no plugin-to-plugin imports, no shared SQLite locks. Returns
    (deny_list, sigil) — empty when the entity is unknown or under budget."""
    try:
        snap_file = (config.DATA_DIR / "plugins" / "null1-core"
                     / "budget_snapshot.json")
        raw = snap_file.read_text(encoding="utf-8")
        snap = json.loads(raw)
        sigils = snap.get("sigils") or {}
        agents = snap.get("agents") or {}
        agent = str(meta.get("agent_id") or "")
        sigil = (str(meta.get("sigil") or "").strip().upper()
                 or agents.get(agent, ""))
        state = sigils.get(sigil)
        if not state:
            return [], sigil
        return list(state.get("deny") or []), sigil
    except (OSError, ValueError):   # no snapshot / torn file — no budget
        return [], ""
    except Exception:  # noqa: BLE001 — budget trouble must not throttle runs
        return [], ""


def _null1_block(deny: list, sigil: str, meta: dict) -> dict:
    """The fail-closed verdict: a hard budget blocks REGARDLESS of this
    plugin's mode (flag/block) and continuation grace — the budget is
    the admin's ceiling, not a suggestion."""
    reason = "denied_by_null1_budget: " + ", ".join(deny) + \
             (f" ({sigil[:14]}…)" if sigil else "")
    for name in deny:
        _emit(f"null1_{name}", 1, 1, {**meta, "sigil": sigil}, "blocked")
    return block(reason)


# --------------------------------------------------------------- hooks
def before_llm_call(payload: dict) -> dict:
    """Count the call, account the estimate, enforce. The estimate rides
    st["pending"] and is replaced by the real usage on llm.call.finished.
    The per-NULL1 hard budget (null1:budget snapshot) is checked first:
    it blocks fail-closed."""
    meta = dict(payload.get("meta") or {})
    deny, sigil = _null1_deny(meta)
    if deny:
        return _null1_block(deny, sigil, meta)
    prompt = payload.get("prompt") or ""
    system = payload.get("system") or ""
    untrusted = payload.get("untrusted") or []
    st = _state(meta)
    st["llm"] += 1
    est = _rough(prompt, system,
                 *[str(p.get("text", "")) for p in untrusted
                   if isinstance(p, dict)])
    st["tokens"] += est
    st["pending"] = est
    if _int_cfg("daily_token_budget", 0):
        _daily_add(est)
    return _enforce(st, "llm", meta, action="llm", payload=payload)


def before_tool_call(payload: dict) -> dict:
    """Count the action and enforce. wait_approval is free; an approved
    rerun (meta['_approved']) passes — the caps were already lifted at
    halt time. The per-NULL1 hard budget blocks after the human-gate
    exemption (the gate itself must always stay reachable)."""
    action = str(payload.get("action") or "")
    if action == "wait_approval":
        return allow()
    meta = dict(payload.get("meta") or {})
    deny, sigil = _null1_deny(meta)
    if deny:
        return _null1_block(deny, sigil, meta)
    st = _state(meta)
    st["tool"] += 1
    if meta.get("_approved"):
        return allow()
    return _enforce(st, "tool", meta, action=action)


# ------------------------------------------------------- bus accounting
def on_llm_finished(envelope: dict) -> None:
    """llm.call.finished: replace the estimate with the real usage. Runs
    inline in the emitter's thread — arithmetic only, no I/O beyond the
    daily kv update."""
    try:
        data = envelope.get("data") or {}
        real = int(data.get("tokens") or 0)
        st = _runs.get(_run_key(data))
        if st is not None:
            delta = real - int(st.get("pending") or 0)
            st["pending"] = 0
            st["tokens"] = max(0, st["tokens"] + delta)
        if _int_cfg("daily_token_budget", 0):
            _daily_add(delta if st is not None else real)
    except Exception:  # noqa: BLE001 — accounting must never break the caller
        pass


# ------------------------------------------------------ lifecycle hooks
def on_load(ctx):
    global CTX
    CTX = ctx
    if not ctx.on_event("llm.call.finished", on_llm_finished):
        ctx.log("error", "resource-limiter could not subscribe to "
                         "llm.call.finished — token reconciliation off")
    ctx.log("info", f"resource-limiter active — per run: "
                    f"{_int_cfg('max_llm_calls_per_run', 60)} LLM calls, "
                    f"{_int_cfg('max_tool_calls_per_run', 300)} tool calls, "
                    f"{_int_cfg('max_tokens_per_run', 200000)} tokens; "
                    f"daily budget {_int_cfg('daily_token_budget', 0)} "
                    f"(0 = off); mode {_mode()}; "
                    f"per-NULL1 hard budgets: enforced (budget_snapshot.json)")


def on_unload(ctx):
    global CTX
    CTX = None
    _runs.clear()
    ctx.log("info", "resource-limiter unloaded — the budgets are OFF")
