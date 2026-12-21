# discourse-bridge — maximum Discourse integration

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The inbound half of the forum integration plus every read action the pride
needs. The outbound half (posts and replies) already lives in the kernel's
`discourse_post_reply` action — with its idempotency ledger, HITL
propose-mode and 429 respect — and this plugin never duplicates a publish
path.

## Inbound: Discourse webhooks (Plugin API 1.4 ingest)

Point your Discourse webhook (Admin → API → Webhooks) at the ingest URL
shown on the Plugins page, e.g.:

    http://<vps>:<port>/ingest/discourse-bridge?key=<key>

Discourse sends `X-Discourse-Event-Signature: sha256=<hex>`; the plugin:

1. verifies the HMAC against the `webhook_secret` secret (set the same
   secret in the Discourse webhook form);
2. dedupes by `X-Discourse-Event-Id` / body hash over 24 h (Discourse
   retries deliveries);
3. journals every delivery into the fs jail (`events.jsonl`, rotated);
4. applies the watch filters — `watch_categories` (comma ids/slugs) and
   `watch_keywords` (comma substrings over title + post text);
5. on a watch hit: event-bell entry and — when `task_agent_id` +
   `task_tree_json` are configured — a REAL kernel task with the
   placeholders injected: `{{topic_id}}`, `{{topic_title}}`,
   `{{topic_url}}`, `{{post_raw}}`, `{{username}}`.

The flagship reaction tree (read → think → propose → publish):

```json
{"op": "THEN", "items": [
  {"act": "discourse_read_topic", "params": {"topic_id": "{{topic_id}}"}},
  {"act": "generate_text", "params": {"prompt": "Draft a short, kind reply to this forum post:\n{read_text}"}},
  {"act": "text_check", "params": {"mode": "flag"}},
  {"act": "wait_approval", "params": {"prompt": "Reply to {{topic_title}} with:\n{text}", "timeout_hours": 24}},
  {"act": "discourse_post_reply", "params": {"topic_id": "{{topic_id}}", "require_approval": false}}
]}
```

Note: `{{topic_id}}` resolves to a NUMBER string — quote it as a string in
`topic_id` params; the kernel renderer accepts both forms.

## Read actions

| Action | Params | Result |
|---|---|---|
| `discourse_latest` | `category?`, `max?` | `{discourse.topics}`, numbered `{discourse.text}` |
| `discourse_search` | `query`, `max?` | `{discourse.results}`, `{discourse.text}` |
| `discourse_topic` | `topic_id`, `max_posts?` | `{discourse.topic}` (meta), clean post text in `{discourse.text}` |
| `discourse_digest` | `hours?`, `category?`, `max_chars?` | `{discourse.digest.text / count / hours}` |

`discourse_digest` pairs with `notify_send` (digest in your chat) or with
`discourse_post_reply` in a scheduled patrol tree (digest as a forum post).

## Config keys

`base_url` (default `http://127.0.0.1:8800` — Discourse in Docker on the
same VPS), `watch_categories`, `watch_keywords`, `task_agent_id`,
`task_tree_json`, `digest_hours` (24), `digest_max_chars` (3000),
`api_username` (`system`).

## Secrets

| Secret | Purpose |
|---|---|
| `webhook_secret` | HMAC verification of Discourse webhook deliveries |
| `api_key` | a READ-ONLY admin API key — enough for latest/search/topic; sent as `Api-Key`/`Api-Username` headers |

## Permissions

| Permission | Why |
|---|---|
| `ingest: true` | receives Discourse webhooks through the kernel door |
| `tasks: true` | reaction tasks on watch hits |
| `fs: true` | events journal + dedupe ledger in the data dir |
| network: none declared | the forum base URL is runtime-configured; own httpx connections (net-doctor trust model) |

Nothing is published by this plugin — reads and reactions only; the write
side stays in the kernel where the idempotency and HITL guards live.
