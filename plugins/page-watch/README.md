# page-watch — who moved my page

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Diff monitoring without a single new dependency: pages are fetched on a
schedule, HTML is stripped with the stdlib HTMLParser, the normalized text
is hashed (SHA-256) and compared with the stored hash. A changed hash is a
journaled event, a warn in the bell and — when the page declares a trigger
— a REAL reaction task.

## Actions

| Action | Params | Result |
|---|---|---|
| `page_check` | `url` or `page` (id from pages_json) | fetch + diff one page now -> `{page.changed}` / `{page.first}` / `{page.title}` / `{page.text}` / `{page.hash}`; marks the stored hash; **never fires triggers** (the calling tree is the reaction) |
| `page_tail` | `n?` | recent watch journal rows -> `{page.events}` + `{page.text}` |

## Pages (`pages_json` secret, Fernet-encrypted)

```json
{
  "docs":  {"url": "https://docs.example.com/changelog"},
  "price": {"url": "https://shop.example.com/pricing", "interval_min": 15,
            "trigger": {"agent_id": 2, "task_name": "Pricing changed",
                        "tree": {"act": "notify_send",
                                 "params": {"title": "Pricing!",
                                            "text": "{{page_url}} changed:\n{{page_text}}"}}}}
}
```

- `url` required; `interval_min` optional (default from
  `default_interval_min` config, floor 5); `trigger` optional
  (`agent_id` + `task_name` + `tree`, submitted through
  `ctx.tasks_submit()` — the same guards as the API 1.3 hook);
- placeholders in trigger trees: `{{page_id}}`, `{{page_url}}`,
  `{{page_title}}`, `{{page_text}}` (4 KB cap), `{{page_hash}}`.

## Baselines, not phantom alerts

- **The first check records a baseline and never alerts** — a new page is
  not a change.
- **Whitespace is collapsed before hashing** — a CDN's formatting jitter
  does not create alerts; real content edits do.
- **A moved url re-baselines** instead of reporting a false "everything
  changed".
- Unreachable pages are warns in the bell; the stored hash stays — a
  transient 503 cannot fake a diff.

## Config keys

`default_interval_min` (30), `poll_tick_s` (60, floor 30), `poll_enabled`
(1 — watch mode; 0 = tree-driven only), `text_cap` (4000 — stored/injected
excerpt size).

## Guarantees

- **stdlib only**: `html.parser` + `httpx` — no browser, no headless
  engine, no ports, no daemon beyond the poller thread (2 GB VPS stays
  cool).
- **Bounded memory**: 3 MB fetch cap, 64 KB hashed-text cap, per-page
  excerpt capped by `text_cap`, 50 pages max.
- **One state row per page** (SQLite in the fs jail) + a rotated-style
  `pages.jsonl` journal.

## Permissions (as declared in plugin.yaml)

| Permission | Why |
|---|---|
| `fs: true` | `pages.jsonl` journal + the state SQLite store in the fs-jailed data dir |
| `tasks: true` | change triggers submit real tasks |
| `secrets: [pages_json]` | page list + triggers, Fernet at rest |
| network: none declared | pages are runtime-configured, so the plugin opens its own httpx connections to those URLs only (the net-doctor trust model — read the manifest before enabling) |

## Worked examples

Patrol tree: check a page, report through the hub:

```json
{"op": "THEN", "items": [
  {"act": "page_check", "params": {"page": "docs"}},
  {"act": "notify_send", "params": {"title": "Docs watch",
          "text": "{page.url} — {page.verdict}", "tag": "watch",
          "dedupe": "docs-watch"}}
]}
```

Watch mode (pages_json trigger): the pricing page changes and the pride
reacts by itself — compose read -> think -> notify:

```json
{"op": "THEN", "items": [
  {"act": "generate_text", "params": {"prompt": "What changed on this page? Old excerpt vs new:\n{{page_text}}"}},
  {"act": "notify_send", "params": {"title": "Watch: {{page_id}}",
          "text": "{text}"}}
]}
```

## Relationship to the ecosystem

`webhook-hub` is for senders that *push* to you; page-watch is for pages
that never will. `rss-reader` watches structured feeds; page-watch watches
raw HTML. Both share the same trigger/journal design — compose with
notify-hub for delivery, keep the reaction in a kernel tree where the
quotas and HITL pauses live.

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
