# net-doctor — network & LLM connectivity diagnostics

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

The eyes of the pride. Five actions that answer, on schedule or before an
important tree: **is the network healthy, is DNS lying, are the LLM APIs
reachable — and is the disk about to drown the audit journals?** Designed
for the weakest link of a small VPS — the network and the disk ceiling.



| Action | Answers | Run variable |
|---|---|---|
| `net_probe` | DNS resolves? TCP connects? TLS certificate valid, how many days left? | `{probe.results}` |
| `net_dns_check` | Does the system resolver answer the same as 1.1.1.1 / 8.8.8.8? | `{dns.results}` |
| `llm_ping` | Is each LLM API reachable (Gemini / Groq / OpenRouter / OpenAI / Anthropic / yours)? | `{llm_ping.results}` |
| `net_report` | All of the above in one compact text — perfect for a daily patrol task | `{report.text}` |
| `disk_check` | Free disk space vs the audit-wave thresholds (default: warn below **10% free** or **500 MB** free, `disk_min_percent` / `disk_min_mb`) — the security journals are archived, never deleted, so the disk is their ceiling. An unhealthy verdict shouts `custom.disk.low` onto the event bus (once per hour) where security-audit records it | `{disk.results}` |

Stdlib + httpx only. No background threads, no new dependencies.

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` (empty, on purpose) | Probe targets are **admin-configured** in the config fields below; they cannot be declared statically. The plugin opens its own socket/httpx connections to exactly those hosts and nothing else — **no host ever comes from a tree param** (same model as `mcp-bridge`). |
| `secrets` | `llm_keys_json` | Optional API keys for authenticated liveness checks. Fernet-encrypted at rest. |
| `fs` | false | No filesystem access. |
| `config` | 8 fields | See below. |

> **Read `plugin.py` before enabling** — that is the rule for every plugin
> that dials out beyond `ctx.http()`, and net-doctor dials out.

## Config (Plugins page)

- **hosts** — comma-separated hostnames to watch (max 20). Default:
  `api.groq.com, generativelanguage.googleapis.com, openrouter.ai`.
  A tree's `hosts` param can only **pick a subset by name**; unknown names
  are a clean error, never new targets.
- **port** — TCP port for `net_probe` (default `443`; per-call override by
  a tree param is allowed, the host list is not).
- **timeout_sec** — per-operation timeout 1–15 s (default `3`). One action
  call must fit inside `AIA_PLUGIN_ACTION_TIMEOUT` (default 20 s). Budget:
  ~2 s per host for probe + DNS cross-check, ~3 s per provider for
  `llm_ping`; `net_report` caps the sweep at 8 hosts. Raise the env var for
  bigger sweeps.
- **dns_servers** — resolvers for the DNS cross-check (`ip` or `ip:port`,
  default `1.1.1.1,8.8.8.8`). Internal hosts (loopback/private) are skipped.
- **endpoints_json** — optional JSON `{provider: url}` adding or overriding
  `llm_ping` targets, e.g. `{"vllm": "https://llm.example.com/v1/models"}`.
- **allow_insecure** — `1` lets `net_probe` skip certificate verification
  for **public** hosts (self-signed/pinned TLS). Internal hosts never
  verify anyway — and every unverified probe is logged as a warning, so
  the gap never hides. Keep `0` unless you need it.
- **disk_min_percent** — `disk_check` turns unhealthy below this percent
  of free space (default `10`).
- **disk_min_mb** — `disk_check` also turns unhealthy below this many MB
  free (default `500`).

## Secret `llm_keys_json` (optional)

```json
{"gemini": "AIza...", "groq": "gsk_...", "openrouter": "sk-or-..."}
```

Semantics are honest by design:

- **without a key** — the provider endpoint answers `401`; DNS + TCP + TLS
  + HTTP all worked, so it counts as `up (auth required)`;
- **with a key** — `200` is the only `up`; a `401` with a key present is
  `auth-failed` (and the action fails, so a patrol task notices).

Key headers per provider are handled for you (`x-goog-api-key`,
`x-api-key` + `anthropic-version`, or `Authorization: Bearer`).

## Recipes

Daily patrol (Tasks page — schedule, no code):

```json
[
  {"act": "net_report", "params": {}},
  {"act": "store", "params": {"text": "{report.text}"}},
  {"act": "telegram_send", "params": {"message": "AIA patrol:\n{report.text}"}}
]
```

Pre-flight check before a publishing tree (XOR guard):

```json
{"act": "llm_ping", "params": {"providers": "gemini,groq"}}
```

— a `False` here sends the tree down its fallback branch instead of
burning the run on a dead network.

Watch the Discourse container itself:

```json
{"act": "net_probe", "params": {"hosts": "127.0.0.1", "port": 8800, "tls": "0"}}
```

## Honest limitations (v1)

- Probes are TCP/TLS-level: no HTTP content assertions (that is
  `mcp_ping` / connect tests' job).
- The DNS cross-check compares **answer sets** (CDNs rotate legitimately;
  the system answer must merely intersect the public one).
- Certificate expiry uses `ssl._ssl._test_decode_cert` for unverified
  peers — a stable but private CPython API; wrapped in try/except and
  never fails a probe.
- UDP DNS queries are minimal A-lookups (no TCP fallback, no DNSSEC).
