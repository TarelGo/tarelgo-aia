# multimodal-preprocessor — hidden text in media, before the prompt

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Pulls the hidden text out of media and documents **before** it reaches a
prompt: PNG `tEXt`/`iTXt`/`zTXt` metadata chunks, JPEG `COM` segments, GIF
comments, SVG text nodes and comments, HTML comments and hidden elements, and
the text layer of (Flate-compressed) PDF content streams — all hand-parsed
with the stdlib, zero dependencies.

![multimodal-preprocessor — plugin card in the admin panel](../../docs/screenshots/plugins/multimodal-preprocessor.png)

The extracted text is screened with the same injection-pattern families as
`memory-guard`, and the tree receives a clean, capped text chunk in
`{mm_text}` with `mm_findings` in facts — so the LLM sees preprocessed,
**marked** material instead of raw media metadata.

| Action | Answers | Run variable |
|---|---|---|
| `mm_extract` | What text is hiding in this file, and is it clean? | `{mm_text}`, facts `mm_findings` |

## How it works

- Action-only by design: **trees decide** when to preprocess — no hooks, no
  network, no surprise scans.
- Findings are emitted as `custom.mm.finding` for the audit bus.
- Files above `max_bytes` refuse with a clear detail — the 2 GB VPS must not
  eat a 500 MB image into memory.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `ingest` | none |
| `fs` | yes — reads only the file a tree hands it |
| hooks | none |

## Config (Plugins page)

- **max_bytes** — max file size to process, 10k–5M bytes (default `1000000`).
- **scan** — `1` (default) screens the extracted text for injection patterns.

Ships **default on** (Wave S4 security finale). Pair it with a `store` flow
and `memory-guard` covers the second half of the delayed-injection story.

## Example

Call `mm_extract` from a Trail node (the action description: Extract the hidden text layer of a file from the fs jail or an absolute allowlisted path -> facts.mm_text/facts.mm_findings, run_ctx.mm_text).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "mm_extract", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 1 action(s) and
`CHANGELOG.md` for the version history.
