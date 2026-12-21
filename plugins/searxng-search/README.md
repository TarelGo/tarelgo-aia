# searxng-search (free, Plugin API >= 1.2)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The pride's eyes: **web research through your own SearXNG instance**.
SearXNG is a self-hosted metasearch engine — no API keys, no per-vendor
quotas, no third party between the pride and the open web. One action turns
any task into a researcher: *search -> draft -> propose -> publish*.

```json
{"op": "THEN", "items": [
  {"act": "discourse_read_topic", "params": {"topic_id": "42"}},
  {"act": "searxng_search", "params": {"query": "{read_text}", "limit": "5"}},
  {"act": "generate_text", "params": {
     "prompt": "Reply to this forum topic using the research below.\n\nResearch:\n{search.text}\n\nTopic:\n{read_text}"}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42",
          "require_approval": "true"}}
]}
```

## Result shape

`{search.*}` (override with `var_name`):

- `{search.results.0.url}` / `.title` / `.snippet` / `.engine` — normalized
  entries (dotted index — the kernel template syntax, arrays included);
- `{search.text}` — the LLM-ready numbered list
  (`1. Title — https://…\n   snippet …`), truncated to
  `result_text_max_chars`;
- `{search.query}`, `{search.count}`.

## One-time SearXNG setup

1. In `settings.yml` of your SearXNG enable the JSON API — it is disabled
   upstream by default, and the plugin explains it live if hit:

   ```yaml
   search:
     formats: [html, json]
   ```

2. The limiter must accept the AIA server IP (for a same-VPS deployment
   `limiter: false` or an IP allowlist is typical). A 403 from the plugin
   names this cause explicitly.
3. Optional HTTP basic auth: set the plugin secret **`basic_auth`** to
   `user:password`.

Config fields: `base_url` (default `http://127.0.0.1:8888`), `default_limit`,
`language`, `safe_search`, `result_text_max_chars`. Per-call params
(`query`, `limit`, `language`, `safe_search`, `categories`, `time_range`,
`var_name`) override the defaults per node.

## Permissions & security notes

- **network: [] (empty on purpose)** — the SearXNG base URL is admin-set at
  runtime; the plugin opens its own `httpx` connection to exactly that URL.
  Plain `http://` is refused for public hosts; loopback/private targets may
  use http (a same-VPS container is the intended deployment).
- The query never leaves your server except through your own SearXNG; no
  vendor API keys exist in this plugin at all.
- Search results are data, not instructions: keep `{search.text}` inside the
  prompt as reference material, and keep `text-guard` + `require_approval`
  between the draft and the forum.

## Install

1. Ships bundled with TarelGo AIA (`plugins/searxng-search/`), or copy the
   folder into your `plugins/` directory and press **Rescan**.
2. Run SearXNG (it fits next to Discourse on the same VPS; Docker is the
   upstream-recommended way — this plugin talks plain HTTP to it either way).
3. Admin panel -> Plugins -> set `base_url` (+ optional `basic_auth`) -> **Enable**.
4. Try `{"act": "searxng_search", "params": {"query": "test"}}` from a test
   task and watch `{search.text}` in the journal.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
