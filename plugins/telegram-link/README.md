# telegram-link — the full assistant bot

**Version:** 1.1.2 · **License:** MIT · **Author:** TarelGo

The pride in your pocket: everything the transport plugins do, plus the
task/pride hooks as chat commands — and since v0.8.0 the pride's actual
LEVERS (`/stop`, `/go`, `/squad`). Long polling (`getUpdates`,
15 s hold) — no webhook, no public endpoint, no open ports.



## Commands

| Command | What happens |
|---|---|
| `/help`, `/start` | the menu |
| `/status` | pending approvals + the pride roster (role, state, squad, active task count) + the run state (kill switch, paused squads) |
| `/approvals` | the pending HITL queue with full drafts |
| `approve <id>` / `reject <id>` (`ok` / `no`) | resolve a verdict through the kernel — attributed `telegram:<uid>` in the journal |
| `/task <id>` | the last runs of one task |
| `/ask <question>` | submits a REAL kernel task for `ask_agent_id`; the answer lands in THIS chat |
| `/remind HH:MM <text>` | reminder (today, or tomorrow when the time is past) |
| `/remind +30m <text>`, `/remind +2h <text>` | relative reminders |
| `/remind` | list pending reminders |
| `/stop` (v0.8.0) | KILL SWITCH from the phone: the scheduler stops, nothing new starts; every flip is recorded with your user id |
| `/go` (v0.8.0) | release the kill switch |
| `/squads` (v0.8.0) | squad list with pause state + the lever summary |
| `/squad <name> off\|on` (v0.8.0) | pause/release ONE squad — the forum swarm rests while the hunter team keeps working; bare `/squad <name>` shows its state |

Reminders persist in the fs jail (`reminders.json`), survive restarts and
fire from the poller loop.

## Setup (2 minutes)

1. Enable the plugin on the Plugins page.
2. Paste the BotFather token into the `bot_token` secret.
3. Write any message to the bot — it replies with the exact
   `chat_id` / `allowed_users` values to paste into the config.
4. Optional: set `ask_agent_id` (any active agent) to unlock `/ask`.

The built-in `/ask` chain is `generate_text` → `tl_send` (`{text}` lands
in the chat). Advanced: `ask_tree_json` replaces it with any tree —
e.g. search + think + answer.

## Action

| Action | Params | Result |
|---|---|---|
| `tl_send` | `message` (`{text}` supported), `chat_id?` override | posts to the configured chat |

## Permissions

| Permission | Why |
|---|---|
| `approvals: true` | announces + resolves HITL verdicts |
| `tasks: true` | `/ask` and future command tasks are REAL kernel tasks |
| `pride: true` | `/status` reads the roster; `/stop` `/go` `/squad` flip the run state through `ctx.pride_control()` (API 2.2) |
| `fs: true` | reminders file in the data dir |
| `secrets: [bot_token]` | Fernet at rest, scrubbed from every error |
| network: none declared | the Bot API base is runtime-configurable (`AIA_TG_API_BASE` — self-hosted Bot API servers supported); own httpx connections (net-doctor trust model) |

## One token, one poller

Telegram serves `getUpdates` to a single consumer. Enable EITHER
`telegram-link` OR `telegram-approval` per bot token — a 409 Conflict is
detected and explained in the event bell, and the kernel stays healthy
either way (both plugins just degrade). Want two bots? Create a second bot
in BotFather and give each plugin its own token.

## Security model

Only the configured `chat_id` is served; messages from any other chat are
dropped silently. Only `allowed_users` may issue commands — everyone else
gets one polite refusal, a bell entry and a `custom.telegram.refused` row
in the security-audit journal (v1.3.1-security1). Verdicts are attributed
`telegram:<uid>`; every pride lever flip (`/stop`, `/go`, `/squad`) lands
in the event bell with the actor. The poller is a daemon thread: the kernel
is never blocked, and disabling the plugin stops it within one poll cycle.

## Example

Call `tl_send` from a Trail node (the action description: Post a message to the configured chat (also used by the built-in /ask chain)).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "tl_send", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 1 action(s) and
`CHANGELOG.md` for the version history.
