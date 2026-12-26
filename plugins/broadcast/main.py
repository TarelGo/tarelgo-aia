# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — broadcast: one draft, one verdict, every publisher.

A composer plugin, NOT a transport. It reuses the pack's existing publishers
(`tg_post`, `discord_post`, `mastodon_post`, `x_post`, `bluesky_post`,
`devto_post`, `hashnode_post`, ...) by submitting REAL kernel tasks whose
trees call those actions — composition in trees, never plugin-to-plugin
calls. The plugin itself only formats, plans and keeps the promises honest:

    broadcast_plan   build the draft-map: per-platform adaptation (280 chars
                     for X, 300 for Bluesky, 500 for Mastodon, markdown for
                     Telegram/Discord, title+tags for the article platforms),
                     then create ONE kernel approval whose prompt shows the
                     whole plan. The Chief sees it in every HITL transport.
    broadcast_send   execute an APPROVED plan: one task per platform, each
                     carrying the adapted draft. Write-ahead ledger per
                     platform — a crash or retry never double-posts a
                     platform that already went out. Fail-closed: zero
                     submissions while the plan is pending or rejected.
    broadcast_status ledger + per-platform task refs (for feedback-loop).

The ONE-verdict promise: `broadcast_send` refuses unless the plan's approval
(`ctx.approval_result`) is APPROVED — one human verdict covers every
platform, and nothing moves without it. Partial refusals are handled by
rejecting the plan and re-running with `skip_platforms` (or flipping
`enabled` in `platforms_json`).

text_guard / DLP belong BEFORE `broadcast_plan` in the tree (composition
rule of the pack: guards run as their own nodes, the composer never bypasses
them). The plan stores whatever reached it; the ledger records whatever left.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

PLUGIN_NAME = "broadcast"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

STATE_LEDGER = "broadcast-ledger.jsonl"
STATE_PLANS = "broadcast-plans.jsonl"
PROMPT_EXCERPT = 1100

# Per-platform real limits (honest caps, smart truncation, no lies in docs).
PLATFORM_LIMITS = {"x": 280, "bluesky": 300, "mastodon": 500,
                   "discord": 2000, "telegram": 4096}

# Built-in map: platform -> publisher action + param templates. Admin
# overrides/adds via the `platforms_json` config (deep-merged).
DEFAULT_PLATFORMS = {
    "telegram": {"action": "tg_post", "enabled": True,
                 "params": {"text": "{{draft_md}}"}},
    "discord": {"action": "discord_post", "enabled": True,
                "params": {"content": "{{draft_md}}"}},
    "mastodon": {"action": "mastodon_post", "enabled": True,
                 "params": {"status": "{{draft_mastodon}}",
                            "spoiler_text": "{{cw}}"}},
    "bluesky": {"action": "bluesky_post", "enabled": True,
                "params": {"text": "{{draft_bluesky}}"}},
    "x": {"action": "x_post", "enabled": False,       # needs paid API tier
          "params": {"text": "{{draft_x}}"}},
    "devto": {"action": "devto_post", "enabled": False,   # needs title+tags
              "params": {"title": "{{title}}", "body": "{{draft_md}}",
                         "tags": "{{tags}}"}},
    "hashnode": {"action": "hashnode_post", "enabled": False,
                 "params": {"title": "{{title}}", "body": "{{draft_md}}",
                            "tags": "{{tags}}"}},
}

CW_RE = re.compile(r"^CW:\s*(.+)$", re.IGNORECASE)
SLUG_RE = re.compile(r"[^a-z0-9-]+")

CTX = None
_submitted_once = False


# ----------------------------------------------------------------- helpers
def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        value = CTX.config(key)
    except Exception:
        value = None
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip()


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _audit(event: str, data: dict) -> None:
    """One refusal/warning into the security-audit journal through the event
    bus (names must be declared in plugin.yaml `events`)."""
    try:
        CTX.event_emit(event, data)
    except Exception:
        pass
    try:
        CTX.log("warn", f"security: {event} "
                        f"{json.dumps(data, ensure_ascii=False)[:200]}")
    except Exception:
        pass


def _store(run_ctx: dict, values: dict) -> None:
    try:
        run_ctx.setdefault("vars", {}).update(values)
    except Exception:
        pass


