# broadcast

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo AIA composer** — one draft, one plan, **ONE HITL verdict**, every
publisher. Free plugin, ships disabled.

A composer, NOT a transport: it calls the pack's **existing publisher
actions** (`tg_post`, `discord_post`, `mastodon_post`, `x_post`,
`bluesky_post`, `devto_post`, `hashnode_post`, ...) by submitting REAL
kernel tasks whose trees contain those actions. No new network transport, no
duplicate credentials, no bypass — the publishers' own secrets, quotas and
HITL guards stay exactly where they are.

| Action | What it does |
|---|---|
| `broadcast_plan` | Builds the **draft-map** — "what goes where and in which shape": per-platform adaptation, honest character fits, enabled/skip marks — and creates **ONE kernel approval** whose prompt shows the whole plan. The Chief sees it in every transport (Telegram, Discord, Slack, email) because every transport announces pending approvals. Stores `{broadcast.plan_id}`, `{broadcast.plan_summary}`, `{broadcast.approval_id}`. |
| `broadcast_send` | Executes an **APPROVED** plan: one real task per platform. Write-ahead per-platform ledger — a crash or a retry **never double-posts** a platform that already went out. Refuses with `custom.broadcast.refused` while the verdict is pending or rejected: **one verdict = N publications or 0.** |
| `broadcast_status` | Ledger + verdict state per platform into `{broadcast.status_text}`; `{broadcast.refs}` carries per-platform task refs (designed as input for `feedback-loop`). |

## Permissions

| Permission | Why |
|---|---|
| `fs` | Private jail `data/plugins/broadcast/`: plans (`broadcast-plans.jsonl`), idempotency ledger (`broadcast-ledger.jsonl`). |
| `approvals` | `ctx.approval_request()` (the plan approval) and `ctx.approval_result()` (the fail-closed gate in `broadcast_send`). |
| `tasks` | `ctx.tasks_submit()` — the per-platform publisher tasks (kernel tree validator, active-agent check, `AIA_PLUGIN_TASKS_PER_DAY` cap all stay in force). |

Events: `custom.broadcast.refused` (send without an approved verdict / approval
disabled), `custom.broadcast.submitted` (per-platform submit — greppable in
`security-audit` / `tarelgo-logs`).

## The adaptation (honest platform shapes)

| Platform | Publisher action | Shape |
|---|---|---|
| Telegram | `tg_post` | full markdown (4096) |
| Discord | `discord_post` | markdown content (2000) |
| Mastodon | `mastodon_post` | 500-char fit + `CW:` line as `spoiler_text` |
| Bluesky | `bluesky_post` | 300-char fit |
| X | `x_post` | 280-char fit (**disabled by default** — paid API tier; enable in `platforms_json` when your X access is set up) |
| Dev.to / Hashnode | `devto_post` / `hashnode_post` | full article: `title` + markdown body + `tags` (**disabled by default** — article platforms need title/tags discipline per post) |

- **CW convention:** a first line `CW: spoiler text` becomes the Mastodon
  content warning (`spoiler_text`) and is removed from every body. Works for
  `mastodon_post` because that publisher supports `spoiler_text`; other
  platforms keep the full text.
- **Smart fit:** truncation lands on a sentence boundary (then word
  boundary) with an ellipsis — never mid-word.
- **Templates:** the admin's `platforms_json` may override any params with
  the placeholders `{{draft_md}}`, `{{draft_x}}`, `{{draft_bluesky}}`,
  `{{draft_mastodon}}`, `{{title}}`, `{{tags}}`, `{{cw}}`, `{{link}}`,
  `{{plan_id}}`, `{{platform}}`.

## The one-verdict promise (fail-closed)

1. `broadcast_plan` creates a REAL kernel approval — no run needed, it shows
   on the admin panel and in every HITL transport with the whole draft-map.
2. `broadcast_send` reads `ctx.approval_result(plan.approval_id)` and
   **refuses** unless the verdict is `approved` (audit
   `custom.broadcast.refused`). Nothing half-executes.
3. Partial refusal: reject the plan, then re-run with
   `skip_platforms: "x,telegram"` (param of `broadcast_send`) or flip
   `enabled` in `platforms_json` — one fresh verdict covers the rest.
4. `require_approval: 0` exists as an explicit, loudly audited admin
   decision (default is `1` — fail-closed).

## Idempotency (write-ahead ledger)

Before `tasks_submit` for a platform, the plugin appends `status:
"submitting"` to `broadcast-ledger.jsonl`; the terminal `submitted` / `error`
row follows. A retried `broadcast_send` skips every platform whose latest row
is `submitted` — **a mid-way crash cannot double-post**; the retry picks up
only the platforms that never went out.

## Tree recipes

Classic (guards first, then the plan, then the send — the send can sit in the
tree right away because the gate is inside):

```json
{"act": "text_guard",        "params": {"mode": "block"}}
{"act": "broadcast_plan",    "params": {"title": "Release 1.3.1", "body": "{text}",
                                        "link": "https://blog.example/1-3-1",
                                        "platforms": "telegram,discord,mastodon,bluesky,x,devto"}}
{"act": "broadcast_send",    "params": {"skip_platforms": ""}}
{"act": "broadcast_status",  "params": {}}
{"act": "telegram_send",     "params": {"message": "broadcast: {broadcast.results}"}}
```

Digest hookup (next day):

```json
{"act": "feedback_digest", "params": {"refs": "{broadcast.refs}"}}
```

## Honest limitations

- The publishers are called through kernel tasks — an **enabled platform
  whose publisher plugin is disabled** produces a task that fails at run
  time with the kernel's clear reason in `broadcast_status` (by design:
  composition in trees, the composer never calls plugins directly).
- The daily cap `AIA_PLUGIN_TASKS_PER_DAY` (kernel, default 50) applies to
  the per-platform tasks — a 6-platform broadcast spends 6 of them.
- `text_guard`/DLP must run BEFORE `broadcast_plan` as their own tree nodes
  (pack composition rule); the composer stores what reached it.
- Article platforms (Dev.to/Hashnode) ship disabled: they need `title` +
  `tags` per post — enable them in `platforms_json` once your drafts carry
  both.

## License

MIT — see `LICENSE` in this folder.
