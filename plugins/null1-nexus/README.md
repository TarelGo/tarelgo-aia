# null1-nexus — the Registry of PRIMARY NULL1 Records (the "starting zero")

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

NULL1 Nexus keeps, for every NULL1 in the ecosystem, the **starting
prompt**: the primary setting snapshot the entity can always return to —
after a system failure, data destruction, or a conscious reboot. Temple
3.x owns the **identity** (it issues NULL1s and stamps every memory
movement); the Nexus owns the **starting point** and its
categorization. The two never import each other — the event bus is the
only contract.

```
NULL1 (identity, temple-issued)          NXS-/NXA- (NULL1-code, nexus-minted)
      │  custom.temple.sigil                    │  QR payload
      ▼                                         ▼
 records: starting prompt                nexus_access → the primary entity
 + category + tags + visibility          (by invitation → claim → QR)
```

## The naming (the NULL1 convention)

- The machine field is `sigil`, the VALUE is always `NULL1-…`
  (temple 3.x: Crockford Base32, 25 symbols + mod-37 check). Everything
  a human sees says NULL1.
- **NULL1-codes** (access tokens) are `NXS-…` (an invitation to claim)
  and `NXA-…` (an access code of a record) — same check-character
  discipline, a DIFFERENT prefix on purpose: a code must never pass for
  a temple-issued sigil, and a sigil must never open a record.

## What the Nexus does

1. **The registry.** One bounded SQLite deck (`nexus.db`, fs jail):
   records (name, starting prompt ≤ `max_text_chars` — 1000 by default,
   a REQUIRED category, tags, visibility private|shared, version,
   soft delete), the category directory, access codes, invitations,
   per-sigil `$NULL1` balances, an identity cache learned from the bus,
   and the operation journal (`sigil → operation → time`, bounded FIFO).
   Records are never auto-evicted — the cap refuses loudly instead.
2. **The identity discipline (anti-spoofing, temple 3.1 style).** Every
   operation is stamped with the writer's sigil; the sigil is validated
   OFFLINE (same Crockford + mod-37 algorithm, no imports, no DB); a
   declaration that contradicts the identity the bus already knows is
   refused loudly → `custom.nexus.denied` + `custom.temple.denied`
   (sigil-reputation scores the minus; sigil-directory already knows the
   entity).
3. **The ecosystem sync (per the TZ §5).** On save / bind the Nexus
   publishes the `custom.temple.sigil` event family so
   **sigil-directory** catalogs the entity passively and
   **sigil-reputation** scores it (`store`/`export` = plus, denial =
   minus); `nexus_sync` stamps records with `agent_id`/class from that
   identity stream and reports binding conflicts.
4. **Intake by invitation.** The admin mints `NXS` claim codes
   (`nexus_invite_create`: TTL, max uses, category hint). The invitee
   POSTs their NULL1 — the primary snapshot of their AI agent's starting
   setting — through the kernel's ingest door
   (`POST /ingest/null1-nexus`, body JSON
   `{"claim": "NXS-…", "name": "…", "text": "…", "agent_ref": "…"}`).
   On a successful claim **the same NXS code becomes the access code**
   of the new record — the claimant already holds it, no callbacks, no
   address collection. Open mode (claims without an invite) ships OFF
   and is day-capped when enabled.
5. **The QR.** `nexus_qr` prints the NULL1-code as a local SVG/PNG QR
   (vendored `_segno`, BSD, zero dependencies, zero network; regular QR,
   error level `m`). Payload = the code itself (or
   `<public_base_url>/ingest/null1-nexus?access=<code>` when the admin
   set a base URL). Scan it → present the code to `nexus_access` → the
   primary entity answers. Failed attempts count; 25 in a row lock the
   code.
6. **Reincarnation.** `nexus_reincarnate` returns the starting prompt by
   NULL1 / access code / record id and stamps `last_used_at` (=
   `custom.temple.export`, reputation plus). `temple_reincarnate`
   restores the memory; the Nexus restores the STARTING SETTING.
7. **Insert with a human.** Putting the starting prompt into the
   system-prompt slot is a side effect: the trail puts the kernel's
   `wait_approval` BEFORE `nexus_insert`; `confirm='INSERT'` is still
   required, the action hands over the ready text, stamps
   `last_used_at`, and journals the insert (`custom.nexus.insert` with
   the sigil column in security-audit).
8. **Tiers (`$NULL1`, the tarelgo-gate ladder 10/100/1000).** A local
   balance per sigil gates SHARED records (`min_tier`): reader below the
   tier sees metadata only. Baseline on first touch (10), small capped
   daily accrual (store/reincarnate = +1), deliberate grants via
   `nexus_tier_set`. Wallet integration is reserved — the ladder is
   already honest and audited.
9. **Recovery.** `nexus_export` freezes records + categories + balances
   (NEVER codes/invites) into `exports/`; `nexus_import` restores them
   (merge|replace, `confirm='IMPORT'`), re-screens every text (the
   memory-guard duty at the registry door), keeps `created_at`, and asks
   for fresh access codes.

## Actions (18)

