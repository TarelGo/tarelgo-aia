---
name: send-discord-message
description: Messages and approvals in a Discord channel — the same, for teams on Discord.
category: top10
---

# send-discord-message

The Telegram channel's mirror for Discord: notifications, statuses and approval cards into the team's channel.

## When to call

The team lives in Discord: reports, alerts, HITL verdicts — all into the work channel, not DMs.

## Trail flow (steps)

1. notify_send with channel=discord — an event/report into the channel.
2. wait_approval — an approval card; the transport announces it.
3. The verdict goes back into the run; a notice of the result lands in the channel.

## HITL

wait_approval is mandatory for anything that changes the outside world; the verdict is attributed as discord:<user_id>.

## AIA wiring (real actions)

- notify_send (notify-hub) — the queue's discord channel
- discord_comment (discord-comments) — a reply in the thread
- discord-approval — the transport for HITL verdicts (announce + resolve)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
