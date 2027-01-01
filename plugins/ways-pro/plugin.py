# Copyright (c) 2026 TarelGo. License: MIT.

"""ways-pro — TarelGo Ways Pro, the Ways Hub actions (v1.3.0).

Ships INSTALLED and DISABLED (default_on: false), exactly like the other
federation plugins: the owner enables it on the Plugins page. On load it
registers real actions over the aia.ways core:

  ways_status   — the Ways card: doors state, client counts, quotas
  ways_invite   — issue a one-shot invitation (kind, redirect_uri, scopes)
                  — the token is returned once; HITL = this action call
  ways_clients  — list external clients (tgw_, kind, status, usage)
  ways_revoke   — kill-switch: client + keys + token families (P3-16)
  ways_ledger   — usage ledger of ways calls (tokens, latency, via)
  ways_test     — validate the route table config (data-only; the LLM
                  router part stays dormant until routes are configured)

The provider_select hook stays silent (returns None) while no routes are
configured: the built-in OR-chain answers. Everything dangerous is
sandboxed away from tgw_ callers at the kernel door (allowlist).
"""

MARKER = "ways-v1.3"

CTX = None


def on_load(ctx):
    global CTX
    CTX = ctx
    ctx.log("info", "ways-pro loaded (Ways Hub v1.3 core present)")


def on_unload(ctx):
    if CTX is not None:
        ctx.log("info", "ways-pro unloaded")


def hook_provider_select(payload):
    """Plugin API 2.1 decision point. Dormant while the admin has not
    configured named routes: return None (no pin, no fallbacks) so the
    built-in provider OR-chain serves the call."""
    return None


def _cfg(key: str) -> str:
    if CTX is None:
        return ""
    try:
        return CTX.config(key) or ""     # ctx.config(key) — the declared-key reader
    except Exception:  # noqa: BLE001 — undeclared key means empty
        return ""


def action_ways_status(params, run_ctx):
    from aia import ways
    s = ways.status()
    out = {
        "ok": True,
        "ways_version": ways.WAYS_VERSION,
        "enabled": s.get("enabled"),
        "doors": "open" if s.get("network_open") else "closed",
        "reason": s.get("reason", ""),
        "clients": f"{s.get('active_count', 0)} active / {s.get('clients_count', 0)} total",
        "invitations_pending": s.get("invitations_pending", 0),
        "max_calls_day": s.get("max_calls_day"),
        "routes_configured": bool(_cfg("ways_routes_json")),
    }
    return True, out


def action_ways_invite(params, run_ctx):
    from aia import ways
    params = params or {}
    try:
        inv = ways.create_invitation(
            str(params.get("kind") or ""),
            redirect_uri=str(params.get("redirect_uri") or ""),
            scopes=params.get("scopes") or None,
            display_name=str(params.get("display_name") or ""),
            created_by="plugin:ways-pro")
    except ways.WaysError as exc:
        return False, str(exc)
    return True, {
        "note": "the invitation token is shown once — deliver it over a secure channel",
        "kind": inv["kind"],
        "invitation": inv["invitation"],
        "expires_in_hours": inv["expires_in_hours"],
        "scopes": inv["scopes"],
    }


def action_ways_clients(params, run_ctx):
    from aia import ways
    params = params or {}
    status = str(params.get("status") or "") or None
    out = []
    for c in ways.clients(status):
        out.append({
            "tgw": c["tgw"], "kind": c["kind"], "status": c["status"],
            "scopes": c["scopes"], "calls_today": c["calls_today"],
            "calls_total": c["calls_total"], "keys_active": c["keys_active"],
            "last_seen": c["last_seen"],
        })
    return True, {"count": len(out), "clients": out}


def action_ways_revoke(params, run_ctx):
    from aia import ways
    params = params or {}
    tgw = str(params.get("tgw") or "")
    if not tgw:
        return False, "tgw required"
    try:
        res = ways.revoke_grant(tgw, by="plugin:ways-pro",
                                reason=str(params.get("reason") or "revoked via action"))
    except ways.WaysError as exc:
        return False, str(exc)
    return True, res


def action_ways_ledger(params, run_ctx):
    from aia import db
    params = params or {}
    limit = max(1, min(int(params.get("limit") or 20), 100))
    rows = db.q("SELECT ts,from_ref,action,via,status,latency_ms FROM ledger "
                "WHERE action LIKE 'ways.%' ORDER BY id DESC LIMIT ?", [limit])
    return True, {"count": len(rows),
                  "entries": [dict(r) for r in rows],
                  "note": "via=direct|gate_ai_proxy per the Ecosystem Connector"}


def action_ways_test(params, run_ctx):
    """Data-only route-table validation (the LLM router stays dormant
    until routes are configured; no network is dialed from this action)."""
    import json as _json
    raw = _cfg("ways_routes_json")
    if not raw:
        return True, {"ok": True, "routes": 0,
                      "note": "no routes configured — provider_select stays silent, "
                              "the built-in OR-chain answers"}
    try:
        routes = _json.loads(raw)
        if not isinstance(routes, list):
            raise ValueError("routes must be a JSON list")
        names = []
        for r in routes:
            if not isinstance(r, dict) or not r.get("name") or not r.get("base_url"):
                raise ValueError("every route needs name + base_url")
            names.append(r["name"])
        dup = len(names) != len(set(names))
        return True, {"ok": not dup, "routes": len(routes),
                      "names": names, "duplicate_names": dup}
    except ValueError as exc:
        return False, f"route table invalid: {exc}"
