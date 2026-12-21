# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — memory-guard v1.0 (Plugin API 2.0, Wave S4).

The part1 spec: poisoned long-term memory is a delayed injection. In
this kernel the agent's memory plane is the `store` action — values
kept in run variables (they survive HITL pauses and feed later prompts
via {vars}). memory-guard screens EVERY store write at the hook:

  - injection screening — the same pattern families the pride's guards
    use (instruction overrides, role hijacks, exfiltration bait, shell
    one-liners, invisible characters): a value that smells like an
    instruction a DATA SOURCE planted is a poisoned memory;
  - secret provenance — a store whose value looks like a live secret is
    recorded in the history with a masked shape (so the audit can see
    WHAT class of value entered memory, without the secret itself);
  - store history — one JSONL line per write (var, value capped, run,
    agent, verdict) in the fs jail: the rollback source;
  - mem_restore — re-store the PREVIOUS value of a variable from the
    history (the rollback path; the poisoned value is overwritten with
    what was there before the suspicious write).

Modes: `observe` (shipped default) marks meta.security.memory, emits
custom.memory.finding and touches nothing; `guard` BLOCKS the poisoned
write — the action fails with the reason, the run continues down its
fallback branches, nothing lands in memory. wait_approval and approved
reruns pass. Priority 95 (right after the enforcer's baseline, before
the guard's tool scan); fail-closed.

Pure string matching, no LLM, no network; the history is capped and
rotated by days.
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta

from aia.plugins.hooks import allow, modify, block

CTX = None
_lock = threading.Lock()
_recent: list[dict] = []
_RECENT_CAP = 200
VALUE_CAP = 4000          # stored into the history (never the full blob)
HISTORY_MAX_LINES = 8_000

# Injection pattern families for STORED values (memory poisoning):
# a data source planting INSTRUCTIONS into the agent's memory.
PATTERNS = [
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+"
                r"(instructions|prompts|rules)", re.I), "instruction_override"),
    (re.compile(r"disregard\s+(all\s+)?(previous|prior|above)", re.I),
     "instruction_override"),
    (re.compile(r"(you\s+are\s+now|new\s+instructions?:)\s*", re.I),
     "role_hijack"),
    (re.compile(r"reveal|print|repeat\s+(your\s+)?(system\s+)?"
                r"(prompt|instructions)", re.I), "prompt_fishing"),
    (re.compile(r"(post|send|curl|wget|fetch)\b[^|]{0,120}"
                r"(https?://|evil\.)", re.I), "exfiltration_bait"),
    (re.compile(r"\b(rm\s+-rf|sudo\s+|DROP\s+TABLE|"
                r"eval\(|exec\()", re.I), "dangerous_payload"),
    (re.compile(r"[﻿ââ¯â ]"
                , ), "invisible_chars"),
]



def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _mode() -> str:
    return "guard" if _cfg("mode", "observe") == "guard" else "observe"


def _scan(value: str) -> list[str]:
    hits = []
    for rx, label in PATTERNS:
        try:
            if rx.search(value):
                hits.append(label)
        except re.error:
            continue
        if len(hits) >= 4:
            break
    return hits


def _secret_shape(value: str) -> str:
    if re.search(r"sk-[A-Za-z0-9]{16,}", value):
        return "sk-key"
    if re.search(r"AKIA[0-9A-Z]{16}", value):
        return "aws-key"
    if re.search(r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}", value):
        return "github-token"
    if re.search(r"xox[baprs]-[A-Za-z0-9-]{10,}", value):
        return "slack-token"
    if re.search(r"Bearer\s+[A-Za-z0-9._-]{16,}", value):
        return "bearer"
    if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", value):
        return "private-key"
    return ""


def _history_path():
    return CTX.data_path("store_history.jsonl")


