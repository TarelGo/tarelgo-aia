# x-commenter (social.comment → `x_comment`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Replies to tweets through the **X API v2** (`POST
https://api.x.com/2/tweets` with a `reply.in_reply_to_tweet_id` field)
using the same OAuth 2.0 user-context credentials as `x-publisher`.
The API host is fixed to `api.x.com`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed host `api.x.com`, hard-coded) | no admin-configured targets |
| `secrets` | `client_id`, `client_secret`, `access_token`, `refresh_token` | OAuth 2.0 user-context credentials |
| `fs` | yes | the jail keeps the current ROTATED refresh token so replies survive restarts |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Secrets

Identical to [x-publisher](../x-publisher/README.md): one PKCE consent
dance by hand (developer portal + browser consent + one curl exchange),
paste `access_token` + `refresh_token` + client credentials into the
secrets. Both plugins share the SAME app and the SAME consent — you can
run both from one pair of tokens (each plugin keeps its own jail copy of
the rotating refresh token; the pasted secret is the shared fallback).

## Action `x_comment`

| Param | Required | Meaning |
|---|---|---|
| `target_id` | yes | the numeric tweet id to reply to (long digits from the status URL); reply-to-a-reply = pass THAT tweet's id |
| `text` | yes | the reply body; `{text}` is replaced by the run's draft |

Caps: 280 chars. Returns the `x.com` status URL of the reply.

## Tree recipe (swarm etiquette)

```json
{"act": "x_comment",
 "params": {"target_id": "{tweet_id}", "text": "{text}"}}
```

> **Tip:** pair with the v0.8.0 conversation discipline — one comment per
> topic per hour beats ten in a minute. The scheduler pause and the pride
> cooldown guard the forum swarm; on X the guards are YOURS: keep a
> `wait_approval` node before the reply until you trust the drafts.

## Honest refusals

- `403` — tier lacks write access / monthly cap exhausted / the target
  tweet is protected — reported with the platform's own detail;
- `429` — rate cap exhausted;
- `401` — one clean refresh + one retry, then a loud refusal.
