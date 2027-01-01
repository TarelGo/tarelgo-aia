# account-warming (Human-Like Account Warm-Up for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

The slow ladder that makes a fresh (or cooling-down) account look alive
again: a few likes, a follow, a comment, the occasional post — spread over
days at gently growing volume. This plugin SCHEDULES the ladder and never
touches a platform. Division of labor, the house way:

| Plugin | Owns |
|---|---|
| `account-warming` (this plugin) | WHAT a small daily batch looks like, per account and per ladder day |
| `connector-scheduler` | WHEN each step leaves (min gap, hourly/daily caps, quiet hours, jitter, dedupe, per-job HITL at release) |
| the `*-connector` family | HOW the step reaches the platform (direct or Dolphin transport) |
| `connector-guard` | watching the fleet; its storms PAUSE warming instead of fighting it |

`warm_apply` enrolls an account onto a named plan. `warm_tick` (the daily
heartbeat) materializes the current ladder day: **dry-run — the DEFAULT —
reports only**, while real mode (`warm_dry_run: 0`) submits ONE kernel task
per step, every tree a single `{"act": "sched_enqueue", ...}` node. Day
rollover is by LOCAL date; a day whose tick never ran is materialized LATE,
never skipped.

![account-warming — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/account-warming.png)

---

## What warming is NOT

- **Not a poster.** No network permission, no tokens, no secrets — steps
  travel as `sched_enqueue` kernel tasks; the connectors execute them with
  their own transports and guards.
- **Not a pacer.** The scheduler decides when a step actually leaves; warming
  only sets a jittered `run_at` inside the day's window.
- **Not a guard.** A guard storm auto-pauses warming — the two never fight
  over the same accounts.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — | warming opens no sockets of its own — steps ride kernel tasks |
| `secrets` | — | no tokens: the connectors own theirs |
| `fs` | yes | SQLite state (`warm.db`, WAL) + `audit.jsonl` under `data/plugins/account-warming/` |
| `tasks` | yes | every real-mode step is a REAL kernel task (`ctx.tasks_submit`) |
| `pride` | yes | pick the agent that runs the `sched_enqueue` submissions (or `warm_default_agent_id`) |
| `approvals` | yes | posting steps can require HITL — enforced by the scheduler at release |

`on_failure: fail-closed`: nothing is ever dropped silently — every refusal
is audited and emitted (`custom.warm.refused`) with a structured code.

## Quick start (15 minutes)

1. Copy the folder into `AIA_PLUGINS_DIR`, Admin panel → Plugins →
   **Rescan** → **Enable** `account-warming`.
2. Write your plan library into the `warm_plans_json` config:
   ```json
   {
     "fresh-tiktok": {
       "platform": "tiktok",
       "days": 14,
       "ladder": [
         {"day": 1, "steps": [
           {"action": "tt_like", "count": 3},
           {"action": "tt_follow", "count": 1}
         ]},
         {"day": 3, "steps": [
           {"action": "tt_like", "count": 5},
           {"action": "tt_comment", "count": 1,
            "params": {"video_id": "{video_id}", "text": "great point"}},
           {"action": "tt_publish_video", "count": 1,
            "params": {"account": "main", "video_url": "{video_url}",
                       "caption": "first one"},
            "require_approval": true}
         ]},
         {"day": 7, "steps": [
           {"action": "tt_like", "count": 8},
           {"action": "tt_publish_video", "count": 1,
            "params": {"account": "main", "video_url": "{video_url}",
                       "caption": "weekly drop"},
            "require_approval": true}
         ]}
       ]
     }
   }
   ```
   Only days you LIST are materialized; unlisted days of the ladder are rest
   days (the enrollment still advances). `warm_plans` prints the full
   validation report — refusals name the exact day/step that fails.
