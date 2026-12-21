# scribe — documents and PDF for TarelGo AIA

**Version:** 1.0.3 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
**scribe — the notary of the pride**: turns the text of a task into paper the
outside world accepts. A loan self-ban application, a tutor request, a match
report in PDF, fixing document errors through an honest diff — and handing the
artifact to the next link in the chain through HITL.

| Action | What it does |
| --- | --- |
| `doc_fill_template` | `{{var}}` substitution (stdlib, offline): unfilled fields are **kept** and reported in warnings — a legal draft must not silently lose a field |
| `doc_edit_diff` | unified diff of two versions (stdlib difflib, offline) + added/removed counters — the correction card for a human |
| `doc_generate_pdf` | HTML → PDF via the active provider; the artifact is saved in the fs-jail (`data/plugins/scribe/out/`), only the path leaves |
| `doc_export` | hand the artifact to a channel (notify / courier) — HITL-gated by default; `channel=none` just files it |

## Render providers

| Provider | `sc_provider` | Secrets | Note |
| --- | --- | --- | --- |
| WeasyPrint bridge (default) | `bridge` | `scribe_bridge_token` (optional) | local, no clouds and no keys: `python main.py serve` |
| Google Docs API | `google-docs` | `scribe_google_docs_token` | create → insertText → Drive export PDF |
| Microsoft Graph | `ms-graph` | `scribe_graph_token` | upload → `/content?format=pdf` |

Russian government template packs (loan self-ban, Gosuslugi) and Chinese
government forms are **template folders** (`sc_template_dirs`), not the
kernel: one pack — one folder.

## Security

- **HITL before handoff**: `sc_hitl_send=true` (default) — `doc_export` with
  `channel != none` is deferred to a kernel approval, the
  `tarelgo-scribe-hitl` thread delivers the artifact only after "approve";
  silence before the TTL is a REJECT. Filing without a channel needs no human.
- **Privacy**: document bodies and PDF bytes never land in `audit.jsonl` —
  names, sizes and paths only; the handoff carries the artifact path, not the
  content.
- Artifact limit `sc_pdf_max_kb` (default 2 MB) — large renders are refused
  with a clean error.
- Audit in `data/plugins/scribe/audit.jsonl`, events on the event bus
  `custom.tarelgo.scribe.*` (pdf / diff / export.pending/executed/rejected).

## Installation

1. Copy the folder into `plugins/` of the main repo → **Rescan** → **Enable**.
2. For PDF rendering start the bridge: `pip install -r requirements-bridge.txt &&
   python main.py serve` (127.0.0.1:8794). `doc_fill_template` and
   `doc_edit_diff` work with no network at all.
3. `doc_generate_pdf`/`doc_export` are available straight from Trails; for
   google-docs / ms-graph put the token into secrets.

## Example Trail

See `examples/trail.scribe.json`:

```
doc_fill_template → doc_generate_pdf → wait_approval → doc_export (notify)
```

## Tests

`python -m pytest tests/ -q` — 25 tests, fully offline: variable substitution
(including keep-unknown for legal drafts), diff with counters and clipping,
rendering through the bridge (+google-docs fallback, refusal when the bridge
is unreachable and on an oversized artifact), HITL approve/reject/TTL, content
privacy.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- On the roadmap: DOCX editing via python-docx on the bridge, a Russian/Chinese
  government template factory, Courier delivery with HITL on both sides,
  signatures.
