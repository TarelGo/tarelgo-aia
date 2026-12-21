# rss-reader — feeds in, events out

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The pride reads the web: RSS 2.0 and Atom feeds polled on a schedule, new
items journaled into the fs jail and — when a feed declares a trigger —
turned into REAL reaction tasks. Release notes of a competitor, a security
feed, your own blog's comment feed: each new item can wake an agent.

## Actions

| Action | Params | Result |
|---|---|---|
| `rss_poll` | `url` or `feed` (id from feeds_json), `n?`, `fresh_only?` | fetch + parse one feed now -> `{rss.items}` + `{rss.text}`; `fresh_only:1` (default) reports unseen items only and marks them seen; `fresh_only:0` just reads the latest n |
| `rss_tail` | `n?` | recent poller journal rows -> `{rss.events}` + `{rss.text}` |

## Feeds (`feeds_json` secret, Fernet-encrypted)

```json
{
  "blog":   {"url": "https://example.com/feed.xml"},
  "rivals": {"url": "https://news.example.org/rss", "max_per_hour": 5,
             "trigger": {"agent_id": 3, "task_name": "News digest",
                         "tree": {"act": "notify_send",
                                  "params": {"title": "News",
                                             "text": "{{item_title}}\n{{item_link}}\n{{item_summary}}",
                                             "tag": "news"}}}}
}
```

- `url` required; `max_per_hour` optional (default 10) — a chatty feed
  cannot flood the kernel's per-plugin daily task cap;
- `trigger` optional: `agent_id` + `task_name` + `tree` (REAL kernel task
  via `ctx.tasks_submit()` — the same guards as the API 1.3 hook: tree
  validator, active agent, daily cap);
- placeholders in trigger trees: `{{item_title}}`, `{{item_link}}`,
  `{{item_summary}}` (HTML-stripped, 4 KB cap), `{{item_id}}`,
  `{{feed_id}}`.

## One seen-store, one report

The poller and `rss_poll` share the same seen-store (SQLite in the fs
jail): a new item surfaces in exactly ONE report — either a
poller-triggered task or a patrol-tree digest, whoever polls first.
`fresh_only: false` is the "just show me the feed" mode and never touches
the store.

## Config keys

`poll_interval_s` (600, floor 120 — weak-VPS friendly), `poll_enabled`
(1 — background watch mode; 0 = tree-driven only, the poller idles).

## Guarantees

- **stdlib parser**: `xml.etree` — RSS 2.0 and Atom (title / link / guid /
  description / summary / content / pubDate / updated), no dependencies,
  no ports, no daemon beyond the poller thread.
- **Bounded memory**: summaries are HTML-stripped and capped (1.2 KB
  journal / 4 KB injection), 2 MB fetch cap, 20 new items per feed per
  cycle, 500 seen-rows kept per feed.
- **First match wins**: a feed with an hourly cap that is exhausted stays
  journal-only (the item is NOT lost — it is journaled and marked seen).
- **Errors are logs, not crashes**: a broken XML feed or a dead URL is a
  warn in the bell; the rest of the sweep continues.

## Permissions (as declared in plugin.yaml)

| Permission | Why |
|---|---|
| `fs: true` | `feeds.jsonl` journal + the seen/rate SQLite store live in the fs-jailed data dir |
| `tasks: true` | feed triggers submit real tasks |
| `secrets: [feeds_json]` | feed list + triggers, Fernet at rest |
| network: none declared | feeds are runtime-configured, so the plugin opens its own httpx connections to those URLs only (the net-doctor trust model — read the manifest before enabling) |

## Worked examples

Morning digest of three feeds (compose, don't call the plugin):

```json
{"op": "THEN", "items": [
  {"act": "rss_poll", "params": {"feed": "blog", "n": 5}},
  {"act": "rss_poll", "params": {"feed": "rivals", "n": 5}},
  {"act": "notify_send", "params": {"channel": "main",
          "title": "Feeds", "text": "{rss.text}", "tag": "feeds"}}
]}
```

Watch mode: a new release in the releases feed reacts by itself
(feeds_json trigger) — the tree composes read -> think -> notify:

```json
{"op": "THEN", "items": [
  {"act": "generate_text", "params": {"prompt": "Summarize this release note briefly:\n{{item_title}}\n{{item_summary}}"}},
  {"act": "notify_send", "params": {"title": "Release watch",
          "text": "{text}\n{{item_link}}"}}
]}
```

## Relationship to the Pro pack

`rss-monitor-pro` (Pro) stays the keyword-alerting monitor (term filters,
per-keyword routing, richer triggers). rss-reader is the free baseline:
every new item -> journal + one optional trigger; keyword filtering can be
composed in trees with IF ops.

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