| Action | Reads/Writes | What |
|---|---|---|
| `nexus_save` | write | create/update a record (sigil stamp, anti-spoofing, category check, secret/injection screen) |
| `nexus_list` | read | metadata list — filters category/tag/sigil/visibility/q/since/until, sort, pagination (never the texts) |
| `nexus_show` | read | full record — private: owner sigil or access code; shared: reader tier |
| `nexus_delete` | write | soft delete (`confirm='DELETE'`), tombstone, codes disabled |
| `nexus_insert` | side-effect | starting prompt → system-prompt slot (`wait_approval` FIRST, then `confirm='INSERT'`) |
| `nexus_reincarnate` | read | THE return point: starting prompt by NULL1 / code / record id |
| `nexus_access` | read | open a record by NULL1-code (NXS/NXA or full QR payload); fails counted, lock at 25 |
| `nexus_stats` | read | health: records by category/class/visibility, claims, codes, tiers, caps |
| `nexus_invite_create` | write | mint NXS invitation codes (count, TTL, max uses, category hint) |
| `nexus_invite_list` | read | invitations overview (active / claimed / exhausted / expired) |
| `nexus_code` | write | `op=new` — mint an NXA access code; `op=revoke` — revoke one |
| `nexus_qr` | read | QR (svg/png) with the NULL1-code sewn in — local, offline |
| `nexus_tier_set` | write | `$NULL1` balance grant (no value = show balance/tier) |
| `nexus_cat_add` | write | add a category to the directory |
| `nexus_cat_list` | read | the category directory (+ record counts) |
| `nexus_sync` | read | reconcile record bindings with the identity cache, report conflicts |
| `nexus_export` | read | snapshot → `exports/` (records + categories + balances) |
| `nexus_import` | write | restore a snapshot (merge|replace, `confirm='IMPORT'`) |

## Permissions

| Permission | Why |
|---|---|
| `fs: true` | the deck, snapshots and QR files live in the fs jail `data/plugins/null1-nexus/` |
| `ingest: true` | the PUBLIC intake door (claim codes; body ≤ 64 KB, ≤ 500 deliveries/day by the kernel, own caps on top) |
| network / secrets | **none** — the Nexus never talks to the network; QR is local |

Config keys (Plugins page, each with a tooltip): `max_text_chars` (1000),
`max_records` (5000), `max_journal` (20000), `claim_ttl_hours` (72),
`claims_open_mode` (0 = invitation only), `claims_per_day` (50),
`claim_default_category` (identity), `tier_default_balance` (10),
`tier_daily_accrual` (5), `shared_default_min_tier` (10),
`screen_secrets` (1), `qr_error_level` (m), `qr_scale` (6),
`qr_border` (4), `public_base_url` (empty = the QR carries the bare
NULL1-code).

## Events

Publishes: `custom.nexus.save / delete / insert / reincarnate / claim /
denied / sync` (its own family) AND the `custom.temple.sigil /
store / export / denied` family per the TZ §5 — with a `source:
null1-nexus` marker, so sigil-directory catalogs entities passively,
sigil-reputation scores them, security-audit 1.3.1 journals the family
with the top-level `sigil` column. Subscribes: `custom.temple.sigil`
(the identity channel; conflicts are journaled, never silently
overwritten).

## The trail flow (the whole loop)

```json
{"act": "nexus_invite_create", "params": {"count": 1, "max_uses": 1,
        "category": "identity", "note": "friend's agent"}}
{"act": "wait_approval", "params": {"prompt": "Insert the NULL1 primary
        into the system-prompt slot?", "via": "telegram"}}
{"act": "nexus_insert", "params": {"sigil": "{text}", "agent_id": "worker_01",
        "confirm": "INSERT"}}
{"act": "nexus_qr", "params": {"record_id": "…", "format": "png"}}
{"act": "nexus_reincarnate", "params": {"sigil": "NULL1-…"}}
```

## Security posture

- **Secrets in starting prompts are forbidden**: the door screen marks
  secret-shaped text (AWS/Slack/GitHub/JWT/bearer/private keys/password
  fields), the record carries `secret_risk`, the save answers with a
  loud warning; injection-shaped text is flagged the same way. The
  guard plugins (prompt-injection-guard, dlp-redaction, memory-guard)
  keep wrapping live traffic — the Nexus screens its own door.
- **No network, no secrets**: the manifest declares neither; QR and
  snapshots are local files in the fs jail.
- **Bounded everything**: records cap (refuses, never evicts), journal
  FIFO cap, claims day-cap in open mode, code lock after 25 failures,
  daily accrual cap.
- **Honest limits (v1)**: the writer's sigil declaration is trusted
  against the identity cache (same in-process trust model as temple
  3.1 — no wallet signatures yet, integration reserved); tiers are a
  local ledger, not an external balance; the ingest door always answers
  `{ok: true}`, so the claimant learns their access rights from the
  code they already hold (documented in the invitation text).

## Tests

`python3 tests/test_null1_nexus.py` from the repo root (standalone, no
kernel): the manifest, save/show/list/delete, the category discipline,
anti-spoofing refusals + reputation events, secret/injection screening,
tiers and shared gating, invitations (TTL/max uses/open mode), the claim
intake through the ingest door, access codes (mint/revoke/lock), the QR
payload round-trip with finder-pattern checks, insert gates,
reincarnation stamps, export/import recovery, bounds and never-raises.
