# connector-guard (Connector Fleet Watchdog for TarelGo AIA)

**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

One **fail-safe watchdog** over the whole connector family. Wave 3 of the
connector series gave the pride real posting power (facebook / instagram /
tiktok / reels through direct or Dolphin transports, plus the Dolphin Anty
automation itself) — this plugin is the sentinel that watches all of them
go wrong and says so LOUDLY, while structurally never being able to take a
run down. **1.1** extends the watch to the whole wave-4 fleet
(youtube / threads / x / pinterest / linkedin) and adds **token-expiry
horizons**: the connectors embed `token_expires_at=...` in their pool
cards, the guard parses it and shouts before the token dies, not after.

Three layers of watch, from always-on to opt-in:

| Layer | Cost | What it sees |
|---|---|---|
| **Event bus (passive)** | zero | every `custom.*.refused`, webhook `rejected_*` and kernel `plugin.failed` event of the fleet — counted per connector in a sliding window; refusal **storms** raise alerts |
| **Bridge probes** | loopback GETs | the local bridge sidecars (ports 8078–8086: fb/ig/tt/reels/yt/th/x/pin/li) answer or they don't — optional, loopback-only, refused at load if you aim it anywhere else |
| **Pool sweeps** | real kernel tasks | the connectors' own status actions (`fb_accounts`, `ig_accounts`, `tt_accounts`, `reels_accounts`, `dolphin_status`, `yt_accounts`, `th_accounts`, `x_accounts`, `pin_accounts`, `li_accounts`) run inside the kernel and report pool health back — opt-in, budgeted per day |

Alerts go out through three doors at once: the **event bus** (always),
**notify-hub** (when you name a channel — Telegram / Discord / SMTP /
Discourse DM are its business), and the **audit journal** (always). Noise
is controlled the house way: stable alert keys, a cooldown per key, and a
per-connector **mute** switch for fixing windows.

![connector-guard — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/connector-guard.png)

---

## Why not direct action calls?

The current kernel has no plugin-to-plugin action-call primitive — and the
guard does not pretend otherwise. Its deep probes are submitted as **REAL
kernel tasks** (`ctx.tasks_submit` with a single-action tree, e.g.
`{"act": "fb_accounts", "params": {}}`) and collected asynchronously via
`ctx.tasks_status`. That is the sanctioned path: every probe lands in the
Journal with a full trace, the kernel's own guards (quotas, kill switch)
stay in force, and the guard never holds a connector's secrets itself.

Consequence, by design: probes are **budgeted**. `guard_probe_daily_budget`
(default 30) keeps the guard far below the kernel's
`AIA_PLUGIN_TASKS_PER_DAY` (default 50), so watching the fleet can never
starve your other plugin automations. Passive event counting has no budget
— it is always on, for free.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `127.0.0.1`, `localhost` | bridge health probes only — a non-loopback URL in `guard_bridges_json` is refused, not probed |
| `secrets` | — | the guard stores NO secrets; tokens stay inside the connectors |
| `fs` | yes | `state.json` + `audit.jsonl` under `data/plugins/connector-guard/` |
| `tasks` | yes | pool sweeps and notify deliveries are REAL kernel tasks |
| `pride` | yes | pick a running agent for those tasks (or use `guard_agent_id`) |
| `approvals` | no | the watchdog never approves anything |

`on_failure: fail-open`, no decision hooks: the guard is a pure observer —
a crashed watchdog degrades visibly and never blocks a run.

## Quick start (5 minutes)

1. Copy the folder into `AIA_PLUGINS_DIR` (or `make install` from the pack
   tree), Admin panel → Plugins → **Rescan** → **Enable** `connector-guard`.
2. Optional but recommended: fill `guard_alert_channel` with a channel id
   from your **notify-hub** `channels_json` secret — alerts reach Telegram,
   Discord, email or a Discourse DM without you building any trail.
3. Optional: fill `guard_bridges_json` if you run Dolphin-mode accounts and
   want the local bridges pinged:
   ```json
   [
     {"name": "facebook",  "url": "http://127.0.0.1:8078/health"},
     {"name": "instagram", "url": "http://127.0.0.1:8079/health"},
     {"name": "tiktok",    "url": "http://127.0.0.1:8080/health"},
     {"name": "reels",     "url": "http://127.0.0.1:8081/health"},
     {"name": "youtube",   "url": "http://127.0.0.1:8082/health"},
     {"name": "threads",   "url": "http://127.0.0.1:8083/health"},
     {"name": "x",         "url": "http://127.0.0.1:8084/health"},
     {"name": "pinterest", "url": "http://127.0.0.1:8085/health"},
     {"name": "linkedin",  "url": "http://127.0.0.1:8086/health"}
   ]
   ```
4. Give the fleet a Patrol binding: a task whose tree is a single
   `guard_watch` node, running every 5–15 minutes. That is the whole
   operations story — the tick probes bridges when stale, sweeps pools
   when due, finalizes in-flight probes and re-checks storms.
5. Open the panel's Journal after the first tick — the status line reads
   like `connector-guard: overall ok, fleet: facebook-connector=ok, ...`.

## The health card

`guard_overview` returns the full card (also stored into `{guard}` for
later tree nodes):

