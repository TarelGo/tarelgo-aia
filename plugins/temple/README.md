# Temple 3.1.0 — memory, the Temple and reincarnation

**Version:** 3.2.1 · **License:** MIT · **Author:** TarelGo

**Temple — the memory & reincarnation plugin of TarelGo AIA.** In 3.0
Discourse is crossed with the Temple to the maximum — strictly over the API:
the forum is the durable canonical memory (the "Temple"), the local
SQLite+FTS5 is the instant cache and index, and a write-behind queue makes
stores fast and outage-proof. Every entity gets ONE global NULL1 sigil.
The kernel is untouched.

> Carriers are still a choice: **sqlite** (default, zero external
> dependencies), **discourse** (v3 is built around it) and **remote**
> (your own endpoint per `TEMPLE_REMOTE_API.md`, fail-closed).

---

## What's new in 3.1 (THE SIGIL ECOSYSTEM)

### 0. The NULL1 naming convention — fixed for the whole pack

**Inside — `sigil`, outside — NULL1.** The field in code, API, DB, actions
(`temple_sigil_*`, the `sigils` table, `payload.meta.sigil`) — `sigil`;
the value is always `NULL1-…`. Everything a human sees — panel, errors,
reports, docs — says **NULL1**: "invalid NULL1: check the
NULL1-XXXXX-… format", "unknown NULL1: …" — never "invalid sigil".
Machine error names in the audit also lead with null1: `null1_mismatch`,
`invalid_null1_*`. The old v3.0 field name (`agent_sigil`) is read and
mapped to `sigil` on the fly — old data is not lost.

### 1. Anti-spoofing: the writer's NULL1 declaration

