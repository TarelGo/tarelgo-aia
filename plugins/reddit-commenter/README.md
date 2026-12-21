# reddit-commenter (social.comment → `reddit_comment`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Comments through the **official Reddit OAuth API** (`POST
https://oauth.reddit.com/api/comment`). Hosts are fixed — the adapter
cannot be aimed anywhere else. Same script-app credentials as
`reddit-publisher`: one app, one dedicated account, both plugins work
from the same four secrets (each module keeps its own in-memory token).

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed hosts, hard-coded) | no admin-configured targets |
| `secrets` | `client_id`, `client_secret`, `username`, `password` | script-app credentials |
| `fs` | no | the token lives in memory only |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Action `reddit_comment`

| Param | Required | Meaning |
|---|---|---|
| `target_id` | yes | a Reddit **thing id**: `t3_<base36>` = comment on a post, `t1_<base36>` = reply to a comment |
| `text` | yes | the comment body; `{text}` is replaced by the run's draft |

The thing id is the tail of every reddit URL: a post link ends in
`/comments/<t3 id>/`, a comment's `…/-/<t1 id>`. Returns the permalink
of the created comment when Reddit hands one back.

## Tree recipe (lead etiquette)

```json
{"act": "reddit_comment", "params": {"target_id": "t3_1abcdef",
         "text": "{text}"}}
```

> **Tip:** the swarm discipline travels: one comment per thread per day,
> never reply to your own comment inside the cooldown window, and let a
> `wait_approval` node judge the first drafts. Reddit's warm-up for new
> accounts is documented — a fresh script account should start with a
> handful of comments per day, not a dozen per hour.

## Honest refusals

- `RATELIMIT` / 429 — Reddit's comment metering — reported verbatim;
- `TOO_OLD`, `DELETED_COMMENT`, banned subreddit etc. — the platform's
  `json.errors` surfaced scrubbed;
- 401 — one clean re-auth + one retry, then a loud refusal.
