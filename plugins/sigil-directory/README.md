# sigil-directory — NULL1 Directory (the white pages of the pride)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Every entity of TarelGo AIA carries ONE global identifier — its NULL1
(`NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C`, Crockford Base32 + a mod-37
check character), issued exactly once by [temple](../temple). The directory
answers the question the panel and your trees keep asking: **who is
NULL1-K7M2Q-…?** — agent_id, class (PRM / HNT / ADV / EXT / SQD / TRL),
when it was first and last seen, how many memory writes it made, how many
writes were refused.

It is a PASSIVE catalog: it subscribes to the temple event bus and never
makes a network call, never polls, never asks Temple for anything.

| Event it listens to | What it records |
|---|---|
| `custom.temple.sigil` | the identity: sigil ↔ agent_id ↔ class (upsert, idempotent) |
| `custom.temple.store` | `stores +1`, `last_seen` refreshed |
| `custom.temple.import` | `imports +1` (a snapshot restored) |
| `custom.temple.denied` | `denials +1` — a refused write (foreign NULL1 declaration, cross-agent lock) |

## Actions

| Action | Answers | Notes |
|---|---|---|
| `sigil_dir_list` | The catalog: filters `class` (PRM/HNT/ADV/EXT/SQD/TRL) and `q` (substring over agent_id / NULL1), sorted by last activity | `{…entries[]}` |
| `sigil_dir_show` | One row — by `sigil` or by `agent_id` | unknown NULL1 refuses with a NULL1-led message |
| `sigil_dir_stats` | How many entities, by class, total signals, the cap | patrol-friendly |
| `sigil_dir_forget` | Hide one row — `confirm: "FORGET"` required | hiding an observer row forgets nothing: NULL1 uniqueness lives in Temple |
| `sigil_dir_export` | JSON snapshot into the fs-jailed `exports/` | key `sigil`, value always `NULL1-…` |

## The naming rule (the NULL1 convention, same as temple)

Inside the code/API/DB the **field** is `sigil` and the **value** is always
`NULL1-…`. Everything a human sees — panel text, action descriptions,
errors, reports — says **NULL1** (`unknown NULL1: …`, never `invalid
sigil`). Action names keep the stable `sigil_*` family for API stability;
the UI speaks NULL1.

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` (empty, on purpose) | Zero network. The directory is a pure observer. |
| `secrets` | none | Nothing to hide — it stores no credentials. |
| `fs` | true | One SQLite file (`directory.db`) in the private data dir + JSON exports. |
| `config` | 1 field | `max_entries` — the catalog cap (default 5000). |

## Honest scope

- The directory **observes and never decides**: it does not issue NULL1s
  (Temple's `sigils` table is the single source of uniqueness), does not
  block, does not mute. For reputation see [sigil-reputation](../sigil-reputation).
- It only records entities Temple already identified: if Temple runs with
  `sigils: false`, the catalog stays empty — by design.
- Bounded storage: over the cap, quiet entries (no signals) are evicted
  first, then the oldest by `last_seen`. Entries with signals outlive idle
  ones.
- Fail-open: a broken directory never breaks the emitter or the bus.

## Enable

Admin panel → **Settings → Plugins** → enable `sigil-directory`. Works
out of the box next to temple 3.1 (no keys, no endpoints). For patrol
trees: `sigil_dir_stats` → `sigil_dir_list` → publish the summary where
your humans read it.

## Example

Call `sigil_dir_list` from a Trail node (the action description: Catalog of NULL1 entities: filters class (PRM|HNT|ADV|EXT|SQD|TRL) and q (by agent_id/NULL1), sorted by last activity).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "sigil_dir_list", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 5 action(s) and
`CHANGELOG.md` for the version history.
