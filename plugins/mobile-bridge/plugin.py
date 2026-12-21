# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — mobile-bridge: the schema-driven UI bridge (Plugin API 2.0).

TarelGo Mobile (the native Flutter app) must never ship a hard-coded wall
of buttons: plugins come and go, so the phone renders what the instance
actually offers. This plugin owns that contract for the plugin layer:

  1. catalog.json — the curated UI catalogue: groups (Approvals,
     Diagnostics, Memory, Trails...), user-facing actions with form
     schemas, titles and user-friendly tooltips. The app fetches this
     file (today: the public pack repo; with the kernel's External Agent
     Door, planned as 1.3.12: served straight from the instance) and
     draws forms dynamically — a new plugin lands on the phone without
     an app-store update.
  2. Read-only actions for the mobile screens: mobile_catalog (catalogue
     health + version, also the ready-made payload for the future door),
     mobile_hitl_queue (pending approvals as phone cards) and
     mobile_summary (one-call home-screen snapshot: pride roster,
     pending approvals, catalogue health).
  3. ONE command door over the kernel's token-gated /ingest/mobile-bridge
     endpoint (API 1.4 ingest). The kernel door already enforces the
     bearer key, the body cap and the daily rate cap; this plugin adds a
     second factor (mobile_device_token secret) because this door moves
     HUMAN verdicts, and two ops:
       {"op": "hitl_resolve", "approval_id": 12, "approved": true,
        "by": "mobile:pixel-8"}      -> ctx.approval_resolve()
       {"op": "run_action", "action": "dash_health", "params": {},
        "agent_id": 1, "name": "mobile-..."} -> ctx.tasks_submit()
     run_action is allowlisted twice: the action must be IN the catalogue
     (mobile_visible) and the agent must be the configured default or in
     mobile_allow_agents. Everything else is refused and audited.

