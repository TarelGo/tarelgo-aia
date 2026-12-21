# reddit-publisher (content.publish → `reddit_post`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Submits posts through the **official Reddit OAuth API** (`POST
https://oauth.reddit.com/r/{sub}/submit`). Hosts are fixed
(`www.reddit.com` for the token door, `oauth.reddit.com` for the API) —
the adapter cannot be aimed anywhere else.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed hosts, hard-coded) | no admin-configured targets |
| `secrets` | `client_id`, `client_secret`, `username`, `password` | script-app credentials, Fernet-encrypted at rest |
| `fs` | no | the token lives in memory only |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Secrets — the script app (2 minutes)

1. reddit.com → **preferences → app** (old.reddit is friendliest) →
   *create another app...* → type **script**. Name it, redirect
   `http://localhost` (never contacted), note the **client id** (under
   the app name) and **client secret**.
2. Use a **dedicated account** for the pride — Reddit shows the username
   in every post, and a ban lands on it alone. Paste
   `client_id` / `client_secret` / `username` / `password` into the
   secrets on the Plugins page.

That's all: the adapter mints its own access tokens (password grant),
caches one in memory for ~55 minutes, re-mints cleanly on a 401.

## Action `reddit_post`

| Param | Required | Meaning |
|---|---|---|
| `sub` | no* | subreddit (no r/ prefix, e.g. `selfhosted`); falls back to the `default_sub` config |
| `title` | yes | post title, 300-char Reddit cap |
| `kind` | no | `self` (default) or `link` |
| `text` | for self | body; `{text}` is replaced by the run's draft |
| `url` | for link | the http(s) link to submit |

*`sub` is required either as a param or via `default_sub` — a tree that
forgets it gets a loud refusal, not a random subreddit.

Returns the reddit.com permalink Reddit hands back.

## Tree recipe

```json
{"act": "reddit_post", "params": {"sub": "selfhosted", "kind": "self",
         "title": "{title}", "text": "{text} {utm.link}"}}
```

> **Tip (HITL):** Reddit bans read like spam on the first taste. A
> `wait_approval` node before `reddit_post` for the first weeks is the
> difference between a launch thread and a shadowban.

## Honest refusals

- `RATELIMIT` / 429 — Reddit's own rate limits (free accounts: a small
  number of posts per minute/hour) — reported, never retried;
- reddit `json.errors` (e.g. banned subreddit, duplicate link) — the
  platform's message is surfaced verbatim (scrubbed);
- 401 — one clean re-auth + one retry, then a loud refusal.