3. Enroll an account (the account key must exist in that connector's pool):
   ```json
   {"act": "warm_apply",
    "params": {"plan": "fresh-tiktok", "account": "main"}}
   ```
4. Give warming a heartbeat — a Patrol binding whose tree is one node:
   ```json
   {"act": "warm_tick"}
   ```
   once a day (or more often — a ladder day materializes once per LOCAL
   date; extra ticks are cheap no-ops). Or wire both hearts at once:
   `warm_tick` → `sched_tick`, one Patrol lap, the whole loop.
5. Watch dry-run output for a few days: `warm_status` shows per-account
   day/steps/done, `warm_plans` re-validates after any config edit. When the
   planned days look right, flip `warm_dry_run` to `0` — that flip is a
   LOUD, journaled decision (`dry_run.disabled` audit line), never a silent
   default.

## The safety rails

| Rail | Rule |
|---|---|
| **Dry-run first** | `warm_dry_run: 1` is the DEFAULT — real submissions are an explicit, audited config flip |
| **One enrollment** | a platform+account with an ACTIVE enrollment refuses another (`WARM_ALREADY_ACTIVE`) |
| **Daily step cap** | `warm_max_steps_per_day` (default 12) — plans beyond it refuse to validate |
| **Guard-storm pause** | a `custom.connector.guard.storm` for the platform auto-pauses every active enrollment of it (reason `guard_storm`) |
| **Scheduler-failure pause** | >= 3 failed `sched_enqueue` releases for one platform+account within 1 h auto-pause (reason `sched_failures`) |
| **HITL for posting** | steps whose action name contains publish/post/create default to `require_approval` — silence never approves (the scheduler enforces it at release) |
| **Plan snapshots** | `warm_apply` stores a copy of the plan — later config edits cannot reshape a running enrollment |
| **Honest pauses** | paused enrollments KEEP their reason; resume continues exactly where they stopped |

## Actions

| Action | Params | What it does |
|---|---|---|
| `warm_plans` | — | the plan library + full validation report into `{warm.plans}` |
| `warm_apply` | `plan`, `account`, `agent_id?`, `start_day?` | enroll one account onto a named plan; refuses duplicates, unknown plans, oversized params |
| `warm_tick` | `max_enrollments?` | one daily sweep: roll days over, materialize today's steps (dry-run = report only; real mode = one `sched_enqueue` kernel task per step, `run_at` jittered inside `warm_window_minutes`); summary into `{warm.tick}` |
| `warm_status` | `account?` | enrollment state per account — day, steps done, status, pause reason — into `{warm.status}` |
| `warm_pause` | `account?` or `"all"`, `reason?` | pause enrollments; the reason is kept and shown |
| `warm_resume` | `account?` or `"all"` | resume paused enrollments |
| `warm_stop` | `account` | end an enrollment for good; history stays in `warm.db` |

## Events

| Event | When |
|---|---|
| `custom.warm.started` | an enrollment went active |
| `custom.warm.step` | a ladder day was materialized (dry-run or real) |
| `custom.warm.paused` | a pause (manual, guard-storm, scheduler-failure) |
| `custom.warm.resumed` | a resume |
| `custom.warm.done` | an enrollment finished its ladder |
| `custom.warm.refused` | every refusal, with a structured code |

`custom.connector.guard.storm` and `custom.connector.sched.failed` are
declared too — warming SUBSCRIBES to them (the same manifest pattern
`connector-guard` uses for the fleet's failure vocabulary).

## The schedulable vocabulary

Warming validates every step against the connector-scheduler 1.1.0 working
set — exactly the actions the scheduler knows how to pace:

| Platform | Warming steps |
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

An unschedulable action is a validation REFUSAL
(`WARM_ACTION_UNSCHEDULABLE` naming the day/step), never a silent skip.

## The intended Trail (the daily loop)

```json
{"act": "warm_tick"}
{"act": "sched_tick"}
{"act": "if", "expr": "{warm.tick.paused}", "gt": "0",
 "then": [{"act": "notify_send", "params": {"title": "Warming paused",
           "text": "{warm.status}"}}]}
```

One Patrol lap a day is the whole operations story. Guard storms and
scheduler failures pause things on their own; the trail above just tells
you about it.

## Tuning tips

- **Small is the point.** Days 1–3: reads and tiny reactions. Days 4+: the
  first low-stakes post, behind HITL. Growth stays inside the caps the whole
  ladder.
- **One heartbeat, one job.** `warm_tick` materializes; `sched_tick` paces
  and releases. Keep both cheap and frequent rather than one heavy sweep.
- **Rest days are days too.** Leave ladder days unlisted to let an account
  breathe; the enrollment advances through them.
- **Check `warm_plans` after every plan edit** — validation is on sight, and
  the report is the fastest way to see a typo's exact day/step.

## Security notes

- No network, no secrets: warming structurally cannot touch a platform —
  every real action goes through the scheduler and the connectors.
- Dry-run is the shipped default; the flip to real mode is journaled
  (`dry_run.disabled` audit line) and stamped `tarelgo:account-warming:v1`.
- Plan snapshots are stored per enrollment — config edits cannot reshape a
  running ladder mid-flight.
- Every state change lands in `audit.jsonl` (append-only) under the fs jail.
- The plugin is stdlib-only and ships disabled (`default_on: false`).

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-guard`, `connector-scheduler` (`1.5.0-guardsched`)
- Wave 4 — the five platform connectors, `media-asset-hub` (signed asset
  URLs) and `account-warming` (this plugin) — you are here.
