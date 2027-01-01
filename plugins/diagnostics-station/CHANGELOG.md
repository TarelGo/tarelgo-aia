# Changelog — diagnostics-station


## 1.0.0 — 2026-12-31

- Contract & metadata refresh for the 14-point plugin audit:
  api >=2.1, Version/License/Author block, copyright headers.
All notable changes to this plugin are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [2.0.0] — 2026-12-21 — the Neural Network Manager (25-point spec)

### Added

- The routing brain on the frozen 1.3.2 kernel: `before_llm_call` +
  `provider_select` + `after_llm_call` hooks, priority **150** — the LAST
  routing word (after ways-pro 100), so Override really overrides.
- Auto model selection: a rule classifier (code / long / short / question /
  ru / en) + the admin's `auto_rules_json` table; `auto_select` toggle.
- Quick switch: `station_route_pin` / `station_route_unpin` — one call and
  the next LLM call goes through the chosen route.
- Failover chain: dynamic provider spec + up to 3 fallback routes
  (kernel-capped), dead/limit-burned routes skipped, the built-in OR-chain
  always the last resort; `override_mode`: always / auto / off.
- Request limits: per-route hourly/daily caps with a one-bell-per-window
  warn threshold (`limit_warn_pct`), over-limit routes fail over.
- Real usage accounting: latency measured between the before/after hooks,
  token estimates, cost estimates from the per-1M price sheet
  (`station_model_set`), hourly/daily buckets (`station_usage_report`).
- The NULL1 souls distribution: identities learned from
  `custom.temple.sigil` (temple stays the single issuer), bindings
  agent > sigil > class, `auto_class` / `round_robin` assign modes,
  `station_null1_map`, `station_soul_next` (the NEXT-soul guidance).
- The system-prompt library: `station_prompt_set` bound to model >
  server > class; modes `manual` / `auto` / `first_connect` / `off`
  (`null1_prompt_mode`).
- Version pinning: `pinned_model` per model row + `station_check_versions`
  (live /models watch — a renamed upstream model is a loud finding).
- A/B tests: `station_ab_test` — one prompt into two targets, answers,
  latency and estimated cost side by side.
- Multi-model chains: `station_chain` — up to 5 steps, `{prev}` carries the
  previous answer.
- The deck: `ui/deck.html` + `station_deck.py` — a loopback sidecar
  (task-composer board tradition) with the quick-switch dropdown, the
  failover table, the price sheet, the prompts and the souls map.
- Servers got an additive `kind` column (openai | gemini | anthropic) —
  the dynamic-spec flavors; `api.anthropic.com` / `api.openai.com` hosts,
  `anthropic_main` / `openai_main` secret refs.
- Outage notifications: one bell alert per outage window after
  `outage_alert_after_min` (spec point 18).

### Changed

- `default_on: true` — the Manager ships enabled (the owner's ask); on an
  installation where the plugin was already discovered, enable it once on
  the Plugins page.
- Manifest: `hooks` + `events` declared; 21 new actions (35 total), every
  one wired and described.
- The v1 SQLite schema upgrades in place (additive tables + the `kind`
  column); export/import keeps secrets out.

### Security

- The routing hooks are fail-open by contract: a manager bug can never
  block a call; secrets ride `api_key_ref` references only and never land
  in logs, specs carry values just-in-time; the deck binds 127.0.0.1 with
  an optional bearer token and never serves a secret value.