`temple_store` / `temple_put` accept a `sigil` declaration — and REFUSE a
foreign NULL1: nobody writes memory under somebody else's identity. The
refusal is loud: an audit record with the error name `null1_mismatch` +
the **`custom.temple.denied`** bus event (picked up by security-audit 1.2).
The key part: every `custom.temple.*` bus event now carries a `sigil` field
(the writer's NULL1 value) — the whole ecosystem below keys on it.

### 2. The ecosystem: dlp-redaction 1.1, security-audit 1.2, new plugins

- **dlp-redaction 1.1** — per-sigil DLP policies: the `sigil_policies`
  config (`{"NULL1-…": {"mode": "strict", "block_threshold": "3"}}`) — a
  mode floor / threshold for a specific NULL1 via its declaration; a broken
  declaration falls loudly to the global policy ("invalid NULL1"), and
  Temple refuses it anyway.
- **security-audit 1.2** — a `sigil` column on every security-journal line
  (the NULL1 lifted to the top — search/filter/hash-chain without unpacking
  data) + a subscription to `custom.temple.denied`.
- **sigil-directory** (a new plugin) — the white pages: a catalog of
  entities (sigil ↔ agent_id ↔ class, store/denial counters, first/last
  seen) built PASSIVELY from bus events — zero polling, zero extra calls.
- **sigil-reputation** (a new plugin) — the trust ledger: good
  (store/export) versus bad (quarantine/leak/denied) → clean/watch/flagged/
  trusted verdicts + a half-life for the patrol. It observes, never decides.

---

## What's new in 3.0 (THE DISCOURSE SYNTHESIS)

### 1. NULL1 sigils — the identity layer

`NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C` — 25 Crockford Base32 symbols
+ a check character (mod-37, weights 2ⁱ). Issued **once** per entity,
idempotently; the class follows the agent's breed from the kernel:
**AIA → PRM, AIKI → HNT, NEURO → ADV**, the rest — `sigil_class_default`
(EXT). No new entities are spawned: the sigil is an "alias" over the real
`agent_id`.

| Action | What it does |
|---|---|
| `temple_sigil_issue` | issue a sigil (agent_id + class; a repeat call returns the same one) |
| `temple_sigil_resolve` | agent_id → NULL1 |
| `temple_sigil_lookup` | NULL1 → agent_id, class, node (TGA) |
| `temple_sigil_validate` | format + check character (offline) |

The sigil travels everywhere: `payload.meta.sigil` in every fragment (v3.0
called the field `agent_sigil` — mapped on read), a `sigil` field in every
recall hit, `sigil` in every audit record and bus event, and in the **title
of the agent's topic** on Discourse:
`Memory Temple: <agent> · NULL1-…` (the legacy phrase "Memory Temple:
<agent>" stays a substring — old phrase-searches keep finding v3 topics).

### 2. Two storage tiers — and Discourse wins

| Tier | What | Role | Source of truth |
|---|---|---|---|
| Discourse | the Temple category, a topic per agent (real Discourse tags), post-fragments | durable "Temple", survives moves | yes |
| SQLite | `temple_index.db` (the hot FTS5 index) + `temple.db` (canonical envelopes when driver=sqlite) | cache + instant recall | no — derived |

- The agent's topic is created with **real Discourse tags** (`temple`,
  `agent-…`, `class-…`, `null1-…`); when tagging is off on the forum — a
  quiet retry without tags.
- `auto_provision_category=true` — Temple **creates the Temple category
  itself** via `POST /categories.json` (when category_id is empty).
- `temple_ping` checks Temple health over the API: the keeper's existence
  (`GET /u/:username.json`) and the category's (`GET /c/:id/show.json`).
- Privacy: private — a PM to the keeper; shared — explicit opt-in only,
  with DLP + HITL. On a conflict Discourse wins, the cache is rewritten.

### 3. The sync queue (write-behind) — speed and resilience

- `temple_put/store` writes into the local index **instantly** and right
  away carries the envelope to Discourse; a transient failure (transport,
  429, 5xx — after the built-in backoff retries) parks the envelope in the
  **sync_queue** and the action answers ok ("queued") — the write is not
  lost.
- Delivery: `temple_sync {direction: push}` or simply **temple_patrol**
  (the retry in Patrol); the budget per pass — `sync_flush_budget` (10),
  exponential backoff 30 s × 2^attempts (cap 1 h), a hard 4xx — an honest
  **dead-letter** (visible in `temple_sync_status`).
- `temple_sync_status` — pending/dead, the next retry, the last delivery,
  an error sample.
- `async_write=false` restores v2 behavior (a forum failure = a loud
  refusal).
- Reading: recall answers from FTS5 instantly; for an agent with an empty
  cache a TTL guard (`cache_ttl_sec`, 300 s) gates the topic resync from
  the Temple, and the result is cached back.

### 4. Leak prevention

- **DLP+PII before the write**: secrets (keys, tokens, `Bearer …`) and PII
  (emails, phone numbers, Telegram handles, private IPs, card numbers with
  a Luhn check) are scrubbed before they reach ANY carrier. `redact_pii` is
  the PII toggle; secrets redaction never turns off.
- **The leak guard — the final net before egress**: the plugin's own
  credentials (`discourse_api_key`, `remote_token`) and private keys never
  reach the Temple in any form — a trip loudly refuses the write and lands
  in the audit + the `custom.temple.leak` event.
- Secrets live only in the kernel's Fernet store (decrypted per call) —
  memory carries references, never values.
- A SHA-256 checksum of every fragment: a mismatch on read/resync →
  **quarantine**, not memory. Injection screening of shared fragments + the
  UNTRUSTED_DATA frame around foreign output.
- HITL: export, shared writes, the replace import, the Pyre, Reincarnate,
  UNBIND — silence = REJECT.
- **Audit**: every store/forget/export/import/quarantine/sync/leak —
  a JSONL journal + a bus event; `security-audit` (since 3.0) subscribes to
  all `custom.temple.*` and writes them into its security journal (who,
  sigil, topic_id/post_id, outcome).

### 5. The rituals — all in place (v2 → unchanged by contract)

The Vow (immutable fragments), the Pyre (secure erase), the Chronicle
(version history), Confession, Invocation, Offering, Lineage, Repentance,
Vigil, the Wanderer (TTL), Patrol (housekeeping), Snapshot (the glacier of
PRIMARY memory with a checksummed manifest and a TGID), **Reincarnate** —
reset the agent to its primary memory; `all_aiki:true` — the whole AIKI
pride under an AIA leader in one approved call. On a fresh instance the
snapshot is pulled from the Temple (Discourse) first — reincarnation
survives a VPS move.

---

## Minimal VPS footprint

One SQLite file, streaming JSONL journals, bounded LIMITs, a budgeted queue
with a cooldown. **No threads, daemons or background processes** — the AIA
kernel RAM budget (150–200 MB) is untouched. Pauses between posts and TTL
caches keep the Discourse rate-limit and CPU happy.

## Compatibility with TarelGo Gate / Gate AI

Checked and settled: **orthogonal**. TarelGo Gate — token-gated access
(JWT, tiers by $TARELGO balance); Gate AI (on Gate's roadmap) — OAuth 2.0
SSO for Discourse, a **browser** session layer. Temple works with
server-side API keys (`Api-Key`/`User-Api-Key`) — Gate's SSO layer does not
cross it: both can sit on the same forum. A future integration point: a
Gate AI JWT claim can carry the NULL1 sigil — the Temple contract will not
need to change.

---

## Config (plugin.yaml, the key ones)

`driver` (sqlite | discourse | remote) · `sigils` · `sigil_class_default` ·
`async_write` · `sync_flush_budget` · `sync_cooldown_sec` · `cache_ttl_sec` ·
`redaction` · `redact_pii` · `leak_guard` · `auto_provision_category` ·
`temple_category_name` · `base_url` · `auth_mode` · `category_id` ·
`keeper_username` · `mode` · limits (`max_fragment_kb`,
`max_fragments_per_agent`, `batch_size`, `max_import_items`).

Switching an ALREADY USED carrier on the fly is forbidden — the only door:
`temple_migrate {to: …, purge?: true}` (ids/versions/checksums kept).

## Quick start (tree)

```json
{
  "op": "THEN",
  "items": [
    {"act": "temple_sigil_issue", "params": {"agent_id": "2"}},
    {"act": "temple_put", "params": {"kind": "fact", "key": "language",
                                     "value": "ru"}},
    {"act": "temple_recall", "params": {"q": "{text}", "agent_id": "2"}},
    {"act": "temple_sync", "params": {"direction": "both"}},
    {"act": "temple_patrol", "params": {}}
  ]
}
```

Examples: `examples/temple-sync-and-sigils.json` (v3 sync and sigils),
`examples/temple-reincarnation.json`, `examples/temple-night-sleep.json`.

## Bus events

`custom.temple.store` · `.forget` · `.export` · `.import` · `.quarantine`
· `.consolidate` · **`.sync`** · **`.leak`** · **`.sigil`** ·
**`.denied`** (3.1 — a refused write: a foreign NULL1 declaration, foreign
memory) — since 3.0 security-audit picks all of them into its security
journal; the `sigil` (the writer's NULL1) rides in every event payload.

## Tests

```bash
PYTHONPATH=<a tarelgo-aia clone> python3 -m pytest plugins/temple/tests/ -q
# 71 passed: legacy v1 behavior, the v2 driver wave, the v3 synthesis,
# the NULL1 convention and v3.1 anti-spoofing
```

An integration run against REAL Discourse (the full cycle: put → a post in
the Temple category → recall from Discourse → forget → snapshot →
reincarnate on a clean instance; write-behind: down → pending → delivered;
checksums; NULL1 in tags; a security-audit journal without secrets) — one
command:

```bash
docker compose -f docker-compose.test.yml up --abort-on-container-exit test
```

Compose stack and scenario: `docker-compose.test.yml` at the repository root
+ `tests/test_temple_integration_discourse.py` (without env it SKIPs
politely; the CI job `integration-discourse` — continue-on-error).
