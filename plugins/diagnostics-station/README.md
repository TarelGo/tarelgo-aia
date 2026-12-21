# diagnostics-station — Station / Radar AND the Neural Network Manager

**Version:** 2.0.0 · **License:** MIT · **Author:** TarelGo

The Smithy's little brother: a server-browser style address book of LLM
providers AND, from v2.0.0, the routing brain of the whole installation —
the Neural Network Manager. One plugin, one SQLite, zero new kernel
surfaces: everything rides Plugin API 2.1/2.2 on the frozen 1.3.2 kernel
(`before_llm_call` + `provider_select` + `after_llm_call`).

```
prompt ──> before_llm_call ──> provider_select ──> [pinned spec] ──> fallback1..3 ──> built-in OR-chain
              classify           pin the spec        (the manager)    (failover)      (always last)
              NULL1 prompt       (Override, prio 150
              pick route          = the LAST word)
```

## The 25-point Manager map

| # | Spec point | Where it lives |
|---|------------|----------------|
| 1 | Auto model selection | rule classifier (`code/long/short/question/ru/en`) + `auto_rules_json` |
| 2 | Quick model switch | `station_route_pin` / the deck dropdown |
| 3 | API list sorting | `station_routes_list` sort=`manual/cost/reliability/speed/frequent/name` |
| 4 | Token cost | `station_model_set` (USD per 1M in/out) → usage cost estimates |
| 5 | Request limits | per-route hourly/daily caps, `limit_warn_pct` bell warnings |
| 6 | Response time | real latency measured between the before/after hooks |
| 7 | Availability | station ping statuses gate every route decision (dead → skipped) |
| 8 | Context support | model metadata `context_k` |
| 9 | Multimodal | model metadata `multimodal` |
| 10 | Server region | model metadata `region` |
| 11 | System prompts | the prompt library + NULL1 modes |
| 12 | Answer formats | model metadata `formats` |
| 13 | Multi-agent chains | `station_chain` (up to 5 models, `{prev}` between steps) |
| 14 | Usage history | `station_usage` buckets + `frequent` sorting |
| 15 | Markup compat | model metadata `formats` |
| 16 | Endpoint monitoring | the economical station pings (unchanged core) |
| 17 | Error logging | ping history + usage errors + `last_error` |
| 18 | Notifications | bell alerts on outages (`outage_alert_after_min`) + limits |
| 19 | NULL1 prompts | identities from `custom.temple.sigil`; modes `manual/auto/first_connect/off` |
| 20 | Override | `default_on: true`, priority **150** (the LAST routing word, after ways-pro 100), `override_mode` config |
| 21 | Failover chain | dynamic spec + up to 3 fallback routes (kernel-capped), dead routes skipped |
| 22 | Version pinning | `pinned_model` + `station_check_versions` (live /models watch) |
| 23 | Prompt library | `station_prompt_set` bound to model > server > NULL1 class |
| 24 | A/B test | `station_ab_test` — one prompt, two targets, side by side |
| 25 | Local models | Ollama / llama.cpp as full citizens (loopback http, `self-hosted`) |

## What the Station keeps (v1, unchanged contract)

Address book CRUD, economical pings (min interval, daily fuse, TTL cache,
429 backoff, stop-crank), batches, statuses, history, HTML report, JSON
export/import WITHOUT secrets.

## Routing discipline (stability first — the owner's #1 ask)

- **Hooks never raise.** A manager bug is a `fail-open` trace line, never a
  blocked chat.
- **Dead routes are skipped** (status from the pings; limits burned; mode off).
- **The kernel stays the last resort**: a failed dynamic provider is a trace
  line, then the fallback specs, then the built-in OR-chain.
- **Override is a config choice**: `always` (default — the manager pins every
  call), `auto` (rules may replace bindings, pin still wins), `off` (the
  manager leaves the LLM path alone).

## The NULL1 souls distribution

Temple stays the single issuer (`temple_sigil_issue`). The Manager learns
`agent ↔ sigil ↔ class` passively from `custom.temple.sigil` (the
null1-core pattern) and binds souls to routes: `agent > sigil > class`,
by `station_bind_set` or automatically (`null1_assign_mode`:
`auto_class` uses `class_route_<class>`, `round_robin` walks the usable
routes). The NEXT soul: issue it with temple, the Manager does the rest.

## The deck (optional console)

```
python3 station_deck.py serve --data-dir <data>/plugins/diagnostics-station \
    --port 8761 --token <secret>
```

`ui/deck.html`: the quick-switch dropdown, the failover table with today's
calls/latency/cost, the price sheet, the prompt library, the souls map.
Loopback-only bind, bearer token, read-mostly (the ONLY write is the pin).

## Config (Plugins page — every key has a tooltip)

| Key | Default | Meaning |
|-----|---------|---------|
| `override_mode` | `always` | the Override switch (always/auto/off) |
| `auto_select` | `on` | the rule classifier on/off |
| `auto_rules_json` | — | `[{"match": "code", "route": "r-big"}, ...]` |
| `max_fallbacks` | `3` | failover depth (kernel caps 1+3) |
| `route_timeout_sec` | `45` | per-call timeout for dynamic specs |
| `limits_enabled` | `on` | enforce route caps |
| `limit_warn_pct` | `80` | one bell warning per route per window |
| `outage_alert_after_min` | `10` | point 18 notifications |
| `null1_prompt_mode` | `manual` | manual/auto/first_connect/off |
| `null1_assign_mode` | `manual` | manual/auto_class/round_robin |
| + v1 keys | | pings (interval, fuse, TTL, timeout, degraded) |

## Tests

`python3 tests/test_diagnostics_station.py` (the pack battery) — the
contract battery plus the Manager section: manifest hooks/priority,
decision engine (order/rules/pin/bindings), the hook roundtrip, NULL1
prompt modes, usage recording, A/B, the souls map, the deck files.