```json
{
  "overall": "ok",
  "fleet": {
    "facebook-connector": {
      "health": "ok",
      "events": {"refusals_1h": 0, "webhook_rejects_1h": 0},
      "last_event": "",
      "probe_action": "fb_accounts",
      "sweep": {"state": "ok", "ts": "2026-12-31T09:00:00Z",
                "summary": "pool status action ran clean"},
      "bridge": {"name": "facebook", "ok": true, "status": 200},
      "muted_until": ""
    }
  },
  "probe_budget": {"date": "2026-12-31", "used": 4, "budget": 30},
  "warnings": [],
  "stamp": "tarelgo:connector-guard:v1"
}
```

`health` per connector: `ok` (fresh green sweep) / `quiet` (nothing bad
observed, no sweep yet) / `watch` (some failure events, under threshold) /
`storm` (threshold crossed) / `degraded` (its bridge is down) / `down`
(latest pool probe failed). `overall` is the worst of them.

## Actions

| Action | Params | What it does |
|---|---|---|
| `guard_overview` | — | the full fleet health card into `{guard}` |
| `guard_check` | `probe_pool?` | force fresh bridge probes now; `probe_pool: true` also kicks pool sweeps immediately (budget applies); returns the card |
| `guard_watch` | — | the Patrol tick: stale bridge probes, due sweeps, finalize in-flight probes, storm re-check; short one-line status |
| `guard_history` | `n?` | the last audit records (alerts, sweeps, storms) into `{guard.history}` |
| `guard_mute` | `connector`, `minutes?` | mute one connector (or `all`) for N minutes (default 60, `0` = unmute); events keep counting, alerts stay quiet |

## Events

| Event | When |
|---|---|
| `custom.connector.guard.alert` | every alert that passes cooldown + mute (carries `kind`, `connector`, `text`) |
| `custom.connector.guard.storm` | refusal/webhook storms only |
| `custom.connector.guard.sweep` | a sweep was kicked (manual or scheduled) |
| `custom.connector.guard.watch` | every Patrol tick summary |
| `custom.connector.guard.muted` | a mute was applied or lifted |

Kinds of alerts: `storm_refusals`, `storm_webhooks`, `bridge_down`,
`sweep_fail`, `token_expiry` (1.1 — a pool card's `token_expires_at=`
marker falls inside `guard_expiry_warn_days`, default 7; an already-expired
marker surfaces as `EXPIRED`).

## The intended Trail

```json
{"act": "guard_watch"}
{"act": "if", "expr": "{guard.overall}", "in": "storm,degraded,down",
 "then": [{"act": "guard_overview"},
          {"act": "notify_send", "params": {"title": "Connector fleet trouble",
                   "text": "overall {guard.overview} — see the card"}}]}
```

Keep `guard_alert_channel` empty and alerts flow only as events — your
trail stays the single decision point. Fill it and notify-hub delivers the
same alert to your phone without any trail at all.

## Tuning tips

- **A token died** (Instagram 60-day long-lived token expired, TikTok 24 h
  refresh failed): the connectors start refusing → the storm counter
  climbs → `storm_refusals` fires → a pool sweep will fail with the
  connector's own refusal text in `sweep_fail`. Fix the token, then
  `guard_mute {connector, minutes: 0}` is NOT needed — the next green
  sweep clears `down` by itself.
- **Planned maintenance** (rotating a bridge, restarting Dolphin Anty):
  `guard_mute {connector: "dolphin-connector", minutes: 30}` first, fix
  calmly, alerts resume automatically.
- **Sensitive to noise?** Raise `guard_alert_cooldown_min` (default 60) —
  the same alert kind for the same connector cannot repeat inside the
  window no matter how loud the storm.
- **Many connectors?** Add future `*-connector` names to `guard_fleet`:
  unknown names get full event counting and storm detection; add a probe
  mapping in a next release (or via a PR) for pool sweeps.
- **A token is about to die?** The wave-4 connectors publish their expiry
  in every pool card; when it enters the horizon the guard fires
  `token_expiry` ONCE per cooldown window. Fix the token, run a
  `guard_check {probe_pool: true}` — the next green sweep refreshes the
  marker and the alert stays quiet.

## Security notes

- Loopback-only bridge probing, enforced in code — the guard cannot be
  aimed at an external host even by editing its config JSON.
- Probe budget below the kernel's plugin task cap, enforced per local day.
- No secrets: the guard never reads account pools; pool sweep results are
  summaries and flags produced by the connectors (which scrub tokens).
- Every alert, probe submission, bridge registration and mute lands in
  `audit.jsonl` stamped `tarelgo:connector-guard:v1`.
- The plugin is stdlib-only and ships disabled (`default_on: false`).

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-guard` (this plugin, 1.0) and `connector-scheduler`
  (anti-burst posting queues with per-account pacing)
  (`1.5.0-guardsched`) — you are here.
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`,
  `pinterest-connector`, `linkedin-connector`, `media-asset-hub` and
  `account-warming` (`1.6.0-wave4`); this plugin ships as **1.1.0** — the
  five new probes, the extended failure vocabulary and the token-expiry
  horizons.