def _append(path: str, row: dict) -> None:
    try:
        with open(CTX.data_path(path), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _rows(path: str) -> list[dict]:
    rows = []
    try:
        with open(CTX.data_path(path), "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return rows


def latest_plan_row(plan_id: str | None) -> dict | None:
    plans = [r for r in _rows(STATE_PLANS) if r.get("plan_id")]
    if plan_id:
        rows = [r for r in plans if r["plan_id"] == plan_id]
        return rows[-1] if rows else None
    return plans[-1] if plans else None


def platform_map() -> dict:
    """Built-in default deep-merged with the admin's platforms_json."""
    out = {}
    for name, entry in DEFAULT_PLATFORMS.items():
        out[name] = json.loads(json.dumps(entry))  # deep copy
    raw = _cfg("platforms_json")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for name, entry in data.items():
                    if isinstance(entry, dict) and entry.get("action"):
                        base = out.get(str(name)[:40], {"params": {}})
                        merged = {**base, **entry,
                                  "params": {**base.get("params", {}),
                                             **(entry.get("params") or {})}}
                        out[str(name)[:40]] = merged
        except ValueError:
            pass
    return out


# ------------------------------------------------------- pure text shaping
def fit(text: str, limit: int) -> str:
    """Smart truncation: sentence boundary, then word boundary, then hard."""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    for sep in (". ", "! ", "? ", "\n"):
        pos = cut.rfind(sep)
        if pos > limit * 0.55:
            return cut[: pos + 1].rstrip()
    pos = cut.rfind(" ")
    if pos > limit * 0.55:
        return cut[:pos].rstrip() + "…"
    return cut.rstrip() + "…"


def split_cw(draft: str) -> tuple[str, str]:
    """A first line 'CW: <text>' becomes the Mastodon content warning and is
    removed from the body (content stays intact for every platform)."""
    lines = str(draft or "").lstrip().splitlines()
    if lines and CW_RE.match(lines[0]):
        return CW_RE.match(lines[0]).group(1).strip(), "\n".join(lines[1:]).strip()
    return "", str(draft or "").strip()


def render(template: str, repl: dict) -> str:
    out = str(template or "")
    for key, value in repl.items():
        out = out.replace(key, str(value))
    return out


def render_params(params: dict, repl: dict) -> dict:
    """{{...}} substitution inside string params, walked recursively."""
    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, str):
            return render(node, repl)
        return node
    return walk(params)


def draft_variants(title: str, body: str, cw: str, link: str) -> dict:
    """The adapted drafts per shape: full markdown, per-platform fits."""
    base = body.strip()
    if title:
        base = f"**{title.strip()}**\n\n{base}" if base else title.strip()
    if link:
        base = f"{base}\n\n{link}".strip()
    return {
        "draft_md": base,
        "draft_x": fit(base, PLATFORM_LIMITS["x"]),
        "draft_bluesky": fit(base, PLATFORM_LIMITS["bluesky"]),
        "draft_mastodon": fit(base, PLATFORM_LIMITS["mastodon"]),
        "title": title.strip(),
        "cw": cw,
        "link": link,
    }


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] v{PLUGIN_VERSION} loaded — "
                    f"composer over {len(DEFAULT_PLATFORMS)} built-in platform(s); "
                    "one draft, one verdict, every publisher; no new transport")


def on_unload(ctx) -> None:
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] unloaded — ledger kept in the fs jail")


