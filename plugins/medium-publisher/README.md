# medium-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Medium Publisher** — articles through the Medium API with an
integration token: the author id is fetched once and cached, markdown
and HTML are both native body formats, tags capped at the platform's
real limit of 5, draft-first by default.

| | |
|---|---|
| Actions | `medium_post` |
| Network | hard-coded `api.medium.com` — the plugin refuses any other host by construction |
| Secrets | `integration_token` (Fernet-encrypted at rest, scrubbed from every error; revocable in Medium account settings → Security and apps → Integration tokens) |
| Config | `content_format`, `default_status` — every key with a tooltip on the Plugins page |

## Setup

1. Medium → Settings → Security and apps → **Integration tokens** →
   get one, paste it into the `integration_token` secret.
2. Rescan → Enable. The author id is resolved automatically on the
   first post and cached for the process lifetime.

## Tree node

```json
{"act": "medium_post",
 "params": {"title": "TarelGo AIA 0.9.0: the outreach pack",
            "body": "{text}\n\nDetails: {utm.link}",
            "tags": "ai, engineering, opensource",
            "status": "draft"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`created draft article: https://medium.com/...`.

## Tips

- **Draft-first is the default** — Medium drafts are visible only to
  you; publish from the app or pass `"status": "public"` (unlisted is
  the middle ground: link-only access, no profile listing).
- Tags are capped at **5** (Medium's own limit); extras are cut and the
  article keeps the first five — the result detail tells the truth.
- `canonical_url` matters when you cross-post: point it at the original
  on your own blog to keep its SEO.
- Titles are capped at 100 chars — Medium rejects longer ones outright,
  so does the adapter, before any call is made.
- The token scope covers publishing only; reading your profile
  requires a different grant, so this adapter publishes and nothing
  else — by API design, not just by discipline.
