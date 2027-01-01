# ways-pro — the Ways Hub actions (AIA 1.3.0)

**Version:** 1.3.0 · **License:** MIT · **Author:** TarelGo

External participants (`tgw_`) of the TarelGo Federation. **Ships installed
and disabled** — enable it on the Plugins page.

## What it gives you (Action Tree actions)

| Action | What it does |
|---|---|
| `ways_status` | Ways card: doors state, client counts, quotas, routes configured |
| `ways_invite` | Issue a one-shot steward invitation (`kind`, `redirect_uri`, `scopes`) — the token is shown ONCE |
| `ways_clients` | List external clients: `tgw_`, kind, status, scopes, usage, active keys |
| `ways_revoke` | Kill-switch: revoke a grant (client + every key + every token family, ledger + revocations row) |
| `ways_ledger` | Usage ledger of ways calls (latency, `via=direct\|gate_ai_proxy`) |
| `ways_test` | Validate the route-table config (data-only, no network) |

## How a tgw_ is born (§7: invitation/HITL only)

1. The steward (the program owner) issues an invitation — in the panel
   (Federation → Ways Hub) or via `ways_invite`. Kinds:
   `external_client` (plain API consumer), `external_provider` (joins the
   federation as provider), `external_agent` (joins as consumer).
2. The token travels to the external party over a SECURE channel.
3. They redeem it once: `POST /ways/v1/invite/redeem {"invitation": "…"}` →
   `{tgw_, kind, api_key (shown once), kid, scopes}`.
4. Providers/agents become external members of the hosted federation
   automatically (member_kind=external, certificate issued).

## Credentials (both per spec)

- **API keys**: `kid` + `jkt`, TTL (90 d), rotation with a short grace
  window — a SUPERSEDED key used after the window = theft: the whole grant
  is revoked (reuse detection).
- **OAuth 2.1 + PKCE**: S256 only (plain refused), `code_verifier` 43–128,
  code TTL ≤ 10 min, one-shot, `redirect_uri` EXACT match; refresh tokens
  rotate on every use — reuse revokes the WHOLE family.

## The door (sandbox)

`POST /ways/v1/door` with `Authorization: Bearer <api_key|access_token>` and
`X-TarelGo-Via: direct|gate_ai_proxy` (§8; anything else refused). Body:
`{"action": "status|federation.info|federation.members|discovery.read",
"params": {}}`. READ-ONLY allowlist — no fs, no network, no task submission,
no plugin execution is ever reachable by a tgw_. Every call lands in the
ledger with `via` and the masked tgw_. Quotas: 300 calls/day per tgw_
(persistent) + 60/min token bucket (burst 20), both fail-closed.

## Doors

- `GET /.well-known/tarelgo-ways.json` — discovery (opt-in)
- `POST /ways/v1/invite/redeem` — redeem an invitation
- `POST /ways/v1/oauth/authorize` (JSON, agent flow) / `GET …/authorize`
  (302, browser flow) — OAuth 2.1 start
- `POST /ways/v1/oauth/token` — code/verifier + refresh exchange
- `POST /ways/v1/oauth/revoke` — RFC 7009
- `GET /ways/v1/verify/{tgw}` — public verify-URL

All doors answer `503 ways_closed` unless
`TARELGO_FEDERATION_MODE=core` AND `TARELGO_WAYS_HUB_ENABLED=1`.

## Config (`.env`)

`TARELGO_WAYS_HUB_ENABLED=1` (opt-in publication), `TARELGO_WAYS_INVITE_TTL_H`,
`TARELGO_WAYS_APIKEY_TTL_DAYS`, `TARELGO_WAYS_CODE_TTL_SEC`,
`TARELGO_WAYS_ACCESS_TTL_MIN`, `TARELGO_WAYS_REFRESH_TTL_DAYS`,
`TARELGO_WAYS_KEY_GRACE_SEC`, `TARELGO_WAYS_MAX_CALLS_DAY`,
`TARELGO_GATE_AI_PROXY_URL`.

Wire protocol and the security model: [README-WAYS.md](../README-WAYS.md).

## Usage

Enable the plugin on the **Plugins** page, grant the secrets,
then call its actions from a run (action surface declared in
`plugin.yaml`):

```text
ways_status — Ways card: doors state, client counts, quotas, routes_configured.
ways_invite — Issue a one-shot steward invitation (kind, redirect_uri, scopes). The token is shown once.
ways_clients — List external clients: tgw_, kind, status, scopes, usage, keys.
ways_revoke — Kill-switch: revoke a grant (client + keys + token families, ledger record).
ways_ledger — Usage ledger of ways calls: latency, via=direct|gate_ai_proxy.
ways_test — Validate the route table config (data-only; no network dialed).
```
