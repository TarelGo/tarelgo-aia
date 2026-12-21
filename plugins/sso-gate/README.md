# sso-gate 1.0 — the instance-side receiver of the Nest SSO

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The Nest control plane issues a self-contained SSO JWT (HS256, 60 s TTL,
one-time jti) when the owner presses **Open**. This plugin is the
INSTANCE-side receiver: the token arrives through the kernel's public
ingest door (`POST /ingest/sso-gate?key=…`), gets verified AGAIN
independently (fail-closed), and the grant is recorded in the plugin's
own fs-jailed ledger — the instance holds a verifiable SSO audit trail
even when Nest is down.

## Permissions

| Permission | Declared | Used for |
|---|---|---|
| `fs` | true | the bounded SQLite grant ledger `data/plugins/sso-gate/sso.db` (jti = replay guard) |
| `ingest` | true | the inbound door `POST /ingest/sso-gate` (the kernel authenticates the per-plugin key) |
| `secrets` | `nest_sso_key` | explicit fallback when the provisioning env is absent |
| `network` | — | none: verification is offline, the JWT is self-contained |

Config keys (admin-editable, tooltips in the panel): `sso_key_env` (the
env var holding the Nest signing key — Nest writes `NEST_SSO_KEY` into
the instance `.env` at provisioning, so the default is zero-setup),
`allowed_slug` (hard-bind this instance to one slug), `max_grants`
(ledger cap, oldest pruned).

## Verification order (fail-closed, every step loud)

1. key present (`NEST_SSO_KEY` env → secret `nest_sso_key`) — no key: refuse;
2. HS256 signature (alg-pinned) — forged: refuse;
3. `exp` — expired: refuse;
4. `slug` claim vs `allowed_slug` — foreign: refuse;
5. `jti` one-time INSERT into the ledger — replay: refuse.

Accepted → a `grants` row + `custom.sso.login` event (sub, slug, null1,
jti, exp) + a `log` line; refused → `custom.sso.denied` + the hook RAISES
(the kernel door answers 500 to the caller, nothing is half-accepted).

## Actions

- `sso_verify` — offline verdict on one token (signature/exp/slug/ledger
  shape) WITHOUT burning the jti;
- `sso_grants` — the recent accepted logins (who, when, slug, exp).

## Wiring it to Nest (one time)

Copy the full ingest URL (with the key) from the instance's Plugins page
into Nest: dashboard → Limits card → "SSO ingest URL" → `PUT
/settings/instance`. Nest's SSO landing then auto-POSTs every token here.

## Events

`custom.sso.login`, `custom.sso.denied` — security-audit subscribes and
the trail lands in the instance's flight recorder.

## Example

Call `sso_verify` from a Trail node (the action description: Offline verification of one SSO JWT (signature/exp/slug/jti ledger) — returns the verdict, does NOT grant).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "sso_verify", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 2 action(s) and
`CHANGELOG.md` for the version history.
