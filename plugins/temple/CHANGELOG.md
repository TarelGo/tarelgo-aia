# Changelog — temple

All notable changes to this plugin are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [3.2.1] — 2026-12-21 — the audit wave (pack 1.4.0)

### Added / fixed (the 14-point beauty & contract checklist)

- API compatibility pinned to the kernel contract: `api: ">=2.1"`.
- Copyright / license header on the entry module (`Copyright (c) 2026 TarelGo. License: MIT.`).
- README metadata line: **Version / License / Author** (the kernel manifest schema rejects top-level author:/license: keys, so the pack declares them in README + entry header).
- This CHANGELOG.md created.
- Tooltips, action descriptions, docstrings and user-facing strings are English-only (the approved wording).
- Version 3.2.0 -> 3.2.1 (the audit wave release); the reported status version follows the manifest.
- Tokenizer regexes and test data normalized to the English identifier set.
- Tests made manifest-driven (no hardcoded version assertions).
