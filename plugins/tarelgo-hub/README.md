# tarelgo-hub (Plugin API >= 1.2)

**Version:** 1.2.2 · **License:** MIT · **Author:** TarelGo

TarelGo Hub / Federation bridge for Action Trees — the plugin face of the
AIA **1.2.0 Federation Core**. Ships **disabled**: enable it from
**Settings -> Plugins** once the federation network is on
(`TARELGO_FEDERATION_MODE=core`).

## What it does

The federation logic (identity, join handshake, discovery, envelopes,
replay protection) lives in the kernel (`aia/federation.py`,
`aia/hub.py`, `aia/hub_client.py`). This plugin only exposes read-mostly
actions so patrols, AIKI tasks and NEURO agents can react to federation
state:

| Action | Result |
|---|---|
| `hub_status` | node tga_, mode, hub role, membership state, ledger integrity, doors open/closed |
| `hub_federation_info` | name, tgf_, core, hosted-here flag, rename lock |
| `hub_members` | member count; with the `include_details` config = full roster with roles/status/last-seen |
| `hub_discovery_refresh` | force-fetch discovery.json from the upstream hub (30 s min interval respected) |
| `hub_heartbeat` | one signed heartbeat now (error surface: rate_limited, replay, stale_envelope...) |

## Example tree

```json
{
  "op": "THEN",
  "items": [
    {"act": "hub_status", "params": {}},
    {"act": "notify_admin", "params": {"message": "Federation check done"}}
  ]
}
```

## Security

- No `permissions.network`, no secrets, no fs — the plugin cannot move
  federation state by itself; privileged flows (join/leave/rename/reset)
  stay in the admin panel and the loopback Architector doors.
- The kernel signs every heartbeat with the node Ed25519 key; the plugin
  never touches keys.

## Install

Ships bundled with TarelGo AIA 1.2.0 (`plugins/tarelgo-hub/`). Or drop the
folder into your `plugins/` directory and enable it on the Plugins page.

## License

MIT — (c) 2026 TarelGo ecosystem.

## hub_health (v1.2.1 — the graceful-degradation wave)

`hub_health` renders the kernel's federation freshness indicator:
**fresh** (the hub answers) / **stale** (the hub is unreachable — work
continues on the local cache, the text carries the "last verified HH:MM"
stamp) / **unavailable** (no verified hub material at all) /
local-only. Pairs with the kernel events `federation.stale`,
`federation.unavailable`, `federation.revoked` — a patrol tree can
subscribe and notify the admin. The revocation window is documented in
`README-FEDERATION.md` (worst case ~7 min, typically under 2).
