# connector-scheduler (Anti-Burst Posting Queue for TarelGo AIA)

**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

The queue that sits **between your trails and the connectors**. A trail can
fire `fb_post` / `ig_publish` / `tt_publish_video` / `reels_publish` at
machine speed — which is exactly how a pool of accounts gets flagged,
throttled and banned. This plugin takes the intent (`sched_enqueue`), holds
it in a durable queue, and releases it **when the pacing rules say so**:

- **per-account minimum gap** (default 15 min between posts of one account),
- **per-platform hourly cap** (default 6/h across all accounts),
- **per-account daily cap** (default 24/day, defers to tomorrow 00:05),
- **quiet hours** (e.g. `23:00-07:00`, overnight windows work),
- **jitter** (default up to 45 s — releases never look machine-precise),
- **dedupe** — an identical pending job refuses the enqueue (a second copy
  would double-post); an identical completed job skips quietly,
- **optional per-job HITL** (`require_approval: true`) — the approval is
  requested when the job becomes due; silence counts as REJECT,
- **retries with backoff** for failed jobs, then an honest `failed`,
- **queue cap** (default 500) — a looping tree cannot fill the disk.

Every release is a **REAL kernel task** (`{"act": "<connector action>",
"params": {...}}` submitted through `ctx.tasks_submit`) — the Journal
carries the full trace, and the kernel's own guards (kill switch, quotas,
HITL pauses inside the tree) stay exactly where they are.

