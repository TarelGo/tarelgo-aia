# Temple — memory & reincarnation for TarelGo AIA

**Version:** 2.0.0 · **License:** MIT · **Author:** TarelGo

**Your agents' memory lives where you decide: local SQLite by default, the legacy Discourse carrier, or any endpoint you trust.**

Temple is the pride's memory plane and its ritual space. Every agent (AIA
leader, AIKI workers, NEURO specialists) keeps long-term memory here; every
life is restartable. The user freezes an agent's PRIMARY memory into the
inviolable vault (Vow-protected, checksummed, TGID-stamped), and can later
reincarnate the agent back to it — the AIA leader can, in one approved call,
reset every AIKI under it.

```
                  ┌────────────────────────────────────────────┐
                  │  TEMPLE (the smart layer — this plugin)     │
                  │  ranking · Vow · Pyre · Warden · Chronicle  │
                  │  Confession · rituals · HITL · reincarnation│
                  │  Lineage · Offering · Vigil · Wanderer      │
                  └──────────────────────┬─────────────────────┘
                                         │  the dumb 4-op carrier contract
                      ┌──────────────────┼──────────────────────┐
                sqlite (default)   discourse (legacy)     remote (yours)
                FTS5 file, 0 deps  v1.x behavior          PUT /mem, GET /recall
                temple.db          byte-for-byte          DELETE /mem/:id, /ping
```

## The carrier model (v2.0.0)

A carrier is a **dumb warehouse** with four operations — put / scan /
forget / ping (+ set_status, expire) — over one universal representation:
the checksummed payload envelope (`agent_id`, `kind`, `key`, `value`,
`confidence`, `source`, `created_at`, `version`, `visibility` + the v2
`meta` extras). Discourse wraps it in a post, sqlite/remote store it as a
record — **migrate loses nothing**. A new carrier = four functions with
fixed signatures in the CARRIERS registry; nothing else changes.

| Carrier | For whom | What it is | Fail behavior |
|---|---|---|---|
| **sqlite** *(default)* | fresh installs, self-hosters | private FTS5 file `temple.db`, zero external dependencies | disk errors are loud |
| **discourse** *(legacy)* | existing v1.x hosts | the SAME forum carrier as always — one topic per agent, same privacy modes, same payload envelope, 429/5xx respect | missing key refuses to start |
| **remote** *(power users)* | fleet owners | any REST endpoint per [TEMPLE_REMOTE_API.md](TEMPLE_REMOTE_API.md), Bearer token | **fail-closed**: no token → no start; timeout → `memory backend unreachable`; a 401 is never retried silently |

Switching a USED carrier on the fly is **forbidden** — `temple_migrate` is
the only door (payload envelopes travel byte-identical; `purge:true` wipes
the source afterwards). Ranking (0.65·text-match + 0.35·recency) lives IN
THE PLUGIN for every carrier alike — the same data recalls in the same
order on sqlite, discourse and remote (proven by the parity test).

## Primary memory & reincarnation (the reason v2 exists)

```
1. Freeze the primary memory (once, while the agent is young and clean):
   temple_snapshot {agent_id: "AIA Prime", label: "birth"}
   → every live fragment is copied into the vault with immutable:true (the Vow)
   → one checksummed manifest records the set (set_checksum, TGID, count)
   → the FIRST snapshot of an agent becomes its PRIMARY automatically

2. The user resets the leader:
   temple_reincarnate {agent_id: "AIA Prime", confirm: "REINCARNATE"}
   → double confirmation + a blocking HITL approval (silence = REJECT)
   → the current life is ARCHIVED under renamed keys (…:inc1) — never destroyed
   → the saved fragments are replayed (source: reincarnated:birth)
   → incarnation #2 is stamped into every restored fragment + lineage

3. The leader resets its whole team:
   temple_reincarnate {agent_id: "AIA Prime", all_aiki: "true",
                       confirm: "REINCARNATE"}
   → every AIKI of the pride rises back to ITS OWN primary snapshot
```

The vault is the inviolable storage: every copy carries the Vow
(`meta.immutable`), the manifest carries a `set_checksum`, and nothing
inside answers a plain forget/pyre/amend.

## The rituals

