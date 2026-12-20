# TarelGo AIA 1.2.0 — TarelGo Federation Core + Hub

**One release, three things that now really work:**

1. **Identity (tga_/tgf_/instance_id)** — generated locally on first boot,
   once, forever. Ed25519 node key; the Architector (= the Creator of the
   AIA, the program owner) is the only one who can ever change IDs — via
   `creator.key` (offline) + `TARELGO_CREATOR_UID` + the literal confirm
   phrase, loopback-only.
2. **Federation core** — a node's owner creates a federation
   (`tgf_`, generated `federation_name` with **rename-once**), becomes its
   immutable `federation_core_tga`, issues signed membership certificates,
   keeps an append-only hash-chain ledger.
3. **TarelGo Hub network** — any copy of aia-service anywhere on the
   internet can join another owner's federation through signed handshake
   doors, keep membership alive with signed heartbeats, discover the
   members, verify certificates — and leave at any time (kill-switch).

Implements TGF v2.5 §1–§7, §10–§12 at the 1.2.0 scope (the network slice of
the 2.0.0 plan pulled forward, as approved). `mesh` transport and Ways Hub
(`tgw_`) stay reserved for the later release — refused with 501.

```
 owner of AIA copy #1                      owner of AIA copy #2 (any VPS)
 ┌────────────────────────┐                ┌────────────────────────┐
 │ TarelGo AIA (Hub)      │   join hello   │ TarelGo AIA            │
 │  federation: tgf_XXXX  │◄───────────────│  TARELGO_HUB_JOIN_URL  │
 │  core: tga_YYYY        │   proof (Ed25519 sign of the challenge) │
 │  doors: /hub/v1/*      │───────────────►│  certificate stored    │
 │  discovery.json        │   accept+cert  │  signed heartbeats 60s │
 │  verify-URL, ledger    │◄───────────────│  discovery polling 30s │
 └────────────────────────┘                └────────────────────────┘
```

---

## Files in this package

```
aia/identity.py               ID model, keys, encrypted backups, Architector reset
aia/federation.py             federation data, certificates, ledger hash chain
aia/hub.py                    hub server: handshake, envelopes, replay, rate limits
aia/hub_client.py             hub client: join/leave/heartbeat/discovery
aia/web/routes_federation.py  panel pages + public hub doors (one-line integration)
aia/web/templates/federation.html         the Federation admin page
aia/web/templates/_federation_card.html   dashboard Federation Membership block
aia/web/templates/_identity_card.html     settings Identity block
plugins/tarelgo-hub/          hub actions for Action Trees (ships disabled)
plugins/diagnostics-station/  Station/Radar address book per the spec (ships disabled)
tests/test_federation_v120_unit.py   70 checks (identity/federation/hub)
tests/test_federation_v120_e2e.py    29 checks — TWO real processes over HTTP
tests/test_plugins_v120.py           40 checks — both plugins against a fake ctx
scripts/demo_federation.py           live 2-node demo, see it work in 60 s
INTEGRATION.md                exact merge steps into tarelgo-aia
```

## Deploy: the Hub (federation founder)

`.env` of the copy that will host the federation:

```bash
TARELGO_FEDERATION_MODE=core        # preview = data only, no doors
TARELGO_HUB_ROLE=server             # this copy IS a TarelGo Hub
TARELGO_HUB_BOOTSTRAP_FEDERATION=1  # create the federation on first boot
TARELGO_HUB_ENABLED=1
# optional:
TARELGO_FEDERATION_NAME="TarelGo Federation"   # else generated, rename-once via panel
TARELGO_HUB_TRANSPORT=direct        # relay|mesh — mesh is refused in 1.x (501)
```

Publish it: the doors are public by design —
`https://your-vps/.well-known/tarelgo-hub.json` is the address other owners
join with. Behind a reverse proxy, forward `/hub/*` and
`/.well-known/*` to AIA untouched (the panel stays hidden as before).

Everything is also clickable: **panel → Federation** — create, rename (once!),
inspect members + certificate, download certificate.json, leave, backup
identity. The dashboard gets the **Federation Membership** block; Settings
gets the **Identity** block.

## Join: any other owner (a copy of aia-service on the internet)

`.env` of the joining copy:

```bash
TARELGO_FEDERATION_MODE=core
TARELGO_HUB_JOIN_URL=https://your-vps   # the hub's public address
```

