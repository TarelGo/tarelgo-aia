# sigil-reputation — NULL1 Reputation (the trust ledger of the pride)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Temple 3.1 stamps every memory movement with the writer's NULL1 and refuses
a foreign declaration (anti-spoofing). The reputation ledger turns those
bus events into one honest answer: **which NULL1s behave, which are worth a
look** — passively, with zero polling and zero extra API calls.

| Signal | Source events | Effect |
|---|---|---|
| **GOOD** | `custom.temple.store`, `custom.temple.export` | `good +1` — memory written or shared on purpose |
| **BAD** | `custom.temple.quarantine`, `custom.temple.leak`, `custom.temple.denied` | `bad +1` with the reason kept — a tampered fragment, a leak-guard trip, a foreign NULL1 declaration, a cross-agent refusal |
| **IDENTITY** | `custom.temple.sigil` | upsert the row (idempotent, like Temple) |

## Verdicts — recomputed after every signal

| Verdict | When | What it means |
|---|---|---|
| `clean` | default | signals exist, nothing alarming |
| `watch` | `bad >= watch_after_bad` (default 1) | something was refused — worth a glance |
| `flagged` | `bad >= flag_after_bad` (default 3) | a repeat offender — surface it in patrol trees; nothing is blocked by this plugin |
| `trusted` | `bad == 0` and `good >= trust_after_good` (default 100) | a long clean record |

## Actions

| Action | Answers | Notes |
|---|---|---|
| `sigil_rep_show` | One ledger row — by `sigil` or `agent_id`: good/bad, verdict, last bad reason | unknown NULL1 refuses with a NULL1-led message |
| `sigil_rep_top` | The best NULL1s (trusted/clean), sorted by good | `{…entries[]}` |
| `sigil_rep_flagged` | The problems (flagged/watch), sorted by bad | the patrol tree's shortlist |
| `sigil_rep_decay` | Halve the counters (`factor` 0..1, default 0.5), re-evaluate verdicts | an old sin fades — but is never erased silently |
| `sigil_rep_stats` | Counts by verdict, total signals, the thresholds | health for the panel |

## The naming rule (the NULL1 convention, same as temple)

The code/API/DB field is `sigil`, the value is always `NULL1-…`; everything
a human sees says **NULL1**. Action names keep the stable `sigil_*` family
(`sigil_rep_*`); the panel and docs speak NULL1.

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` (empty, on purpose) | Zero network — a pure observer of the bus. |
| `secrets` | none | Nothing to hide. |
| `fs` | true | One SQLite file (`reputation.db`) in the private data dir. |
| `config` | 4 fields | `watch_after_bad`, `flag_after_bad`, `trust_after_good`, `max_entries`. |

## Honest scope

- The ledger **observes and never decides**: it does not block calls, does
  not mute agents, does not issue or revoke NULL1s (Temple owns the sigils
  table). Enforcement stays with the guards; this plugin gives the human
  and the patrol trees the evidence.
- BAD signals are counted on the WRITER's NULL1 (the bus events carry it
  since temple 3.1) — writing under somebody else's identity is refused by
  Temple before any signal is emitted.
- Bounded storage: quiet empty rows evicted first, then clean/watch rows by
  age. Fail-open: a broken ledger never breaks the emitter or the bus.
- Pairs with [sigil-directory](../sigil-directory) (the catalog of WHO a
  NULL1 is) — together they are the identity layer around temple.

## Enable

Admin panel → **Settings → Plugins** → enable `sigil-reputation`. Works out
of the box next to temple 3.1 (no keys, no endpoints). For a weekly patrol:
`sigil_rep_flagged` → `sigil_rep_decay` → publish the summary where your
humans read it.

## Usage

Enable the plugin on the **Plugins** page, grant the secrets,
then call its actions from a run (action surface declared in
`plugin.yaml`):

```text
sigil_rep_show — Реестр одной NULL1: good/bad, вердикт clean|watch|flagged|trusted, последняя причина отказа
sigil_rep_top — Лучшие NULL1 (trusted/clean) по good — кому можно доверять больше
sigil_rep_flagged — Проблемные NULL1 (flagged/watch) по bad — для патрульных деревьев
sigil_rep_decay — Полураспад счётчиков (factor 0..1, default 0.5) с пересчётом вердиктов — для patrol-деревьев
sigil_rep_stats — Здоровье реестра: сколько NULL1 по вердиктам, суммы сигналов, пороги
```