Trust model: no network of its own, stdlib only. Verdict attribution is
forced into the "mobile:<device>" namespace so the journal always shows
that a phone moved the decision. The door is fail-closed: missing token,
unknown op, non-allowlisted action, unknown agent — every refusal lands
in the event bell. Composability: patrol trees can call mobile_summary
and notify_send, exactly like every other plugin pair in this pack.
"""
import json
import re
import time
from pathlib import Path

CTX = None

# The catalogue file sits next to this entry module.
_CATALOG_PATH = Path(__file__).resolve().parent / "catalog.json"

# Fields the catalogue form schema understands (schema-driven UI contract).
_FIELD_TYPES = {"text", "bool", "int", "select"}
_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_GROUP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

# A verdict attribution is forced into this namespace and capped hard.
_BY_MAX = 64

_CATALOG = None  # validated catalogue dict, loaded once in on_load


# ----------------------------------------------------------------- helpers
def _clip(text, limit):
    """Clip a human string for a phone card, ellipsizing honestly."""
    text = str(text or "").strip().replace("\n", " ")
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _age_minutes(created_at):
    """Age of an approval in whole minutes; unparseable stamps -> -1.

    The kernel stamps approvals as %Y-%m-%dT%H:%M:%S local time; a card
    with an unknown age is better than a crashed queue action."""
    raw = str(created_at or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            delta = time.time() - time.mktime(time.strptime(raw, fmt))
            return max(0, int(delta // 60))
        except ValueError:
            continue
    return -1


def _int_cfg(key, default):
    try:
        return int(str(CTX.config(key) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _agent_allowlist():
    """Default agent + explicitly allowed extras, as a set of ints.

    An empty default means 'refuse unpinned runs' — the admin opts in
    deliberately; the door never guesses an agent to run code as."""
    default_raw = str(CTX.config("mobile_default_agent_id") or "").strip()
    allow_raw = str(CTX.config("mobile_allow_agents") or "").strip()
    ids = set()
    default_id = None
    if default_raw:
        try:
            default_id = int(default_raw)
            ids.add(default_id)
        except ValueError:
            default_id = None
    for chunk in allow_raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.add(int(chunk))
        except ValueError:
            continue
    return default_id, ids


def _validate_catalog(raw):
    """Structural validation of the catalogue (fail-closed on load).

    The catalogue is data the phone will trust and render; a malformed
    file must stop the plugin at discovery, not ship broken UI."""
    if not isinstance(raw, dict):
        raise ValueError("catalog must be a JSON object")
    version = str(raw.get("catalog_version") or "").strip()
    if not version:
        raise ValueError("catalog_version is required")
    groups = raw.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("groups must be a non-empty list")
    seen_groups = set()
    for g in groups:
        gid = str(g.get("id") or "")
        if not _GROUP_ID_RE.match(gid):
            raise ValueError(f"bad group id: {gid!r}")
        if gid in seen_groups:
            raise ValueError(f"duplicate group id: {gid}")
        if not str(g.get("title") or "").strip():
            raise ValueError(f"group {gid} needs a title")
        seen_groups.add(gid)
    actions = raw.get("actions")
    if not isinstance(actions, list) or not actions:
        raise ValueError("actions must be a non-empty list")
    seen_actions = set()
    mobile = []
    for a in actions:
        name = str(a.get("action") or "")
        if not _ACTION_NAME_RE.match(name):
            raise ValueError(f"bad action name: {name!r}")
        if name in seen_actions:
            raise ValueError(f"duplicate action: {name}")
        seen_actions.add(name)
        gid = str(a.get("group") or "")
        if gid not in seen_groups:
            raise ValueError(f"action {name} points at unknown group {gid}")
        tree = a.get("run") or {}
        tree_act = str(tree.get("act") or "")
        if tree_act != name:
            raise ValueError(f"action {name}: run.act must match the action id")
        if not isinstance(tree.get("params") or {}, dict):
            raise ValueError(f"action {name}: run.params must be an object")
        for f in a.get("form") or []:
            fkey = str(f.get("key") or "")
            # Single-letter keys are legal here: real params can be short
            # (log_search takes 'q').
            if not re.match(r"^[a-z][a-z0-9_]{0,39}$", fkey):
                raise ValueError(f"action {name}: bad form field key {fkey!r}")
            if str(f.get("type") or "") not in _FIELD_TYPES:
                raise ValueError(f"action {name}: field {fkey} has unknown type")
        if a.get("mobile_visible"):
            mobile.append(name)
    return raw, mobile


def _load_catalog():
    """Load + validate catalog.json once. Raises on the first bad element."""
    raw = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
    return _validate_catalog(raw)


def _require_token(ctx, event):
    """Second factor for the command door. Returns an error string or None.

    The kernel door already checked the per-plugin bearer key; verdicts
    also require the mobile_device_token secret so a leaked webhook URL
    alone can never move a human decision."""
    if str(ctx.config("mobile_require_token") or "true").strip().lower() \
            not in ("1", "true", "yes", "on"):
        return None
    expected = str(ctx.secret("mobile_device_token") or "").strip()
    if not expected:
        ctx.log("warn",
                "mobile door refused: mobile_device_token secret is not set "
                "(the door is inert by design until the admin sets it)")
        return "door not configured"
    got = str((event.get("headers") or {}).get("x-mobile-token") or "").strip()
    if not got:
        return "missing device token"
    # Constant-time compare without importing hmac into the hot path.
    import hmac as _hmac
    if not _hmac.compare_digest(got, expected):
        ctx.log("warn",
                "mobile door refused: bad device token from "
                f"{event.get('ip') or '-'}")
        return "bad device token"
    return None


# ------------------------------------------------------------------ hooks
def on_load(ctx):
    """Validate the catalogue once at discovery; cache it in memory.

    Fail-closed: a malformed catalog.json degrades the plugin at load —
    it must never ship a half-valid UI to the phone."""
    global CTX, _CATALOG
    CTX = ctx
    catalog, _mobile = _load_catalog()
    _CATALOG = catalog
    ctx.log("info",
            f"mobile-bridge ready: catalogue {catalog.get('catalog_version')} "
            f"({len(catalog.get('actions') or [])} actions)")


def on_ingest(ctx, event):
    """The command door: hitl_resolve + run_action, both token-gated.

    Raise to reject a delivery — the kernel answers 500 with an opaque
    reason and the detail stays server-side (same discipline as
    webhook-hub)."""
    global CTX
    CTX = ctx
    err = _require_token(ctx, event)
    if err:
        raise ValueError(err)
    body = event.get("json")
    if not isinstance(body, dict):
        raise ValueError("send a JSON object: {\"op\": ...}")
    op = str(body.get("op") or "").strip()

    if op == "ping":
        ctx.log("info", f"mobile door ping from {event.get('ip') or '-'}")
        return

    if op == "hitl_resolve":
        _op_hitl_resolve(ctx, body)
        return

    if op == "run_action":
        _op_run_action(ctx, body)
        return

    raise ValueError(f"unknown op: {_clip(op, 40)!r}")


# ------------------------------------------------------------- door ops
def _op_hitl_resolve(ctx, body):
    """Apply one human verdict from the phone, attributed mobile:<device>."""
    raw_id = body.get("approval_id")
    try:
        approval_id = int(raw_id)
    except (TypeError, ValueError):
        raise ValueError("approval_id must be an integer")
    approved = body.get("approved")
    if not isinstance(approved, bool):
        raise ValueError("approved must be true or false")
    by_raw = str(body.get("by") or "mobile:device").strip()
    by = by_raw if by_raw.startswith("mobile:") else f"mobile:{by_raw}"
    by = _clip(by, _BY_MAX)
    ok, detail = ctx.approval_resolve(approval_id, approved, by=by)
    if not ok:
        # The kernel reason is safe by construction, still clipped hard.
        raise ValueError(_clip(detail, 120))
    ctx.log("info", f"mobile verdict on approval #{approval_id}: "
                    f"{'APPROVE' if approved else 'REJECT'} (by {by})")
    ctx.event_emit("custom.tarelgo.mobile.verdict",
                   {"approval_id": approval_id, "approved": approved,
                    "by": by})


def _op_run_action(ctx, body):
    """Launch a catalogue-allowlisted action as a REAL kernel task."""
    action = str(body.get("action") or "").strip()
    if not _ACTION_NAME_RE.match(action):
        raise ValueError("bad action name")
    global _CATALOG
    catalog = _CATALOG or _load_catalog()[0]
    allowlisted = {str(a.get("action")) for a in catalog.get("actions") or []
                   if a.get("mobile_visible")}
    if action not in allowlisted:
        ctx.log("warn", f"mobile run_action refused: '{action}' is not in "
                        f"the mobile catalogue allowlist")
        raise ValueError("action is not allowlisted for mobile")
    params = body.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    default_id, allowed = _agent_allowlist()
    agent_id = body.get("agent_id")
    if agent_id is None:
        agent_id = default_id
        if agent_id is None:
            raise ValueError("no agent pinned: set mobile_default_agent_id "
                             "or pass agent_id")
    try:
        agent_id = int(agent_id)
    except (TypeError, ValueError):
        raise ValueError("agent_id must be an integer")
    if agent_id not in allowed:
        ctx.log("warn", f"mobile run_action refused: agent {agent_id} is "
                        f"not in the allowlist")
        raise ValueError("agent is not allowlisted for mobile")
    name = _clip(str(body.get("name") or f"mobile:{action}"), 120)
    ok, detail = ctx.tasks_submit(agent_id, name,
                                  {"act": action, "params": params})
    if not ok:
        raise ValueError(_clip(detail, 120))
    ctx.log("info", f"mobile run_action '{action}' as agent {agent_id}: "
                    f"{_clip(detail, 100)}")
    ctx.event_emit("custom.tarelgo.mobile.run",
                   {"action": action, "agent_id": agent_id, "name": name})


# --------------------------------------------------------------- actions
def action_mobile_catalog(params, run_ctx=None):
    """Catalogue summary: version, groups, mobile-visible action ids.

    The FULL schema lives in catalog.json (the app fetches it separately);
    this action proves the catalogue loads and validates in-kernel and is
    the ready-made payload for the kernel's future External Agent Door."""
    if CTX is None:
        return False, "mobile-bridge is not loaded"
    try:
        catalog, mobile = _load_catalog()
    except (ValueError, OSError) as exc:
        return False, f"catalog invalid: {_clip(exc, 120)}"
    global _CATALOG
    _CATALOG = catalog
    summary = {
        "ok": True,
        "catalog_version": catalog.get("catalog_version"),
        "groups": [g.get("id") for g in catalog.get("groups") or []],
        "mobile_actions": mobile,
        "counts": {
            "groups": len(catalog.get("groups") or []),
            "actions": len(catalog.get("actions") or []),
            "mobile_visible": len(mobile),
        },
    }
    CTX.event_emit("custom.tarelgo.mobile.summary",
                   {"kind": "catalog", "version": summary["catalog_version"]})
    return True, json.dumps(summary, ensure_ascii=False)