That's it — the node joins at startup: fetches the well-known doc, runs
hello → challenge → **proof** (its Ed25519 key signs the hub's nonce) →
accept, receives its **certificate** (verified against the core pubkey
published in the well-known doc before anything is stored), mirrors the
membership, and keeps a signed heartbeat every 60 s. Joining is also a
button: **panel → Federation → Join federation**.

> Revocation honesty: member certificates are cached locally after
> join; a leave/revocation propagates through the hub within the
> 60-second heartbeat window — a freshly revoked member can stay
> verifiable to peers for up to that window.
>
> **The revocation window in numbers (kernel 1.3.3):** a revoked member
> is rejected by the hub AT MOST after `TARELGO_REVOCATION_CACHE_TTL`
> (default 300 s) of verify-cache age + one heartbeat period (60 s), and
> peers re-check through the hub within `TARELGO_VERIFY_RATE_LIMIT`
> (60/min). Worst case for a peer to SEE the revocation: ~2× heartbeat
> (2 × 60 s = 120 s) + one verify-cache TTL (≤ 300 s) ≈ **up to ~7 min**,
> typically under 2. The client learns its OWN revocation on the first
> rejected heartbeat (403/revoked) and emits `federation.revoked`.

## Graceful degradation: fresh / stale / unavailable (kernel 1.3.3)

The hub being down is a normal VPS event, not an incident — the node
degrades honestly instead of hanging or lying:

| State | Meaning | What the node does |
|---|---|---|
| `fresh` | the hub answered within `TARELGO_FED_CACHE_TTL` (default 600 s) | everything as usual |
| `stale` | the hub is unreachable; the last discovery/certificate cache is served | work continues on the cache, every response carries `_stale: true` + `_last_verified` ("last verified HH:MM"); `federation.stale` fires ONCE on the transition |
| `unavailable` | no verified hub material at all (never joined / no cache) | `federation.unavailable` fires; callers get a loud error, not a hang |

- The indicator lives on **panel → Federation** ("Federation: fresh /
  stale / unavailable · last verified HH:MM") and as the
  `hub_health` Action Tree node (tarelgo-hub 1.2.1).
- When the hub answers again the state returns to `fresh` (journaled).
- `TARELGO_HUB_TRANSPORT=relay` is no longer a silent dead flag: it
  falls back to `direct` with ONE warning per process. `mesh` keeps its
  loud 1.x refusal (HTTP 501).

## The protocol (what the wire looks like)

| Door | Method | Auth | Notes |
|---|---|---|---|
| `/.well-known/tarelgo-hub.json` | GET | none | hub identity, endpoints, core pubkey |
| `/hub/v1/join/hello` | POST | rate limit 10/min burst 5 | returns challenge nonce + terms_hash |
| `/hub/v1/join/proof` | POST | Ed25519(nonce) | challenge is one-shot |
| `/hub/v1/join/accept` | POST | proven challenge | issues the certificate, member=active |
| `/hub/v1/heartbeat` | POST | signed envelope | 60/min burst 20, updates last_seen |
| `/hub/v1/leave` | POST | signed envelope | kill-switch, hub revokes the cert |
| `/hub/v1/discovery.json` | GET | 2/min burst 2 | ETag + 304, min poll interval 30 s |
| `/hub/v1/members/{tga}.json` | GET | 60/min | member + certificate |
| `/hub/v1/verify/{tga}` | GET | 60/min | verify-URL: is this cert valid right now |
| `/hub/v1/mesh` | GET | — | **501** — reserved for the later release |

An envelope is `{version, trace_id, from_tga, to_tga, action, params, ts,
nonce, federation_id, signature}` — Ed25519 over `canonical_json(envelope
minus signature)` (sorted keys, no spaces, UTF-8). Replay protection:
envelopes older than `TARELGO_REPLAY_MAX_AGE=300` s are refused, clock skew
`TARELGO_REPLAY_MAX_SKEW=60` s, and every `(peer, nonce)` is burned into a
persistent `tg_nonce_cache`. Rate limits are token buckets, fail-closed.

Clone detection: a join for a `tga_` that is already an active member with a
**different** `instance_id_hash` → `409 clone_conflict` + ledger record.

## Security model (short form)

- IDs are immutable. `tga_`, `tgf_`, `instance_id` never change by routine
  means; there is no reset button in the UI (TGF §11.2).
- Privileged ID change = **three factors**: the offline `creator.key`
  signature over a one-shot challenge + `TARELGO_CREATOR_UID` + the literal
  phrase `I understand: this changes node identity.` — loopback-only
  endpoints, audited, encrypted backup taken first. Loss of creator.key =
  loss of the ability to change IDs (recovery does not exist, by design).
- `creator.key` and `approval.key` are DIFFERENT keys (P4-1); the server
  stores only the creator **public key** fingerprint (enrolled once via
  loopback).
- Joining trusts-once-then-verifies: the certificate must verify against
  the core pubkey the hub itself published, or the joiner refuses to store it.
- The ledger (`tg_ledger`) is a SHA-256 hash chain
  (`record_hash = sha256(canonical(body) + prev_hash)`); the Federation page
  shows `hash chain OK/BROKEN` live.
- Exactly one `is_default` certificate among active ones (multi-federation
  ready); a second → refused.
- Federation events (create/rename/join/leave/clone) all land in the ledger.

## Plugins

- **tarelgo-hub** — `hub_status`, `hub_federation_info`, `hub_members`,
  `hub_discovery_refresh`, `hub_heartbeat`. Read-mostly; the privileged
  flows stay in the panel/loopback. Ships **disabled**.
- **diagnostics-station** — the Station/Radar from the spec: address book of
  LLM providers, economical pings (min interval 60 s, daily fuse 200,
  TTL cache 300 s, 429 backoff, stop-crank), statuses ok/degraded/down/
  auth_failed/rate_limited/unknown, export/import **without secrets**,
  history + HTML report. Ships **disabled**.

## Tests (all green against the real repo tree)

```bash
python3 tests/test_federation_v120_unit.py   # 70/70 ALL GREEN
python3 tests/test_federation_v120_e2e.py    # 29/29 ALL GREEN (2 real nodes)
python3 tests/test_plugins_v120.py           # 40/40 ALL GREEN
python3 scripts/demo_federation.py           # live 2-node show
```

The e2e suite boots two REAL aia-service copies (separate data dirs) and
drives the whole protocol over real HTTP — join, heartbeat, replay refusal,
rate limits, 501 mesh, leave, panel guard — then verifies both sides' SQLite
state and the ledger chain.

## Environment variables (1.2.0 set)

Kernel 1.3.3 adds: `TARELGO_FED_CACHE_TTL` (the client cache freshness
window, default 600 s — older than this = stale).

| Var | Default | Meaning |
|---|---|---|
| `TARELGO_FEDERATION_MODE` | `preview` | `off` / `preview` (data, no doors) / `core` (network) |
| `TARELGO_HUB_ENABLED` | `1` | master switch for the doors (with mode=core) |
| `TARELGO_HUB_ROLE` | `auto` | `server` (this copy is a hub) / `client` / `auto` |
| `TARELGO_HUB_URL` | — | upstream hub for a client copy |
| `TARELGO_HUB_JOIN_URL` | — | headless join at startup (operator door) |
| `TARELGO_HUB_BOOTSTRAP_FEDERATION` | `0` | create the local federation on first boot |
| `TARELGO_FEDERATION_NAME` | generated | initial name (rename-once still available) |
| `TARELGO_HUB_TRANSPORT` | `direct` | `direct` / `relay`; `mesh` → 501 |
| `TARELGO_REPLAY_MAX_AGE` | `300` | envelope age cap (s) |
| `TARELGO_REPLAY_MAX_SKEW` | `60` | future-ts tolerance (s) |
| `TARELGO_CREATOR_UID` | — | the Architector's UID for the reset procedure |
| `TARELGO_HUB_DRAIN_SEC` | `30` | graceful drain (reserved for relay) |

## What is deliberately NOT in 1.2.0 (per the spec)

- `mesh` transport → 501; Ways Hub / `tgw_` / OAuth-PKCE doors → later
  release (prefix reserved in the ID model).
- Probation/roles beyond core/member/provider/consumer placeholders,
  delta-CRL endpoints, multi-federation arbitration UI, certificate SVG/PDF.
- Cross-federation revocation (`TARELGO_CROSS_FED_REVOKE`).

These stay exactly where the TGF roadmap has them — the 1.2.0 data model
already carries the columns.

## License

MIT — (c) 2026 TarelGo ecosystem.