![connector-scheduler — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/connector-scheduler.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — | the scheduler opens no sockets of its own; releases ride kernel tasks |
| `secrets` | — | no tokens: the connectors own theirs |
| `fs` | yes | SQLite queue (`queue.db`, WAL) + `audit.jsonl` under `data/plugins/connector-scheduler/` |
| `tasks` | yes | each release is a REAL kernel task (`ctx.tasks_submit`) |
| `pride` | yes | pick the running agent that executes releases (or set `sched_default_agent_id`) |
| `approvals` | yes | optional per-job HITL via the kernel approval primitive |

`on_failure: fail-closed`: a crashed queue is a loud queue — it never
half-releases a job silently.

## Quick start (10 minutes)

1. Copy the folder into `AIA_PLUGINS_DIR`, Admin panel → Plugins →
   **Rescan** → **Enable** `connector-scheduler`.
2. Set the working agent: `sched_default_agent_id` (or leave empty to use
   the first active AIKI worker).
3. Enqueue your first paced post from any trail:
   ```json
   {"act": "sched_enqueue",
    "params": {
      "platform": "instagram",
      "account": "main",
      "action": "ig_publish",
      "params": {"account": "main", "media_type": "photo",
                 "image_url": "https://cdn.example.com/shot.jpg",
                 "caption": "Good morning"},
      "run_at": "+2h"
    }}
   ```
4. Give the queue a heartbeat — a Patrol binding whose tree is one node:
   ```json
   {"act": "sched_tick"}
   ```
   every 5 minutes. (Or set `sched_auto_tick: 1` and Patrol is optional.)
5. Watch it: `sched_queue` lists rows, `sched_stats` shows counters and
   the next release time; every state change also lands on the event bus
   (`custom.connector.sched.*`) and in `audit.jsonl`.

## `run_at` — the user-friendly formats

| Value | Meaning |
|---|---|
| *(empty)* | as soon as the pacing ladder allows |
| `+30m`, `+2h`, `+1d` | relative to now |
| `18:45` | today at 18:45 server-local (tomorrow if already past) |
| `2027-01-05 09:30` | absolute local time (`T` also works: `2027-01-05T09:30`) |
| `1796412300` | raw epoch (milliseconds accepted) |

## The pacing ladder (release time)

A due job passes through, in order — the first rule that says "wait"
defers the job and the reason lands on the event bus:

1. **Quiet hours** — wait for the window to end (+ jitter);
2. **Platform hourly cap** — wait for the next top-of-hour;
3. **Account daily cap** — wait for tomorrow 00:05;
4. **Per-account minimum gap** — wait until `last release + gap + jitter`.

Deferrals are honest: the row keeps `pending` with a new `not_before`,
`last_error` carries the reason, and `custom.connector.sched.deferred`
fires. Nothing is ever dropped silently.

## Actions

| Action | Params | What it does |
|---|---|---|
| `sched_enqueue` | `platform`, `action`, `params`, `account?`, `run_at?`, `priority?`, `group?`, `require_approval?`, `max_attempts?`, `dedupe_key?` | store one paced intent; refuses on unknown platform/action, oversized params, full queue or an identical pending job |
| `sched_tick` | `max_jobs?` | one sweep: finalize in-flight → settle approvals → release due jobs through the ladder → prune; summary into `{sched.tick}` |
| `sched_queue` | `status?`, `platform?`, `limit?` | queue rows (newest first) into `{sched.queue}` |
| `sched_cancel` | `id?` or `group?` | cancel pending/awaiting-approval jobs; an awaiting approval is also resolved as REJECTED (`by=connector-scheduler:cancel`) |
| `sched_stats` | — | counters per status, releases today per platform, next release, active caps into `{sched.stats}` |

## The default working set

| Platform | Actions schedulable by default |
|---|---|
| `facebook` | `fb_post`, `fb_reply`, `fb_send_message` |
| `instagram` | `ig_publish`, `ig_reply_comment`, `ig_send_dm`, `ig_hide_comment`, `ig_delete_comment` |
| `tiktok` | `tt_publish_video`, `tt_publish_photo`, `tt_comment`, `tt_like`, `tt_unlike`, `tt_follow`, `tt_unfollow` |
| `reels` | `reels_publish`, `reels_reply_comment`, `reels_like`, `reels_unlike`, `reels_hide_comment`, `reels_delete_comment` |
| `youtube` | `yt_publish_video`, `yt_reply_comment`, `yt_post_comment`, `yt_set_moderation` |
| `threads` | `th_publish`, `th_reply`, `th_hide` |
| `x` | `x_publish`, `x_reply`, `x_like`, `x_unlike`, `x_retweet`, `x_unretweet`, `x_follow`, `x_unfollow`, `x_delete_post` |
| `pinterest` | `pin_create`, `pin_delete` |
| `linkedin` | `li_post`, `li_post_org`, `li_comment`, `li_post_delete` |
| `dolphin` | `dolphin_start`, `dolphin_stop`, `dolphin_profile_create` |

`sched_allow_actions` widens (`"fb_metrics, ig_hashtag_search"`) or narrows
it; `"*"` allows any action name — the kernel still validates every tree at
release, so a typo fails loudly in the Journal, not silently in the queue.
For irreversible steps (`dolphin_delete`, or any post you must sign off)
add `require_approval: true` per job.

## Events

| Event | When |
|---|---|
| `custom.connector.sched.enqueued` | a job entered the queue |
| `custom.connector.sched.deferred` | pacing moved a job (carries the reason) or a retry was scheduled |
| `custom.connector.sched.approval_requested` | a `require_approval` job became due |
| `custom.connector.sched.released` | the job became a real kernel task |
| `custom.connector.sched.done` | the kernel run finished `ok` |
| `custom.connector.sched.failed` | the job exhausted its retries |
| `custom.connector.sched.cancelled` | by admin, or approval rejected / expired |

## The intended Trail (a paced cross-post)

```json
{"act": "sched_enqueue", "params": {"platform": "facebook", "account": "main",
        "action": "fb_post", "params": {"text": "{text}"},
        "run_at": "10:00", "group": "morning-drop"}}
{"act": "sched_enqueue", "params": {"platform": "instagram", "account": "main",
        "action": "ig_publish", "require_approval": true,
        "params": {"account": "main", "media_type": "photo",
                   "image_url": "{image_url}", "caption": "{text}"},
        "run_at": "10:15", "group": "morning-drop"}}
{"act": "sched_stats"}
```

Both land in the queue with a `morning-drop` group tag; `sched_cancel
{group: "morning-drop"}` wipes the whole drop with one action if the
content changes.

## Tuning tips

- **Start strict, then relax.** Defaults (15 min gap, 6/h, 24/day) are
  deliberately conservative for a warm account pool; raise the caps only
  for accounts with history.
- **One tick per Patrol lap** is the calmest heartbeat; the queue does the
  pacing, Patrol does the clock.
- **Approval gates are per job**, not per queue — mix approved and
  autonomous drops freely.
- **A release was refused by the kernel** (kill switch, daily task cap,
  inactive agent)? The job stays pending with the kernel's words in
  `last_error` and retries in 2 minutes — nothing is lost.
- **The tick budget is 15 s** (kernel actions get ~20 s): a busy queue
  releases a few jobs per tick and the rest wait for the next lap — by
  design, bursting is the enemy.

## Security notes

- The queue is SQLite (WAL) inside the fs jail; params are capped at 8 KB
  and stored verbatim — the connectors scrub their own tokens.
- Dedupe fingerprints are content hashes, never tokens.
- Every enqueue, release, defer, retry, approval and cancel is stamped
  `tarelgo:connector-scheduler:v1` in `audit.jsonl` (append-only).
- Silence never approves: an expired approval cancels the job, like every
  HITL door in AIA.
- The plugin is stdlib-only and ships disabled (`default_on: false`).

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler` (this plugin, 1.0) and `connector-guard`
  (the fleet watchdog) (`1.5.0-guardsched`).
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`,
  `pinterest-connector`, `linkedin-connector`, `media-asset-hub` and
  `account-warming` (`1.6.0-wave4`); this plugin ships as **1.1.0** — the
  five new platforms join the default working set, so the whole wave-4
  fleet is schedulable out of the box.
