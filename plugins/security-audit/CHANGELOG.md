# Changelog — security-audit


## 1.1.0 — 2026-12-31

- Contract & metadata refresh for the 14-point plugin audit:
  api >=2.1, Version/License/Author block, copyright headers.
## 1.2.0 — 2026-12-27

Audit wave re-application (pack 1.7.0): copyright header in the entry, api floor pinned to >=2.1, README metadata line (**Version / License / Author**), battery coverage via the repo-level audit suite. No behavior change.

## 1.2.2 — 2026-12-27

Subscribes to `custom.logs.pruned` — every applied log cleanup (tarelgo-logs / null1-core gc) lands in the security journal. Re-applied from the log-deck wave so the shipped sigil column and the log-deck audit trail agree.