| Ritual | Action(s) | What it does |
|---|---|---|
| **Reincarnation** | `temple_snapshot`, `temple_snapshot_list`, `temple_reincarnate` | freeze → vault → reset; double confirm + HITL; the old life archived under renamed keys; `all_aiki:true` resets the whole pride |
| **Forgetting** | `temple_forget` | mark forgotten or delete; Vow fragments refuse until the unbind ritual (confirm `UNBIND` + HITL) |
| **Pyre** (cleansing fire) | `temple_pyre` | secure erase: carrier delete + index delete + sqlite VACUUM; confirm `PYRE` + HITL |
| **Sleep** | `temple_consolidate` | episodes → LLM summarization → summary stored, episodes archived (v1.x behavior preserved) |
| **Warden** | `temple_verify` | checksum walk; broken memory quarantined, never recalled; `deep=true` resyncs the carrier first |
| **Confession** | `temple_confess` | a human-readable report of everything an agent remembers — kinds, dates, sources, Vow marks, vault + archive counts |
| **Chronicle** | `temple_history` | the version trail of a fragment (append-only JSONL, survives carrier switches) |
| **Invocation** | `temple_recall` | ranked recall (top-K) with filters: kind, tags, min confidence, agent |
| **Offering** | `temple_gift` | copy a fragment to another agent ("gifted by …"); needs `allow_cross_agent_write=true`, audited |
| **Lineage** | `temple_lineage` | snapshots, reincarnations, gifts — where the memory comes from |
| **Repentance** | `temple_amend` | correct a fragment in place; version bumps, the previous checksum lands in the Chronicle |
| **Vigil** | `temple_vigil` | the watchlist: stale, soon-expiring, low-confidence fragments |
| **Wanderer** | `temple_put {ttl_seconds}` | ephemeral memory that evaporates on its own (patrol sweeps it) |
| **Sermon** | `temple_store` in shared mode | publish to the shared space — explicit opt-in, DLP, injection screening, HITL (v1.x behavior preserved) |
| **Patrol** | `temple_patrol` | housekeeping for scheduler trees: expire Wanderers + light warden pass |

## Identity: no new entities

Temple reuses what the kernel already has: agents are addressed by their
**real ids** (run_ctx `agent_id`, or the roster for `all_aiki` — resolved
through the public pride contract), and every fragment, snapshot, gift and
lineage record is stamped with the **node TGID** (`tga_…`) from the
`node_tgid` config key (leave empty → one stable local stamp, never a
per-fragment id zoo). Destructive rituals create REAL kernel approvals.

## Configuration

Carrier: `driver` (sqlite | discourse | remote), `remote_url`,
`remote_timeout_sec`, `node_tgid`, ranking: `top_n` / `top_k` /
`recency_half_life_days`, watch: `vigil_stale_days`. The full v1.x privacy
surface is untouched: `mode` (private | agent_category | shared),
`base_url`, `auth_mode`, `category_id`, `keeper_username`,
`allow_cross_agent_write`, DLP `redaction`, `injection_screen`,
`require_hitl_on_export` / `_on_shared` / `_on_replace`, limits
(`max_fragment_kb`, `max_fragments_per_agent`, `max_import_items`,
`batch_size`). Secrets: `discourse_api_key` (legacy), `remote_token`.

**Upgrading from v1.x?** Your memory stays on Discourse untouched; set
`driver: discourse` explicitly (or run `temple_migrate {to: sqlite}` when
you want the zero-dependency local carrier).

## Actions cheat-sheet

```
# v1.x surface (behavior preserved)
temple_store {agent_id?, kind, key, value, confidence?, source?}
temple_retrieve {kind, key, remote?}      temple_list {kind?, status?, rebuild?}
temple_search {query, mode?}              temple_forget {kind, key, mode?, unbind?, confirm?}
temple_consolidate {summary_text?, summary_key?, archive?}
temple_export {kinds?}                    temple_import {source, data|path, mode?, dry_run?}
temple_stats {}                           temple_verify {deep?}

# v2 surface
temple_put {value, kind?, key?, tags?, ttl_seconds?, vow?, agent_id?}
temple_recall {q, kind?, tags?, min_confidence?, agent_id?, k?, top_n?}
temple_ping {}                            temple_migrate {to, purge?}
temple_snapshot {agent_id?, label?, primary?}
temple_snapshot_list {agent_id?}
temple_reincarnate {agent_id?, snapshot_key?, all_aiki?, confirm: "REINCARNATE"}
temple_pyre {kind, key, confirm: "PYRE"}  temple_amend {kind, key, value}
temple_history {kind, key}                temple_confess {agent_id?}
temple_vigil {agent_id?}                  temple_lineage {agent_id?}
temple_gift {agent_id, to_agent, kind, key}
temple_patrol {}
```

Trail examples live in [examples/](examples/): a night sleep
(`temple-night-sleep.json`), a file-based rebirth
(`temple-reincarnation.json`) and the v2 primary-memory reset
(`temple-primary-reset.json`).

## Standalone-ready by construction

The carriers speak one documented contract
([TEMPLE_REMOTE_API.md](TEMPLE_REMOTE_API.md)); a ~100-line stdlib
reference server ships at
[examples/temple_remote_ref.py](examples/temple_remote_ref.py) and a
dependency-free client for external agents at
[temple_client.py](temple_client.py). Splitting Temple out as a standalone
memory server is a packaging step, not a sprint.

Conformance: `tests/test_temple.py` (the v1.x suite, 31 checks — the legacy
surface is byte-compatible) + `tests/test_temple_v2.py` (16 checks —
carriers, fail-closed ladder, parity, the whole rebirth ritual).