def action_mobile_hitl_queue(params, run_ctx=None):
    """Pending approvals as phone cards: id, agent, clipped prompt, age."""
    if CTX is None:
        return False, "mobile-bridge is not loaded"
    clip = _int_cfg("mobile_prompt_clip", 160)
    clip = max(40, min(400, clip))
    try:
        pending = CTX.approvals_pending() or []
    except Exception as exc:  # noqa: BLE001 — one card shape for every error
        return False, f"approvals unavailable: {_clip(exc, 120)}"
    cards = []
    for row in pending:
        created = str(row.get("created_at") or "")
        cards.append({
            "id": row.get("id"),
            "agent_name": _clip(row.get("agent_name") or "", 60),
            "prompt": _clip(row.get("prompt") or "", clip),
            "created_at": created,
            "expires_at": str(row.get("expires_at") or ""),
            "age_min": _age_minutes(created),
        })
    result = {
        "ok": True,
        "pending": len(cards),
        "cards": cards,
        "hint": "verdicts: POST /api/v1/approvals/{id}/verdict (OAuth) or "
                "the mobile-bridge ingest door (hitl_resolve)",
    }
    return True, json.dumps(result, ensure_ascii=False)


def action_mobile_summary(params, run_ctx=None):
    """One-call home-screen snapshot: pride roster + pending approvals."""
    if CTX is None:
        return False, "mobile-bridge is not loaded"
    clip = _int_cfg("mobile_prompt_clip", 160)
    agents = []
    try:
        for row in CTX.pride_list() or []:
            agents.append({
                "id": row.get("id"),
                "name": _clip(row.get("name") or "", 60),
                "breed": _clip(row.get("breed") or "", 40),
                "status": _clip(row.get("status") or "", 20),
                "active_tasks": row.get("active_tasks"),
            })
    except Exception as exc:  # noqa: BLE001 — degraded roster is a warning
        CTX.log("warn", f"pride roster unavailable: {_clip(exc, 120)}")
    pending = []
    try:
        pending = CTX.approvals_pending() or []
    except Exception as exc:  # noqa: BLE001 — same: warn, never crash
        CTX.log("warn", f"approvals unavailable: {_clip(exc, 120)}")
    cards = []
    for row in pending:
        cards.append({
            "id": row.get("id"),
            "agent_name": _clip(row.get("agent_name") or "", 60),
            "prompt": _clip(row.get("prompt") or "", max(40, min(400, clip))),
            "expires_at": str(row.get("expires_at") or ""),
        })
    catalog_version = (_CATALOG or {}).get("catalog_version") or "unknown"
    result = {
        "ok": True,
        "catalog_version": catalog_version,
        "agents": agents,
        "approvals_pending": len(cards),
        "approval_cards": cards,
    }
    CTX.event_emit("custom.tarelgo.mobile.summary",
                   {"kind": "home", "agents": len(agents),
                    "pending": len(cards)})
    return True, json.dumps(result, ensure_ascii=False)
