# files-io (free, Plugin API >= 1.2)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The pride's scratchpad: **read/write/list UTF-8 text files** inside the
plugin's private data dir, which the kernel jails to
`data/plugins/files-io/`. Prompt libraries, drafts between tree steps,
simple CSV/JSON handoffs — without a database plugin and without any
network access.

```json
{"op": "THEN", "items": [
  {"act": "files_read", "params": {"path": "prompts/reviewer.md", "var_name": "prompt"}},
  {"act": "generate_text", "params": {"prompt": "{prompt.text}\n\nDraft:\n{text}"}},
  {"act": "files_write", "params": {"path": "drafts/2026-12-12.md",
          "content": "{llm_output}"}},
  {"act": "wait_approval", "params": {"prompt": "Publish this draft?", "via": "telegram"}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42"}}
]}
```

## Actions

| Action | Params | Result |
|---|---|---|
| `files_write` | `path`, `content`, `append?`, (templates render in both) | writes/appends UTF-8 text; `wrote 'drafts/x.md' — 1200 chars` |
| `files_read` | `path`, `var_name?` | `{file.path}`, `{file.chars}`, `{file.text}` |
| `files_list` | `dir?`, `var_name?` | `{files.count}`, `{files.entries}` = `[{name, dir, chars}]` |

`path` examples: `drafts/2026-12-12.md`, `prompts/reviewer.md`,
`export/leads.csv` (with `content` holding `{response.field}` rows — append
one per run). Subdirectories are created automatically.

## Sandbox guarantees

- Every path goes through the kernel capability `ctx.data_path()` (Plugin
  API): resolved against `data/plugins/files-io/`, absolute paths and any
  `..` traversal are **rejected** — a tree can never escape the sandbox.
- Text only (UTF-8): write cap 200 000 chars, read cap 200 000 chars, list
  cap 500 entries.
- No network, no secrets, **no deletion** — lifecycle belongs to the
  panel's Cleanup page and VPS backups, not to a running agent.

## Install

1. Ships bundled with TarelGo AIA (`plugins/files-io/`), or copy the folder
   into your `plugins/` directory and press **Rescan**.
2. Admin panel -> Plugins -> **Enable** (no config fields, no secrets).
3. Files live on your VPS under `data/plugins/files-io/` — back them up
   with everything else.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
