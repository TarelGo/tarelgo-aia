# hashnode-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Hashnode Publisher** — articles through the Hashnode GraphQL
API (`publishPost` mutation, Personal Access Token): markdown passes
through untouched, tags by slug, canonical URLs for SEO, draft-first by
default.

| | |
|---|---|
| Actions | `hashnode_post` |
| Network | hard-coded `gql.hashnode.com` — the plugin refuses any other host by construction |
| Secrets | `pat` (Fernet-encrypted at rest, scrubbed from every error; revocable in Hashnode account settings → Developer → Personal Access Tokens) |
| Config | `publication_id`, `default_status` — every key with a tooltip on the Plugins page |

## Setup

1. Hashnode → account settings → Developer → **Personal Access Tokens**
   → generate one, paste it into the `pat` secret.
2. Take the publication id (your blog's id — it is in the dashboard URL
   or via the `Me` GraphQL query) and put it into `publication_id`.
3. Rescan → Enable.

## Tree node

```json
{"act": "hashnode_post",
 "params": {"title": "TarelGo AIA 0.9.0: the outreach pack",
            "body": "{text}\n\nDetails: {utm.link}",
            "tags": "ai, tutorial, python",
            "status": "draft"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`created draft article: https://blog.example/...`.

## Tips

- **Draft-first is the default** — Hashnode drafts are visible only to
  publication admins; publish from the dashboard or pass
  `"status": "publish"`.
- Tags go by slug: the adapter slugifies for you (`AI News` ->
  `ai-news`); Hashnode matches existing tags server-side and creates
  the rest.
- `canonical_url` matters when you cross-post: point it at the original
  on your own blog to keep its SEO.
- `subtitle` (200 chars) fills the article card; `image` sets the cover.
- GraphQL errors come back honestly: the result detail carries the
  first messages, and the PAT is scrubbed from every line.