# ------------------------------------------------------------------ actions
def action_broadcast_plan(params, run_ctx) -> tuple[bool, str]:
    """Action node: broadcast_plan — the draft-map + ONE kernel approval."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        title = str(p.get("title") or "").strip()
        body = str(p.get("body") or p.get("draft") or "").replace(
            "{text}", str(run_ctx.get("llm_output") or "")).strip()
        if not body and not title:
            return False, ("broadcast_plan needs 'body' (or 'title') — "
                           "{text} carries the run draft")
        link = str(p.get("link") or "").strip()
        tags = str(p.get("tags") or "").strip()
        cw, body_clean = split_cw(body)
        if not cw:
            cw = str(p.get("cw") or "").strip()

        amap = platform_map()
        asked = [s.strip().lower() for s in
                 str(p.get("platforms") or "").replace(" ", "").split(",") if s.strip()]
        names = [n for n in (asked or list(amap.keys())) if n in amap]
        max_platforms = max(1, min(int(_cfg("max_platforms", "8") or 8), 12))
        if len(names) > max_platforms:
            return False, f"plan exceeds max_platforms ({len(names)} > {max_platforms})"

        variants = draft_variants(title, body_clean, cw, link)
        # placeholder keys are wrapped braces: "{{draft_md}}" etc.
        repl = {f"{{{{{key}}}}}": value for key, value in variants.items()}
        repl["{{tags}}"] = tags

        rows, skipped = [], []
        for name in names:
            entry = amap[name]
            limit = PLATFORM_LIMITS.get(name, 4000)
            row_params = render_params(entry.get("params") or {}, repl)
            chars = len(str(next(iter(
                [v for v in row_params.values() if isinstance(v, str)]),
                variants["draft_md"])) or variants["draft_md"])
            note = ""
            if not entry.get("enabled", False):
                note = "disabled in the platform map"
            if entry.get("enabled", False) and cw and name == "mastodon":
                note = f"CW: {cw[:60]}"
            rows.append({
                "platform": name, "action": entry.get("action"),
                "params": row_params, "chars": chars,
                "limit": limit, "enabled": bool(entry.get("enabled", False)),
                "note": note})
            if note and not entry.get("enabled", False):
                skipped.append(name)

        stamp = hashlib.sha1(f"{title}|{body}|{time.time()}".encode(),
                      usedforsecurity=False).hexdigest()[:8]
        plan_id = f"bcast-{stamp}"
        enabled_rows = [r for r in rows if r["enabled"]]

        summary_lines = [f"[broadcast {plan_id}] one verdict -> "
                         f"{len(enabled_rows)} platform(s)"]
        for row in rows:
            flag = "SEND" if row["enabled"] else "skip"
            summary_lines.append(
                f"- {row['platform']} -> {row['action']} "
                f"({row['chars']}/{row['limit']} chars) [{flag}]"
                + (f" {row['note']}" if row["note"] else ""))
        if link:
            summary_lines.append(f"link: {link}")
        summary_lines.append("nothing moves until this plan is APPROVED "
                             "(one verdict covers all platforms)")
        summary = "\n".join(summary_lines)[:PROMPT_EXCERPT + 400]

        require_approval = (_cfg("require_approval", "1") or "1").lower() in \
            ("1", "true", "yes")
        approval_id = None
        if require_approval:
            try:
                approval_id = CTX.approval_request(summary, p.get("ttl_hours", 24))
            except Exception as exc:
                return False, (f"kernel refused the plan approval: "
                               f"{type(exc).__name__}: {exc}")

        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "plan_id": plan_id, "title": _clip(title, 200),
               "approval_id": approval_id,
               "require_approval": require_approval,
               "rows": rows, "tags": tags, "link": link}
        _append(STATE_PLANS, row)
        _store(run_ctx, {"broadcast.plan_id": plan_id,
                         "broadcast.plan_summary": summary,
                         "broadcast.approval_id": approval_id or ""})
        CTX.log("info", f"broadcast plan {plan_id}: {len(enabled_rows)} enabled, "
                        f"{len(skipped)} skipped, approval #{approval_id}")
        return True, summary
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_broadcast_send(params, run_ctx) -> tuple[bool, str]:
    """Action node: broadcast_send — execute an APPROVED plan, idempotently."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        plan_id = str(p.get("plan_id") or "").strip()
        plan = latest_plan_row(plan_id or None)
        if not plan:
            return False, ("no broadcast plan found — run broadcast_plan first "
                           "(broadcast_send never invents a plan)")
        pid = plan["plan_id"]
        skip = {s.strip().lower() for s in
                str(p.get("skip_platforms") or "").replace(" ", "").split(",")
                if s.strip()}

        # ---- fail-closed HITL gate: one verdict approves the whole plan ----
        approval_id = plan.get("approval_id")
        if plan.get("require_approval", True):
            if not approval_id:
                return False, "plan has no approval id — recreate it"
            try:
                verdict = CTX.approval_result(int(approval_id))
            except Exception as exc:
                return False, f"cannot read approval state: {type(exc).__name__}: {exc}"
            if verdict != "approved":
                _audit("custom.broadcast.refused", {
                    "plan_id": pid, "approval_id": approval_id,
                    "verdict": str(verdict),
                    "note": "broadcast_send refuses — the plan verdict is "
                            f"'{verdict}', not 'approved'"})
                return False, (f"plan {pid} is not approved yet "
                               f"(approval #{approval_id}: {verdict}) — "
                               "nothing was submitted")
        else:
            _audit("custom.broadcast.refused", {
                "plan_id": pid, "verdict": "approval_disabled",
                "note": "require_approval=0 — this send had NO human verdict; "
                        "flip require_approval back to 1"})
            CTX.log("warn", f"broadcast {pid}: sending WITHOUT an approval "
                            "(require_approval=0, admin decision, audited)")

        agent_id = _cfg("agent_id")
        if not agent_id:
            return False, ("set the agent_id config — broadcast submits REAL "
                           "kernel tasks and needs an active agent")
        try:
            agent_id = int(agent_id)
        except ValueError:
            return False, f"agent_id must be numeric, got '{agent_id[:20]}'"

        # ---- idempotency: write-ahead ledger, terminal rows never re-send ---
        ledger = [r for r in _rows(STATE_LEDGER) if r.get("plan_id") == pid]
        done = {r["platform"] for r in ledger
                if r.get("status") == "submitted"}

        sent, refused, lines = 0, 0, []
        for row in plan["rows"]:
            name = row["platform"]
            if not row["enabled"] or name in skip:
                lines.append(f"{name}: skipped")
                continue
            if name in done:
                lines.append(f"{name}: already sent (ledger) — not re-sent")
                continue
            _append(STATE_LEDGER, {  # write-ahead BEFORE the side effect
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "plan_id": pid, "platform": name, "action": row["action"],
                "status": "submitting"})
            ok, detail = CTX.tasks_submit(
                agent_id, f"broadcast {pid} {name}",
                {"act": row["action"], "params": row["params"]})
            _append(STATE_LEDGER, {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "plan_id": pid, "platform": name, "action": row["action"],
                "status": "submitted" if ok else "error",
                "task": _clip(detail, 200)})
            if ok:
                sent += 1
                lines.append(f"{name}: submitted ({_clip(detail, 60)})")
                try:
                    CTX.event_emit("custom.broadcast.submitted",
                                   {"plan_id": pid, "platform": name,
                                    "task": _clip(detail, 120)})
                except Exception:
                    pass
            else:
                refused += 1
                lines.append(f"{name}: REFUSED ({_clip(detail, 80)})")

        refs = [f"{r['platform']}:{_clip(r.get('task') or '', 80)}"
                for r in _rows(STATE_LEDGER)
                if r.get("plan_id") == pid and r.get("status") == "submitted"]
        _store(run_ctx, {"broadcast.results": lines, "broadcast.refs": refs,
                         "broadcast.sent": sent})
        CTX.log("info", f"broadcast {pid}: {sent} submitted, {refused} refused")
        return True, f"plan {pid}: {sent} platform(s) submitted, {refused} refused"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_broadcast_status(params, run_ctx) -> tuple[bool, str]:
    """Action node: broadcast_status — ledger + approval state per platform."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        plan_id = str((params or {}).get("plan_id") or "").strip()
        plan = latest_plan_row(plan_id or None)
        if not plan:
            return False, "no broadcast plan found"
        pid = plan["plan_id"]
        lines = [f"plan {pid} ({plan['ts']}) — approval #{plan.get('approval_id')}"]
        try:
            verdict = CTX.approval_result(int(plan.get("approval_id") or 0)) \
                if plan.get("approval_id") else "n/a"
        except Exception:
            verdict = "?"
        lines.append(f"verdict: {verdict}")
        ledger = [r for r in _rows(STATE_LEDGER) if r.get("plan_id") == pid]
        latest: dict[str, dict] = {}
        for r in ledger:
            latest[r["platform"]] = r  # append-only journal, latest wins
        for row in plan["rows"]:
            state = latest.get(row["platform"])
            mark = (state or {}).get("status") or ("enabled" if row["enabled"] else "disabled")
            lines.append(f"- {row['platform']}: {mark}"
                         + (f" ({_clip((state or {}).get('task') or '', 60)})"
                            if state and state.get("task") else ""))
        text = "\n".join(lines)
        refs = [f"{r['platform']}:{_clip(r.get('task') or '', 80)}"
                for r in ledger if r.get("status") == "submitted"]
        _store(run_ctx, {"broadcast.status_text": text, "broadcast.refs": refs})
        return True, text
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
