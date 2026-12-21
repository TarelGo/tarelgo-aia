# mastodon-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Mastodon Publisher** — content publishing to any Mastodon
instance through the public REST API: visibility levels, language tags,
content warnings, reply threading, and an `Idempotency-Key` so a
retried tree can never flood the timeline with duplicates.

| | |
|---|---|
| Actions | `mastodon_post` |
| Network | the instance from `instance_url` — and ONLY if its host is also listed in `allowed_hosts`; https everywhere, plain http only for loopback dev instances |
| Secrets | `access_token` (Fernet-encrypted at rest, scrubbed from every error) |
| Config | `instance_url`, `allowed_hosts`, `default_visibility`, `default_language`, `max_chars` — every key with a tooltip on the Plugins page |

## Setup

1. On your instance: Preferences → Development → New application, scopes
   `write:statuses` (nothing else), copy the access token into the
   `access_token` secret.
2. Fill `instance_url` (e.g. `https://mastodon.social`) AND put its host
   into `allowed_hosts`. Both steps are required — the plugin refuses
   until the admin allowed the host explicitly.
3. Rescan → Enable.

## Tree node

```json
{"act": "mastodon_post",
 "params": {"title": "Release 0.9.0",
            "status": "{text}\n\n{utm.link}",
            "visibility": "public", "language": "en"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`posted to Mastodon: <public URL>` — capture it with the kernel `store`
action when the tree needs the link later.

## Tips

- `unlisted` visibility is the polite default for automated cross-posts:
  public on your profile, out of the federated timelines.
- `spoiler_text` (content warning) also marks the post sensitive.
- `in_reply_to_id` threads the post under another one — hand the id
  from a previous `mastodon_post` run via `store`.
- The 500-char default (`max_chars`) is the classic instance limit;
  check your instance's `/api/v1/instance` and raise the config if it
  allows more. The plugin refuses instead of truncating — a silently
  cut post is a broken post.
- **Draft-first:** `wait_approval` right before `mastodon_post` makes
  the whole tree human-in-the-loop; silence rejects.
