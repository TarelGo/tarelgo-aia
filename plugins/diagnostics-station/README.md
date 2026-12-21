# diagnostics-station (Station / Radar, Plugin API >= 1.2)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

An address book of LLM providers and persistent connections in the style of
a server-browser (CS): a permanent list, statuses, ping, sorting, categories,
smart economical pings, history and export. Extends `net-doctor` (llm_ping /
net_probe) and `tarelgo-logs`; does not break `diagnostics-dashboard`.

Ships **disabled** — enable from **Settings -> Plugins**.

## The record

```json
{
  "id": "openrouter-deepseek-free",
  "label": "OpenRouter · DeepSeek Free",
  "provider": "openrouter",
  "base_url": "https://openrouter.ai/api/v1",
  "model": "deepseek/deepseek-chat:free",
  "category": "free",
  "tags": ["llm", "openrouter", "free"],
  "api_key_ref": "secret:openrouter_main",
  "enabled": true,
  "ping_policy": {"min_interval_sec": 60, "max_per_day": 200, "timeout_sec": 10},
  "last": {"status": "ok", "http_code": 200, "latency_ms": 340, "error": null,
           "pinged_at": "2026-12-18T12:00:00"}
}
```

Categories: `free | paid | self-hosted | ru | cn | global | custom`.
Statuses: `ok (green) | degraded (yellow) | down (red) | auth_failed (red) |
rate_limited (orange) | unknown (grey)`.

## Secrets

The record stores **only** `api_key_ref` (e.g. `secret:openrouter_main`).
Values live in AIA's Fernet-encrypted secret store — declare them on the
**Plugins page** using the manifest-declared keys (`openrouter_main`,
`groq_main`, `gemini_main`, `custom_1..4`). Export/import NEVER carries
secret values.

## Actions

| Action | What it does |
|---|---|
| `station_list` | list with filters (`category`, `status`, `enabled`, `tag`) and sorting (`latency`, `status`, `last_ping`, `label`) |
| `station_add` / `station_edit` / `station_remove` | address book CRUD |
| `station_ping` | one server: min interval, daily fuse, TTL cache, backoff |
| `station_ping_selected` | chosen ids, batch per call, stop-crank aware |
| `station_ping_all` | all enabled, batches of N (default 3) per call — call repeatedly until "0 remaining" |
| `station_stop` / `station_resume` | the STOP-CRANK: queue cleared, no new pings until resume |
| `station_status` | summary: how many ok/degraded/down/rate_limited/auth_failed/unknown |
| `station_export` / `station_import` | JSON round-trip without secrets |
| `station_history` | last pings (per server or global, newest first) |
| `station_report` | self-contained HTML report with colored badges + history sparkline into the plugin data dir |

### Example ping_all patrol

```json
{"op": "THEN", "items": [
  {"act": "station_ping_all", "params": {"batch": 3}},
  {"act": "station_status", "params": {}}
]}
```

Auto-ping: schedule a patrol task that calls `station_ping_all` on a
schedule — the built-in auto-ping is intentionally off (spec: optional, off
by default).

## Ping logic (smart and economical)

- Per-endpoint `min_interval_sec` (default 60 s): re-pings inside the window
  are refused with `next_allowed_at` or served from cache.
- Daily fuse `max_per_day` (default 200) per server.
- Ping result cache TTL 300 s (configurable).
- 429: respects `Retry-After` + exponential backoff window; 401/403:
  `auth_failed` and no hammering.
- `station_stop` engages the stop-crank; nothing pings until
  `station_resume`.
- `ping_all`/`ping_selected` move in small batches so one action never
  approaches the kernel's action watchdog (20 s); the result always tells
  how many servers remain.

## Storage

Private SQLite DB in the plugin data dir (`data/plugins/diagnostics-station/station_db`):
`station_servers` + `station_history` (last 200 pings per server) + kv
(stop-crank, backoff counters). Exports land next to it
(`station-export.json`, `station-report.html`).

## License

MIT — (c) 2026 TarelGo ecosystem.
