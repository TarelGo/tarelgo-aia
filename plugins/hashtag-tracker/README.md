# hashtag-tracker (mention.listen → `hashtag_check`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The `mention.listen` contract adapter for hashtags: polls **official,
free, no-auth public APIs** — Mastodon hashtag timelines on
admin-configured instances and Bluesky's documented public search — and
reports the NEW posts per hashtag as a digest. No tokens, no scraping:
everything rides documented endpoints, one request per source per check.

The tracker **reads** — it never posts. A tracker with a post button is
a self-replying swarm waiting to happen.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (admin-configured instances, each host `allowed_hosts`-guarded; Bluesky fixed to `public.api.bsky.app` by default) | the tracker may only fetch what the admin named |
| `secrets` | none | public timelines need no token |
| `fs` | yes | the jail keeps `hashtags.db` (seen-store) and `hashtags.jsonl` (the journal) |
| `approvals` / `ingest` / `tasks` / `pride` | no | a tracker tracks |

## Setup

1. **hashtags** — comma-separated, no `#`. Misspellings are separate
   tags (campaign tags included).
2. **instances** — Mastodon base URLs; every host ALSO in
   `allowed_hosts`. No instance configured? The default Bluesky
   endpoint alone still works.
3. Enable and drive it from a patrol tree — the digest goes wherever
   you pipe it.

## Action `hashtag_check`

| Param | Required | Meaning |
|---|---|---|
| `tag` | no | check exactly this tag; omitted = ALL configured hashtags |
| `limit` | no | posts per source (1–50, default 20) |
| `digest_var` | no | run-variable name (default `tags` → `{tags.count}`, `{tags.text}`, `{tags.items}`) |

Every new post is journaled (`{ts, source, tag, platform, author, url,
text, date}`) and marked seen — one post surfaces exactly once.

## Tree recipe (morning digest to the phone)

```json
[
 {"act": "hashtag_check", "params": {}},
 {"act": "notify_send", "params": {"channel": "telegram",
         "title": "Hashtag radar", "text": "{tags.text}"}}
]
```

> **Tip:** keep `default_limit` at 20 and run the check 2–4 times a
> day. The seen-store makes every run incremental, so the cost per run
> stays constant no matter how loud the tag gets.
