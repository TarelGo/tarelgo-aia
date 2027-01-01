# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — session-isolation-guard v1.0 (Plugin API 2.0, S4).

The part2 spec (2.2): in a multi-tenant/multi-session deployment the
leak shape is CORRELATION — content that belonged to session A
resurfacing inside session B's prompt (session fingerprinting,
cross-tenant probing, a template traveling between chats). This guard
watches every LLM call at the before_llm_call hook, indexes content
hashes PER SESSION, and flags any hash that appears in a DIFFERENT
session.

What is indexed: the kernel-marked untrusted chunks (origin-carrying,
the same material the guard's spotlighting wraps) plus shingles of the
prompt body (64-char windows, capped). Hashes are SHA-256 over
normalized text; only chunks >= min_len are indexed (short greetings
collide naturally).

Memory-only by design: 256 sessions x 512 hashes with a TTL, nothing
persistent, nothing writable — the index itself must not become the
leak. Two modes: `observe` (shipped) marks meta.security.session and
emits custom.session.overlap; `isolate` additionally BLOCKS the call
that carries foreign content (the run's tree continues down its
fallback branches). wait_approval and approved reruns pass; the
kernel's internal security traffic never reaches the hook. Priority
140 (after dlp, before the audit). Fail-open.
"""
import hashlib
import re
import threading
import time

from aia.plugins.hooks import allow, modify, block

CTX = None
_lock = threading.Lock()
_sessions: dict[str, dict] = {}     # session -> {"hashes": set, "ts": float}
_found: list[dict] = []             # recent findings for the report
SESSIONS_CAP = 256
HASHES_CAP = 512
TTL_S = 3600
FOUND_CAP = 100
SHINGLE = 64
SHINGLES_CAP = 24                   # shingles indexed per prompt


def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _mode() -> str:
    return "isolate" if _cfg("mode", "observe") == "isolate" else "observe"


def _min_len() -> int:
    try:
        return max(16, min(10_000, int(_cfg("min_len", "80"))))
    except (TypeError, ValueError):
        return 80


def _session_key(meta: dict) -> str:
    src = str(meta.get("source") or "task")
    agent = meta.get("agent_id")
    run = meta.get("run_id")
    if src == "chat":
        return f"chat:{agent}"
    return f"{src}:{agent}:{run}"


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _h(text: str) -> str:
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def _collect(payload: dict) -> list[str]:
    """The content pieces this call carries: untrusted chunks + prompt
    shingles, each as normalized text."""
    pieces = []
    for part in payload.get("untrusted") or []:
        if isinstance(part, dict):
            text = str(part.get("text") or "")
            if len(text) >= _min_len():
                pieces.append(text[:4000])
    prompt = str(payload.get("prompt") or "")
    n = len(prompt)
    step = max(SHINGLE, (n - SHINGLE) // SHINGLES_CAP) if n > SHINGLE * 2 \
        else SHINGLE
    seen = 0
    pos = 0
    while pos + SHINGLE <= n and seen < SHINGLES_CAP:
        window = prompt[pos:pos + SHINGLE]
        if _min_len() <= SHINGLE:
            pieces.append(window)
        seen += 1
        pos += step
    return pieces


def _remember_prune() -> None:
    now = time.time()
    stale = [k for k, v in _sessions.items()
             if now - v.get("ts", 0) > TTL_S]
    for k in stale:
        _sessions.pop(k, None)
    while len(_sessions) > SESSIONS_CAP:
        oldest = min(_sessions, key=lambda k: _sessions[k].get("ts", 0))
        _sessions.pop(oldest, None)


# ----------------------------------------------------------------- hook
def before_llm_call(payload: dict) -> dict:
    meta = dict(payload.get("meta") or {})
    if meta.get("_approved"):
        return allow()
    key = _session_key(meta)
    pieces = [p for p in _collect(payload) if len(p) >= _min_len()]
    if not pieces:
        return allow()
    foreign = []
    with _lock:
        _remember_prune()
        mine = _sessions.setdefault(key, {"hashes": set(), "ts": time.time()})
        mine["ts"] = time.time()
        for piece in pieces:
            h = _h(piece)
            if h in mine["hashes"]:
                continue     # my own content — no finding
            for other_key, other in _sessions.items():
                if other_key == key:
                    continue
                if h in other["hashes"]:
                    foreign.append({"hash": h[:12], "session": other_key,
                                    "preview": _norm(piece)[:60]})
                    break
        for piece in pieces:
            hashes = mine["hashes"]
            if len(hashes) >= HASHES_CAP:
                hashes.pop()
            hashes.add(_h(piece))
    if not foreign:
        return allow()
    detail = {"count": len(foreign), "sessions": sorted(
        {f["session"] for f in foreign}), "samples": foreign[:3]}
    meta["security"] = dict(meta.get("security") or {}) | {
        "session": {"overlap": True, "foreign_sessions": detail["sessions"]}}
    with _lock:
        _found.append({"ts": time.time(), "session": key,
                       "detail": detail})
        del _found[:-FOUND_CAP]
    try:
        if CTX is not None:
            CTX.event_emit("custom.session.overlap",
                           {"session": key, "count": detail["count"],
                            "foreign": detail["sessions"],
                            "agent": meta.get("agent_name", ""),
                            "source": meta.get("source", "")})
    except Exception:  # noqa: BLE001
        pass
    if _mode() == "isolate":
        return block("session-isolation-guard: payload carries content "
                     f"seen in another session ({detail['sessions'][0]})")
    return modify({**payload, "meta": meta})


# ------------------------------------------------------------------ hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", f"session-isolation-guard loaded — mode={_mode()}, "
                    f"min_len={_min_len()}")


def on_unload(ctx) -> None:
    ctx.log("info", "session-isolation-guard unloaded")


# --------------------------------------------------------------- action
def action_session_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    with _lock:
        sessions = len(_sessions)
        findings = list(_found)
    facts = run_ctx.setdefault("facts", {})
    facts["session_report"] = {"sessions_tracked": sessions,
                               "findings": len(findings)}
    if not findings:
        return True, (f"{sessions} session(s) tracked, no cross-session "
                      f"overlaps recorded")
    last = findings[-1]
    return True, (f"{sessions} session(s) tracked, {len(findings)} "
                  f"overlap(s); last: {last['session']} saw content from "
                  f"{', '.join(last['detail']['sessions'][:3])}")
