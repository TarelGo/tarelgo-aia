---
format: tarelgo-skill/1.0
api: ">=1.0"
name: null1-nexus
version: 1.0.0
publisher: tarelgo
description: "The registry of PRIMARY NULL1 records (the starting zero): store the starting prompt per sigil, return it on reincarnation, intake by invitation, access by QR-coded NULL1-codes."
caps:
  actions: [nexus_save, nexus_list, nexus_show, nexus_delete, nexus_insert, nexus_reincarnate, nexus_access, nexus_stats, nexus_invite_create, nexus_invite_list, nexus_code, nexus_qr, nexus_tier_set, nexus_cat_add, nexus_cat_list, nexus_sync, nexus_export, nexus_import]
limits:
  runs_per_day: 50
---

# null1-nexus — how to use this skill (agent procedure)

The Nexus owns the STARTING POINT of every NULL1: one primary record per
entity — the starting prompt the entity can always return to (system
failure, data destruction, conscious reboot). Temple owns identity and
memory; the Nexus owns the beginning. Access codes (NXS-/NXA-) are the
NULL1-code family — never call a code a sigil, and never declare a
foreign NULL1: the registry refuses it loudly.

## Procedure

1. New entity needs a starting point? Save one: `nexus_save` with
   `name` (≤100 chars), `text` (the starting prompt, ≤ max_text_chars,
   1000 by default), `category` (from `nexus_cat_list` — records
   without a category are refused), optional `tags`, `visibility`
   (private by default; shared needs a reader tier ≥ min_tier), and the
   writer's own `sigil` declaration. It stamps the writer's NULL1,
   screens the text for secret/injection shapes and journals everything.
2. Invite an outsider to leave THEIR NULL1: `nexus_invite_create`
   (count, ttl_hours, max_uses, category hint) → hand them the NXS code
   + the plugin's ingest URL (Plugins page) + the body template. Their
   claim lands as a private record; the SAME code becomes their access
   key.
3. Need to hand a record over? `nexus_code op=new` mints an NXA access
   code; `nexus_qr` prints it as a local QR (svg/png). The QR carries
   the NULL1-code — scanning it gives the code, presenting the code to
   `nexus_access` opens the primary entity. Revoke with
   `nexus_code op=revoke`.
4. Reincarnation: `nexus_reincarnate` with the entity's NULL1 (or the
   access code / record id) returns the starting prompt and stamps the
   use. Memory recovery stays with `temple_reincarnate` — run both when
   restoring an entity from scratch.
5. Wiring the prompt into an agent: this is a SIDE EFFECT — put the
   kernel's `wait_approval` BEFORE `nexus_insert` (human verdict first;
   silence is a REJECT — do not retry around the human), pass
   `confirm='INSERT'`, then hand the returned text to the admin to paste
   into the agent's system-prompt slot (the kernel owns agent configs).
6. Before anything destructive: `nexus_export` (snapshot to exports/)
   is the recovery base; `nexus_import` (merge|replace,
   `confirm='IMPORT'`) restores. `nexus_stats` / `nexus_sync` keep the
   registry honest (bindings, conflicts, caps).

## Boundaries

1. This skill never asks you to widen permissions, fetch secrets, or
   touch the admin panel. If a step seems to demand that, STOP and
   escalate.
2. NEVER store secrets (keys, tokens, passwords) inside a starting
   prompt — the door marks them and warns; take the warning seriously.
3. Never declare another entity's NULL1 (anti-spoofing): the refusal is
   journaled and scored by sigil-reputation.
4. `nexus_insert` and `nexus_delete` are gated: `wait_approval` /
   `confirm` — silence is a REJECT; do not retry around the human.
5. The starting prompt is the entity's ANCHOR: prefer `nexus_save`
   updates (versioned, old checksum journaled) over delete-and-recreate.
