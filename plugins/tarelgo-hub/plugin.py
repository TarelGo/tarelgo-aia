# Copyright (c) 2026 TarelGo. License: MIT.

"""tarelgo-hub — TarelGo Hub / Federation actions for Action Trees (v1.2.1).

Thin read-mostly bridge: the federation + hub logic lives in the kernel
(aia/federation.py, aia/hub.py, aia/hub_client.py); the plugin only exposes
it as Action Tree nodes so patrols and AIKI tasks can react to federation
events (e.g. "if the ledger breaks, notify the admin").

v1.2.1 (the graceful-degradation wave): hub_health renders the kernel's
hub health indicator — fresh (the hub answers) / stale (working on the
local cache, last verified HH:MM) / unavailable (no verified data at all).
Pairs with the kernel events federation.stale / federation.unavailable /
federation.revoked (patrols can subscribe via their manifests).

Ships disabled (TGF: tarelgo-hub is installed-disabled until the operator
turns the network on). No network permission of its own: hub calls run in
the kernel through the hub client; the plugin never holds secrets.
"""
from aia import federation

try:  # hub_client may be absent on a node that never pulled 1.2.0 in
    from aia import hub_client
except Exception:  # pragma: no cover
    hub_client = None

CTX = None  # captured in on_load (the net-doctor pattern)


def on_load(ctx):
    global CTX
    CTX = ctx
    state = federation.membership_state()
    label = state.get("federation_name") or "Local only"
    ctx.log("info", f"[tarelgo-hub] loaded — node {state.get('tga')} ({label}, mode={state.get('mode')})")


def on_unload(ctx):
    ctx.log("info", "[tarelgo-hub] unloaded — federation state untouched")


def _ok(text):
    if CTX:
        CTX.log("info", f"[tarelgo-hub] {text}")
    return True, text


def action_hub_status(params, run_ctx):
    state = federation.membership_state()
    lines = [
        f"node: {state.get('tga')} (mode={state.get('mode')})",
        f"hub role: {state.get('hub_role')}",
        f"membership: {state.get('state')}",
        f"ledger hash chain: {'OK' if federation.ledger_verify() else 'BROKEN'}",
        f"network doors: {'open' if federation.network_enabled() else 'closed'}",
    ]
    if state.get("state") == "joined":
        lines += [f"federation: {state.get('federation_name')} ({state.get('tgf')})",
                  f"role: {state.get('role')} · status: {state.get('status')}",
                  f"members: {state.get('members_count')}"]
    return _ok(" | ".join(lines))


def action_hub_federation_info(params, run_ctx):
    fed = federation.local_federation() or federation.joined_federation()
    if not fed:
        return False, "this node does not host or belong to any federation"
    lines = [f"name: {fed['federation_name']}", f"tgf_: {fed['tgf']}",
             f"core: {fed['federation_core_tga']}",
             f"hosted here: {'yes' if fed['is_local'] else 'no (remote hub)'}",
             f"renamed once: {'yes' if fed['rename_locked'] else 'no'}"]
    return _ok(" | ".join(lines))


def action_hub_members(params, run_ctx):
    state = federation.membership_state()
    if state.get("state") != "joined":
        return False, "not a member of any federation"
    detailed = _cfg_key("include_details") == "1"
    if not detailed:
        return _ok(f"members: {state.get('members_count')}")
    rows = [" | ".join(f"{m['member_id']} {m['role']}/{m['status']} "
                       f"(seen: {m.get('last_seen') or 'never'})")
            for m in state.get("members", [])]
    return _ok(f"{state.get('members_count')} member(s): " + "; ".join(rows))


def _cfg_key(key, default="0"):
    try:
        return str(CTX.config(key) if CTX else default) or default
    except Exception:
        return default


def action_hub_discovery_refresh(params, run_ctx):
    if hub_client is None:
        return False, "hub client unavailable on this node"
    try:
        doc = hub_client.discovery(force=True)
    except hub_client.HubError as exc:
        return False, f"discovery failed ({exc.code}): {exc.message}"
    fed = doc.get("federation") or {}
    return _ok(f"discovery ok: {fed.get('federation_name')} "
               f"({fed.get('tgf')}) — {doc.get('members_count', 0)} member(s)")


def action_hub_health(params, run_ctx):
    """The federation freshness indicator: fresh / stale / unavailable +
    the "last verified HH:MM" stamp (kernel 1.3.3 graceful degradation)."""
    if hub_client is None:
        return False, "hub client unavailable on this node"
    try:
        health = hub_client.health_state()
    except Exception as exc:  # noqa: BLE001 — an indicator must never fail a run
        return False, f"hub_health failed: {exc}"
    state = health.get("state", "unknown")
    stamp = health.get("last_verified_hhmm") or health.get("last_verified") or ""
    tail = (f" (last verified {stamp})" if stamp else "")
    err = f" — last error: {health.get('last_error')}" if health.get("last_error") else ""
    text = {"fresh": f"Federation: fresh — the hub answers{err}",
            "stale": f"Federation: stale — the hub is unreachable, working on "
                     f"the local cache{tail}{err}",
            "unavailable": f"Federation: unavailable — no verified hub data at "
                           f"all{err}",
            "local_only": "Federation: local only — this node does not belong "
                          "to a federation"}.get(state, f"Federation: {state}")
    return _ok(text + f" | ttl {health.get('ttl_sec')}s")


def action_hub_heartbeat(params, run_ctx):
    if hub_client is None:
        return False, "hub client unavailable on this node"
    try:
        body = hub_client.heartbeat()
    except hub_client.HubError as exc:
        return False, f"heartbeat failed ({exc.code}): {exc.message}"
    if not body:
        return False, "not joined to any remote hub — nothing to heartbeat"
    return _ok(f"heartbeat ok — {body.get('federation_name')} answered, "
               f"{body.get('members_count')} member(s)")
