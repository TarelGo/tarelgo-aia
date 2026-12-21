# ghost-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Ghost Publisher** — posts through the Ghost Admin API with a
staff **Admin API key**: the adapter mints a five-minute HS256 JWT
(kid in the header, audience pinned to the API version) with Python
stdlib only — no new dependencies, nothing long-lived ever touches the
journal.

| | |
|---|---|
| Actions | `ghost_post` |
| Network | the site from `admin_url` — and ONLY if its host is also listed in `allowed_hosts`; https everywhere, plain http only for loopback |
| Secrets | `admin_api_key` (`id:secret`, Fernet-encrypted at rest, scrubbed from every error) |
| Config | `admin_url`, `allowed_hosts`, `api_version`, `default_status` — every key with a tooltip on the Plugins page |

## Setup

1. Ghost admin → Settings → Staff → your user → **API keys** → generate
   an Admin API key. It looks like
   `5f8...:ad5...` — paste the whole `id:secret` into the
   `admin_api_key` secret.
2. Fill `admin_url` (the Ghost root, e.g.
   `https://blog.your-domain.example`) AND list its host in
   `allowed_hosts`. Both steps are required.
3. Rescan → Enable.

## Tree node

```json
{"act": "ghost_post",
 "params": {"title": "Release 0.9.0 — the outreach pack",
            "content": "<p>{text}</p><p>Details: {utm.link}</p>",
            "tags": "Releases, Agents"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`created draft post: https://...` — capture the link with the kernel
`store` action when the tree promotes the draft later.

## Tips

- **Draft-first is the default** (`default_status: draft`). `published`
  goes straight to the site; `scheduled` expects Ghost's scheduling to
  handle the date you set in the content pipeline.
- Tags by name (`{"name": ...}` in the API body): Ghost matches or
  creates them natively — no lookup call, no id bookkeeping.
- `content` is **HTML** (Ghost stores the `html` field). Ask
  `generate_text` for HTML, or wrap the markdown draft at the source.
- The JWT lives five minutes — even a leaked journal line carries
  nothing long-lived; the key itself is revoked in staff settings.
- A 401 usually means the key was rotated or the audience does not
  match your `api_version` config (`v5` by default).
