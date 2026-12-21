# courier — email and digests for TarelGo AIA

**Version:** 1.0.3 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
The adapters are the *voice*, github-bridge the *hands*, web-eye the *eyes*;
**courier is the pride's carrier pigeon**: it reads the inbox, classifies
(urgent / important / noise / spam) and builds digests on the Trail's
schedule. READ-ONLY on purpose: sending is notify-hub's job, auto-replies
without a human are a bad idea.

| Action | What it does |
| --- | --- |
| `mail_list` | fresh messages normalized into one shape `{id, subject, from, date, unread, snippet}` — whatever the provider is |
| `mail_read` | one message, the body clipped to `mail_body_max_chars` (and **never** written to logs/audit) |
| `mail_search` | native search: Gmail `q`, Graph `$search`, IMAP SEARCH through the bridge |
| `mail_classify` | category + score + the matched reasons; the `heuristic` engine (offline, deterministic) or `auto` (NEURO through the kernel, fallback to heuristic) |
| `mail_digest` | everything NEW since the cursor (`data/plugins/courier/cursor.json`, per-provider): top-N classified, spam counted but not quoted; the `custom.tarelgo.courier.digest.ready` event |

## Providers (switched with one config key, the kernel stays untouched)

| Provider | `mail_provider` | Secrets | Note |
| --- | --- | --- | --- |
| IMAP bridge (default) | `bridge-imap` | `courier_bridge_token` (opt.) | local sidecar on stdlib imaplib — any server: Yandex, Mail.ru, QQ, NetEase, corporate IMAP |
| Gmail API | `gmail` | `courier_gmail_token` | direct HTTP via ctx.http, no bridge |
| Microsoft Graph (Outlook) | `graph` | `courier_graph_token` | direct HTTP, `$search`/`$filter` |

## Digest — the cursor and delivery

- The cursor stores the date of the newest processed message per provider → a second
  `mail_digest` carries only the new mail (the `test_digest_skips_seen_mail_on_second_run` test).
- Spam is excluded from the top but counted (`spam_count`) — so the
  "the inbox is calm" figure stays honest.
- Delivery: by default the plugin emits `digest.ready` and returns the text in the response —
  the Trail hands it to `notify_send`. With `mail_digest_send=true` and a
  kernel that exposes `ctx.action_call`, the plugin calls `notify_send` itself;
  without it — an honest "deliver via the Trail" note.

## Security

- **An email body never lands in `audit.jsonl`** — only the subject (up to 120),
  the sender, counters; snippets are capped by `mail_body_max_chars`.
- READ-ONLY: the bridge opens IMAP `readonly=True`, the Google/Graph tokens are
  readonly-scope.
- Audit in `data/plugins/courier/audit.jsonl`, events on the bus
  `custom.tarelgo.courier.*` (mail.listed/read/classified, digest.ready).

## Installation

1. Copy the folder into the main repo's `plugins/` → **Rescan** → **Enable**.
2. `mail_provider`: gmail/graph — put the token into secrets; bridge-imap —
   run the bridge: `pip install -r requirements-bridge.txt && COURIER_IMAP_HOST=
   imap.yandex.ru COURIER_IMAP_USER=... COURIER_IMAP_PASSWORD=app-password
   python main.py serve` (127.0.0.1:8799).
3. Scheduling — through the kernel's Trail/Patrol: `mail_digest` once a day/hour.

## Example Trail

See `examples/trail.courier.json` — a digest + a condition: urgent →
`wait_approval` → a call via pride-call; calm → `notify_send`.

```
mail_digest → IF urgent → wait_approval → pc_call → ELSE notify_send
```

## Tests

`python -m pytest tests/ -q` — 27 tests, fully offline (a fake kernel context
+ mocked HTTP): all three providers, both classifier engines (including the
NEURO fallback), the digest with its cursor (second run — only new mail),
spam counted but not quoted, body privacy, the notify_send handoff.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- On the roadmap: attachments (saved into the fs-jail), conversation threads,
  linking emails to kernel tasks, mail rules ("everything from X — straight into a task").