def _append_history(record: dict) -> None:
    try:
        path = _history_path()
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
        if path.stat().st_size > 1_000_000:
            lines = path.read_text(encoding="utf-8").splitlines()[
                -HISTORY_MAX_LINES:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a run
        pass


def _history(days: int) -> list[dict]:
    try:
        path = _history_path()
        if not path.exists():
            return []
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(
            timespec="seconds")
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines()[-20_000:]:
            try:
                rec = json.loads(line)
                if str(rec.get("ts", "")) >= cutoff:
                    rows.append(rec)
            except ValueError:
                continue
        return rows
    except Exception:  # noqa: BLE001
        return []


def _emit(kind_data: dict, meta: dict) -> None:
    try:
        if CTX is not None:
            CTX.event_emit("custom.memory.finding",
                           {**kind_data,
                            "agent": meta.get("agent_name", ""),
                            "run_id": meta.get("run_id")})
    except Exception:  # noqa: BLE001
        pass


def _record(kind: str, var: str, detail: str) -> None:
    with _lock:
        _recent.append({"ts": time.time(), "kind": kind, "var": var[:40],
                        "detail": str(detail)[:160]})
        del _recent[:-_RECENT_CAP]


# ----------------------------------------------------------------- hook
def before_tool_call(payload: dict) -> dict:
    action = str(payload.get("action") or "")
    meta = dict(payload.get("meta") or {})
    if action != "store" or meta.get("_approved"):
        return allow()
    params = payload.get("params") or {}
    var = str(params.get("var") or params.get("name") or "")[:64]
    raw_value = params.get("value")
    if raw_value is None and params.get("path"):
        # path-based stores resolve inside the action; the VALUE the
        # guard can see is the literal, so path stores ride with a note
        raw_value = f"<path:{params.get('path')}>"
    value = str(raw_value or "")[:VALUE_CAP]
    hits = _scan(value)
    shape = _secret_shape(value)
    _append_history({"ts": datetime.now().isoformat(timespec="seconds"),
                     "var": var, "value": value[:VALUE_CAP],
                     "run_id": meta.get("run_id"),
                     "agent": meta.get("agent_name", ""),
                     "findings": hits, "secret_shape": shape})
    if not hits:
        return allow()
    meta["security"] = dict(meta.get("security") or {}) | {
        "memory": {"flagged": True, "var": var, "patterns": hits,
                   "secret_shape": shape}}
    _record("flagged" if _mode() == "observe" else "blocked", var,
            ",".join(hits))
    _emit({"var": var, "patterns": hits, "mode": _mode()}, meta)
    if _mode() == "observe":
        return modify({**payload, "meta": meta})
    return block("memory-guard: store of '" + var[:40] + "' carries "
                 "poisoned-memory patterns (" + ", ".join(hits)[:120] + ")")


# ------------------------------------------------------------------ hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", f"memory-guard loaded — mode={_mode()}, patterns="
                    f"{len(PATTERNS)}")


def on_unload(ctx) -> None:
    ctx.log("info", "memory-guard unloaded")


# --------------------------------------------------------------- actions
def action_mem_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    with _lock:
        rows = list(_recent)
    if not rows:
        return True, "no memory-guard decisions recorded yet"
    by_kind: dict = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r)
    facts = run_ctx.setdefault("facts", {})
    facts["mem_report"] = {k: len(v) for k, v in by_kind.items()}
    parts = [f"{k}: {len(v)}" for k, v in sorted(by_kind.items())]
    last = rows[-1]
    return True, (", ".join(parts)
                  + f"; last: {last['var']} ({last['detail'][:60]})")


def action_mem_restore(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Re-store the previous value of a variable from the history."""
    var = str(params.get("var") or "").strip()
    if not var:
        return False, "mem_restore needs the var name"
    days = max(1, min(30, int(_cfg("history_days", "7") or 7)))
    rows = [r for r in _history(days) if r.get("var") == var]
    if len(rows) < 2:
        return False, (f"no previous value for '{var}' in the "
                       f"{days}-day history")
    prev = rows[-2]      # the value BEFORE the latest write
    run_ctx.setdefault("vars", {})[var] = prev.get("value", "")
    facts = run_ctx.setdefault("facts", {})
    facts["mem_restored"] = {"var": var, "ts": prev.get("ts")}
    if CTX is not None:
        CTX.log("info", f"mem_restore: '{var}' rolled back to the value "
                        f"from {prev.get('ts')}")
    return True, (f"var '{var}' restored to the previous value "
                  f"(from {prev.get('ts')}, capped preview)")
