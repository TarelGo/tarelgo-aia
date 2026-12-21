# devto-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo dev.to Publisher** — developer-audience articles through the
Forem API with an `api-key`: markdown passes through untouched, tags
capped at the platform's real limit of 4, canonical URLs for SEO, and
honest draft-first defaults.

| | |
|---|---|
| Actions | `devto_post` |
| Network | hard-coded `dev.to` — the plugin refuses any other host by construction |
| Secrets | `api_key` (Fernet-encrypted at rest, scrubbed from every error; revocable in dev.to account settings → Extensions → DEV API keys) |
| Config | `default_published`, `organization_id` — every key with a tooltip on the Plugins page |

## Setup

1. dev.to → Settings → Extensions → **DEV API keys** → generate one,
   paste it into the `api_key` secret.
2. Rescan → Enable. Nothing else.

## Tree node

```json
{"act": "devto_post",
 "params": {"title": "TarelGo AIA 0.9.0: the outreach pack",
            "body": "{text}\n\nDetails: {utm.link}",
            "tags": "ai, devops, python",
            "status": "draft"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`created draft article: https://dev.to/...`.

## Tips

- **Draft-first is the default** (`default_published: false`) — drafts
  are visible only to you (and organization admins); flip the result
  to published manually or pass `"status": "publish"`.
- Tags are capped at **4** (dev.to's own limit); extras are cut and the
  article keeps the first four — the result detail tells the truth.
- `canonical_url` matters: cross-posting your blog post without one
  hurts the original's SEO; dev.to adds a rel=canonical link.
- `organization_id` publishes under your org by default (config) or per
  post (param) — empty means the personal account.
- `description` (140 chars) is the card text in listings; a good one
  doubles the click-through.
