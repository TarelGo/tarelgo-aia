# bluesky-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Bluesky Publisher** — content publishing on Bluesky through
the ATProtocol with a revocable **app password**: two documented XRPC
calls (`createSession`, `repo.createRecord`), reply threading resolved
with one `getRecord` lookup, language tags, session cached in memory
only.

| | |
|---|---|
| Actions | `bluesky_post` |
| Network | `bsky.social` by default; a self-hosted PDS **only** if its host is in `allowed_hosts` |
| Secrets | `app_password` (Fernet-encrypted at rest, scrubbed from every error; the main password never enters the config) |
| Config | `handle`, `pds_url`, `allowed_hosts`, `default_language` — every key with a tooltip on the Plugins page |

## Setup

1. Bluesky → Settings → Privacy and security → App passwords → Add one,
   paste it into the `app_password` secret.
2. Fill `handle` (e.g. `myproject.bsky.social`).
3. Rescan → Enable. Nothing else — `pds_url` defaults to bsky.social.

## Tree node

```json
{"act": "bluesky_post",
 "params": {"title": "Release 0.9.0",
            "text": "{text}\n\n{utm.link}",
            "language": "en"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns the
public `bsky.app` URL of the post.

## Tips

- **App password, not the account password** — a leaked app password is
  revoked in one click, the account itself stays safe. Never paste the
  main password into the secret field.
- Replies: pass `reply_to` as a full at-uri
  (`at://did:plc:.../app.bsky.feed.post/<rkey>`) — the adapter resolves
  the thread (root + parent) for you.
- Bluesky counts **graphemes**, not chars (300 limit); the adapter
  enforces 300 chars as a safe approximation and refuses long posts
  instead of truncating.
- A 401 mid-flight triggers one clean re-login and one retry — a stale
  cached session never breaks a scheduled post.
- **Draft-first:** `wait_approval` before `bluesky_post` keeps the
  human in the loop; silence rejects.
