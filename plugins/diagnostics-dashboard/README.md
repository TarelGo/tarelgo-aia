# diagnostics-dashboard — the aggregate dashboard for TarelGo AIA

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
**The aggregator**: does not duplicate the logic of `net-doctor` and `tarelgo-logs`
but calls their ready-made actions through the kernel primitive
(`ctx.action_call`, with fallbacks to the `call_action` / `plugin_action`
names) and merges them into four cards. Stdlib only, no network of its own
(`permissions.network: []`), stores no secrets.

| Action | What it does |
| --- | --- |
| `dash_overview` | full overview: `network` (net_report) + `logs` (log_health + log_stats) + `providers` (llm_ping for each) + `partial` + `warnings` + `generated_at` |
| `dash_providers` | status of the LLM providers from `dash_providers_list`: `[{name, status, latency_ms}]`, status is the provider's HTTP code (200/401/...) |
| `dash_errors` | latest errors from tarelgo-logs (log_search) over the `dash_errors_minutes` window — older ones are filtered out |
| `dash_health` | brief status `ok / degraded / down` + the dependency map + the slow-call counter |

## Dependencies — the plugin must live with partial availability

| State | Behavior |
| --- | --- |
| Both dependencies enabled | full card, `partial: false` |
| One disabled / not answering | `partial: true` + `warnings: ["tarelgo-logs unavailable (... )"]` — the rest of the card stays |
| Both disabled | a card with `network: null, logs: null`, health → `down`, note "enable them on the Plugins page" |
| The kernel has no action-call primitive | deps → `no-call-primitive`, warnings with a hint; never a crash |
| A call slower than `dash_timeout_sec` | marked `slow call` in warnings, the `slow_calls` counter in health |

`dash_show_partial=false` — strict mode: an unavailable dependency rejects
the overview with a clean error (partial cards are on by default).

## Cache, auto-enable, audit

- **Cache** `dash_cache_ttl_sec` (30 s) — a dashboard polled by the panel
  every five seconds does not hammer the dependencies; `params.refresh=true`
  bypasses it.
- **`dash_auto_enable_dependencies`** (**false** by default): on load, try
  to enable net-doctor and tarelgo-logs through the kernel's pride right
  (`ctx.plugin_enable`); a kernel refusal or a missing right is only a
  warning and a `deps.auto_refused` record in the audit, never a silent
  flip.
- **Every call goes to the security-audit** `data/plugins/diagnostics-dashboard/
  audit.jsonl` (overview/providers/errors/health/cache.hit/deps.*), events
  on the bus `custom.tarelgo.dash.*`.
- UI: with `provides_ui_config: false` — output through the notify-hub
  (Telegram/Discord) or an action in the Trail; the simple panel is on the
  roadmap.

## Trail example

```
dash_health → IF degraded → dash_overview → notify_admin
→ ELSE dash_providers (the morning status into the chat)
```

## Installation

1. Copy the folder into `plugins/` of the main repo → **Rescan** → **Enable**.
2. Enable net-doctor and tarelgo-logs (for the full picture; without them —
   partial cards, which is the normal mode).
3. Config: the provider list (`dash_providers_list`), the error window,
   the cache TTL. No bridge and no secrets needed.

## Tests

`python -m pytest tests/ -q` — 20 tests, fully offline: both dependencies
enabled / one disabled / both disabled / the kernel without the call
primitive / slow call, cache and refresh, the error window with old entries
filtered out, the health map ok/degraded/down, auto-enable (off by default,
the pride-right call, a kernel refusal), the audit of every call.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- On the roadmap: a provides_ui_config panel (a Network / Logs / Providers
  table + a Refresh button), the overview snapshot history, threshold alerts.
