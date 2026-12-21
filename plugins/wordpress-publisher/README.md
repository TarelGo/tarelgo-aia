# wordpress-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo WordPress Publisher** — posts and pages through the
WordPress REST API with **Application Passwords** (no OAuth, revocable
in one click, write-only): draft-first by default, slugs, excerpts, and
category/tag resolution **by name** — a tree never has to know that
"AI News" is id 42.

| | |
|---|---|
| Actions | `wordpress_post` |
| Network | the site from `site_url` — and ONLY if its host is also listed in `allowed_hosts`; https everywhere, plain http only for loopback dev sites |
| Secrets | `app_user`, `app_password` (Fernet-encrypted at rest, scrubbed from every error) |
| Config | `site_url`, `allowed_hosts`, `default_status`, `post_type` — every key with a tooltip on the Plugins page |

## Setup

1. WordPress admin → Users → Profile → **Application Passwords** → add
   one (name it `tarelgo-aia`), WordPress shows `xxxx xxxx xxxx xxxx ...`.
2. Put your admin login into `app_user` and the application password
   into `app_password` (spaces are fine either way).
3. Fill `site_url` (the WordPress root, no `/wp-json`) AND list its host
   in `allowed_hosts`. Both steps are required.
4. Rescan → Enable.

## Tree node

```json
{"act": "wordpress_post",
 "params": {"title": "Release 0.9.0 — the outreach pack",
            "content": "<p>{text}</p><p>Details: {utm.link}</p>",
            "status": "draft",
            "categories": "Releases, AI News",
            "tags": "tarelgo, agents"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns
`created draft post #123: https://...` — capture the link with the
kernel `store` action when the tree promotes it later.

## Tips

- **Draft-first is the default** (`default_status: draft`): a scheduled
  tree fills the site with drafts, a human clicks Publish. To publish
  straight away pass `"status": "publish"` — better with a
  `wait_approval` node before it.
- `content` is **HTML** (WordPress stores HTML natively). Ask
  `generate_text` for HTML, or wrap the markdown draft at the source.
- Categories/tags by name, comma-separated; names the site does not
  know are skipped LOUDLY in the result, never silently.
- `post_type` supports `pages` and any custom type registered with
  `show_in_rest` — a docs tree can fill the docs section.
- An unknown-401 usually means the Application Password was rotated:
  re-paste the new one in the secret.
