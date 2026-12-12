# TarelGo AIA

**AIA — Autonomous Intelligence Agents.** A free, featherweight orchestrator
for a pride of AI agents: one master **AIA**, a family of worker **AIKI**
(managed agents acting over whitelisted HTTP connects), and reasoning
**NEURO** agents you create from a chat and categorize by the top-10 world
AI model families. Extendable through **plugins** — thin kernel, thick
plugins, **MCP native** via the bundled `mcp-bridge`.

Part of the **TarelGo** ecosystem — [tarelgo.com](https://tarelgo.com)
(neighbors: Gate, Gate AI, Captcha AI, Pay).

> **AIA thinks. NEURO reason. AIKI act.**

---

## Live demo (static walkthrough)

The repository is private for now — the demo lives on the site instead.
Every page below is a **static preview with sample data**: same layout, same
design tokens as the real admin panel, but every action is disabled.

| Page | Preview |
|---|---|
| Demo hub | <https://tarelgo.com/aia/> |
| Dashboard | <https://tarelgo.com/aia/demo_admin_panel/> |
| Pride · AIKI | <https://tarelgo.com/aia/demo_aiki/> |
| Pride · NEURO | <https://tarelgo.com/aia/demo_neuro/> |
| Connects | <https://tarelgo.com/aia/demo_connects/> |
| Tasks | <https://tarelgo.com/aia/demo_tasks/> |
| Patrol | <https://tarelgo.com/aia/demo_watch/> |
| Journal | <https://tarelgo.com/aia/demo_runs/> |
| Events | <https://tarelgo.com/aia/demo_events/> |

Serve your own copy: upload the [`demo/`](demo/) folder to any static path —
each subfolder carries its own `index.html`, so a plain directory index is
enough (nginx: `location /aia/ { alias /var/www/.../aia/; index index.html; }`).

---

## Why this exists

- Runs on a small VPS next to heavier apps: **no Docker**, FastAPI + SQLite +
  APScheduler, roughly 150–200 MB RAM, ~1–2 workload spikes per day.
- **All free LLM tiers**: an OR-chain across Gemini -> Groq -> OpenRouter
  (`:free`), tried until first success, fully logged. Per-provider model and
  key overrides live on the Settings page and win over `.env` without a
  restart.
- Everything is yours: no third-party platforms, no fair-code licenses,
  MIT licensed.

## The pride

| Role | Meaning | In the pride |
|---|---|---|
| **AIA** | Autonomous Intelligence Agents (master) — *Prime (Manager)* | Takes orders from the Architect, drafts task lists, reports |
| **AIKI** | worker agents (from Japanese 合気, "joining energy", with the AI monogram at the core) — *Hunter (Worker)* | Hold connects, run one action tree per patrol window |
| **NEURO** | chat-based reasoning agents — *Advisor (Thinker)* | Write, summarize, translate; categorized by world AI family |

One agent can be a single actor in several roles; the **Pride** page sorts,
searches, tags and clones everyone. (The ROLE column was called BREED before
v0.4.2; the DB and YAML field stays `breed` for compatibility.)

## Feature map

- **Pride** — AIA / AIKI / NEURO in one list: search, filters, sorting,
  categories, tags, clone (an AIKI clone carries its bindings and tasks;
  v0.4.2: the clone is born with a real name, secrets are not copied),
  role badges with hover hints, YAML export/import for mass setup.
- **Connects** — protocol (`http`/`https`), host, port, path, API key
  (Fernet-encrypted at rest, shown masked like `sk-****7f3a`), per-connect
  domain whitelist and daily quota. A one-click connection test that sends
  the same protocol and credentials as real scheduled runs. Each connect
  has a **network type**: `public` (strict — only its own host plus the
  whitelist) or `internal` — TarelGo microservices live on the same VPS, so
  loopback/private targets (Discourse in Docker on `127.0.0.1:8800`,
  `172.16.0.0/12` containers) are allowed without whitelisting every IP;
  `AIA_ALLOW_INTERNAL_NETWORKS=0` turns the escape hatch off server-wide.
  An optional **Host header override** makes name-based vhosts (Discourse
  strictly checks `Host:`) answer loopback calls instead of 404-ing.
  v0.4.0: the **TarelGo Ecosystem Connector** — switch a connect's service
  type to *TarelGo Gate AI Proxy* and give it one public Base URL (e.g.
  `https://your-domain.example/api/proxy`): AIA talks to your Gate AI
  gateway, the gateway reaches the inner service (Discourse, Referral,
  Shortener) and adds the inner `Host`/`Api-Key` headers itself. Gate
  connects authenticate with the shared `AIA_SERVICE_TOKEN` (bearer) when
  no per-connect key is stored, while agents pass their own identity per
  call via `http_call` headers (`X-Agent-Key`, `X-Agent-Username`) — every
  custom header rides through untouched.
- **Bindings** — the patrol day-plan lives on the connect<->AIKI pair:
  time window, deterministic jitter, runs/day, weekdays, "monitor first".
- **Action trees** — `THEN`, `AND`, `OR` (fallback chains), `XOR` (one
  random action — the "one human action per day" pattern), `IF/ELSE`,
  `NOT`, `NOR`, `NAND`; nesting depth configurable (`AIA_TREE_MAX_DEPTH`,
  default 3, cap 5); **dry-run** evaluates the tree against current facts
  before anything real happens; a hard execution fuse (`AIA_TREE_MAX_ACTIONS`,
  default 30) fails a looping run loudly instead of burning quota; every
  action runs under a wall-clock watchdog (`AIA_ACTION_WATCHDOG_SEC`,
  default 240 s) so one hung LLM call can no longer freeze the run.
- **Tasks & variables** — every action's params are rendered against the
  run context before execution: `{text}` (LLM draft), `{read_text}` (last
  page read), `{response.field.sub}` (last HTTP response, JSON-parsed;
  dotted index works for arrays: `{search.results.0.url}`), `{status_code}`,
  and anything saved by `store` or written by plugin actions into the same
  variables (`{mcp.text}`, `{guard.verdict}`, `{search.text}`, `{file.text}`)
  — so a tree can create a resource, extract its key and use it in the next
  request's URL, body or headers (`Authorization: Bearer {my_key}`). Unknown
  placeholders stay visible instead of silently becoming empty strings.
  Variables survive HITL pauses.
- **Patrol** — a live day-plan of every AIKI binding; missed patrol turns
  red; 3 consecutive failures (`AIA_FAIL_STREAK`) auto-quarantine the AIKI.
  **Clear Quarantine** on the Pride card and the agent page releases the
  agent AND resets the failure counter — no raw SQLite — and the
  auto-quarantine itself can be disabled while testing (Settings toggle or
  `AIA_AUTO_QUARANTINE=0`).
- **Journal** — every run on record: tree trace, executed actions, provider
  OR-chain trace, tokens, duration. A failed run carries the FIRST failing
  action's own detail (watchdog, rate limit, refusal) in the error.
- **Events** — the bell: missed patrols, failures, quarantine, publishes,
  proposals waiting for a human.
- **Chat** — talk through the provider chain, save profiles into the pride
  with a world-AI family tag.
- **Cleanup** — sweep rows one by one, by saved filters (a "runaways"
  filter: 3+ fails in a row or silent for N hours), or everything of a kind.
  Trash with 7-day restore, hard purge requires typing `DELETE`, SQLite
  backup taken before any mass deletion. `audit_log` never auto-deletes.
- **Kill switch** — one button stops the entire pride.
- **AI safety (v0.4.2)** — the pride can grow without trashing the forum:
  - **Idempotency**: every real publish lands in a `pub_dedup` ledger; the
    same agent posting the same text into the same topic is skipped with
    `ok: true`, *"Skipped duplicate"* — zero HTTP calls on the skip.
  - **`max_per_day`**: optional cap per publishing action; exceeding it
    fails loudly with an event-bell warning.
  - **429 respect**: connector actions read `Retry-After`, wait ONCE
    (capped by `AIA_RETRY_AFTER_MAX_SEC`, default 120 s) and retry; a
    bigger demand fails the action instead of hammering the server.
  - **"Propose, don't publish"**: `discourse_post_reply` with
    `require_approval: true` stores the exact draft, drops a proposal into
    the HITL queue (the transport announces it in your chat) and pauses the
    run; only an **Approve** sends the SAVED draft — reject/expiry sends
    nothing. Silence never approves an action.
  - **LLM timeouts**: `LLM_TIMEOUT_SEC` (default 120 s) — Gemini thinks for
    over a minute sometimes; editable at runtime on Settings → LLM providers.
- **Human-in-the-loop** — the core action `wait_approval` pauses a run
  (status `waiting`), the interpreter stack is serialized into the run row,
  and a human verdict (Approve / Reject on the run page, or from chat
  through a transport plugin) resumes the tree exactly where it stopped.
  Verdict application is serialized — two transports racing on the same
  approval cannot double-execute the tree. An unanswered approval expires
  and counts as **REJECT**.
- **Plugins (API 1.3)** — manifest-driven (`plugin.yaml`),
  capability-scoped (network / secrets / fs / config / approvals / tasks /
  pride), with admin-editable settings (+ hover `tip:` per field),
  hook-based lifecycle (`on_load`, `on_unload`, `on_error`), hard timeouts
  with a *degraded* flag: a hung or crashing plugin can never take the
  kernel down. Nine bundled plugins ship in `plugins/`:
  - `net-doctor` (v0.4.4) — the network doctor: DNS + TCP + TLS probes
    (certificate expiry days), system-vs-public resolver cross-check,
    LLM API liveness (a keyless 401 still proves the link); one
    `net_report` action is a whole patrol task.
  - `tarelgo-logs` (v1.1) — TarelGo Logs: structured JSONL event log in
    the kernel-jailed data dir (levels, tags, agent, run), rotated;
    trees write milestones with `log_event` / `log_mark` and read them
    back with `log_tail` / `log_stats` — greppable on the VPS with jq.
    v1.1 adds `log_digest`: a compact human-readable digest of the last
    N hours (counts by level, top tags, the latest warn/error lines) —
    pair it with `discourse_post_reply` in a scheduled patrol tree and
    the pride posts its own daily report to Discourse.
  - `mcp-bridge` (v1.1, **MCP native**) — connect any Model Context
    Protocol server over Streamable HTTP (url entries) or spawn a LOCAL
    MCP server over stdio (command entries — argv, no shell, minimal env);
    its tools become tree actions (`mcp_ping` / `mcp_tools` /
    `mcp_call`), results land in run variables; a crashed stdio process
    respawns on the next call.
  - `text-guard` (v0.4.3) — the pride's immune system: a local, zero-network
    filter (banned words/domains/regexes, links, CAPS, length) before any
    publish; `mode: block` fails loudly, `mode: flag` pairs with
    `require_approval`.
  - `searxng-search` (v0.4.3) — the pride's eyes: web research through your
    own self-hosted SearXNG (no API keys), normalized results and an
    LLM-ready `{search.text}` for generate_text prompts.
  - `files-io` (v0.4.3) — the pride's scratchpad: read/write/list UTF-8
    files inside the kernel-jailed `data/plugins/files-io/` sandbox.
  - `telegram-approval` and `discord-approval` (free transports) — announce
    pending approvals in your chat and resolve them with `approve 12` /
    `!aia approve 12`; add `telegram_send` / `discord_send` tree actions.
    Allowlist-based: only your user ids can issue verdicts, every verdict
    is attributed to its chat user in the journal. The Telegram setup
    wizard: paste the BotFather token, press Start in the bot — chat_id and
    allowed users are captured automatically. No curl, no terminal.
  - `example-hello` (ships disabled) — the minimal reference skeleton.
- **Interface** — the sidebar is ordered by daily usage (Connects → Tasks →
  Pride → Patrol → Journal → Events → Chat → Plugins → Cleanup → Settings →
  Dashboard), hover tooltips on every form field (toggle `Enable tooltips`
  off in Settings), copy-paste JSON examples for action trees, one-click
  template autofill in the task form, a real favicon, sortable tables with
  multi-select delete, **Used by** reference links on Connects, a live
  **server clock** (UTC) under the logo, and a brand mark that links to the
  Dashboard. On narrow windows the sidebar collapses to first-letter chips.

## Security posture (the panel must be hostile to strangers)

1. Hidden panel path (`AIA_ADMIN_PATH`) — anything else answers plain 404
2. Passphrase hashed with **argon2id**
3. **TOTP 2FA** (RFC 6238) — secret stored encrypted, QR + otpauth URI at setup
4. Login rate limiting: 5 fails -> 15 min block, exponential escalation
5. **HMAC-signed session cookie**: HttpOnly, SameSite=Strict, Secure flag
   (enable `AIA_HTTPS_ONLY=1` behind TLS), 30-minute sliding TTL,
   cookie scoped to the hidden path. The login form offers
   **"Keep me signed in"** (`AIA_SESSION_REMEMBER_DAYS`, default 30 days) —
   the session then survives browser restarts for a comfortable daily use,
   everything else stays hostile to strangers.
6. **CSRF tokens** on every POST
7. Optional client-IP allowlist (`AIA_IP_ALLOWLIST`)
8. Secrets encrypted with Fernet (master key file, 0600)
9. Full **audit log** of admin actions
10. Outbound HTTP locked to per-connect domain whitelists (the connect's
    own host is always allowed; the `internal` network type additionally
    opens loopback/private targets on purpose — disable with
    `AIA_ALLOW_INTERNAL_NETWORKS=0`). Plugin network capabilities are
    declared per manifest and shown on the Plugins page.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# generate the hidden panel path and put it into .env:
python -c "import secrets; print('panel-' + secrets.token_urlsafe(16))"

uvicorn aia.web.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/<your hidden panel path>` — the first-run setup
wizard asks for a passphrase (16+ chars) and TOTP enrollment. Demo data (a
safe loopback connect, 2 AIKI, 1 NEURO, 2 tasks) is seeded automatically.

Add provider keys to `.env` (any subset works — the chain skips the empty
ones), or later through the panel: **Settings → LLM providers**.

```
GEMINI_API_KEY=...
GROQ_API_KEY=...
OPENROUTER_API_KEY=...
```

### Production

`deploy/tarelgo-aia.service` (systemd, no Docker) +
`deploy/nginx.conf.example` (TLS via certbot). Set `AIA_HTTPS_ONLY=1`,
point `AIA_PUBLIC_URL` at your domain, optionally set `AIA_IP_ALLOWLIST`.

`/health` is the unauthenticated liveness probe.

## Plugins in 60 seconds

A plugin is a folder with a manifest; discovery is strict, loading is
explicit (enable on the Plugins page), and every capability is declared:

```yaml
name: my-plugin
version: 1.0.0
api: ">=1.2"
entry: plugin.py
permissions:
  network: [api.example.com]
  secrets: [token]
  fs: false
  config:
    - {key: chat_id, title: "Chat to serve", default: "", tip: "Numeric chat id"}
actions:
  - name: my_action
    description: does one thing
    function: action_my_action
```

Rules that make this safe on a small VPS:

1. Every hook and plugin action runs on a worker pool with hard timeouts.
2. A timeout or crash marks the plugin `degraded` and returns
   `(False, reason)` to the run — the kernel never falls with it.
3. Secrets are Fernet-encrypted under a plugin-only namespace and
   decrypted only at call time.
4. `ctx.http()` is locked to the hosts declared in `permissions.network`.
5. Trees referencing a disabled plugin action validate fine and fail
   gracefully at run time with a clear message — nothing crashes.
6. A plugin action may write structured results into the run variables —
   later nodes read them as `{var.field}` (see `mcp_call`, `text_guard`,
   `searxng_search`, `files_read`).

Full contract: [docs/PLUGIN_API.md](docs/PLUGIN_API.md).

## Action tree in 60 seconds

```json
{
  "op": "THEN",
  "items": [
    {"act": "discourse_read_topic", "params": {"topic_id": "42"}},
    {"act": "searxng_search", "params": {"query": "{read_text}", "limit": "5"}},
    {"act": "generate_text",
     "params": {"prompt": "Reply to this topic using the research.\n\nResearch:\n{search.text}\n\nTopic:\n{read_text}"}},
    {"act": "text_guard", "params": {"mode": "block"}},
    {"act": "discourse_post_reply",
     "params": {"topic_id": "42", "require_approval": "true"}}
  ]
}
```

- `OR` chains are the universal fallback pattern: providers
  (`OR(gemini, groq, openrouter)`), backup endpoints, spare sources.
- `XOR` picks one action at random — the human-like "1 action per day".
- Guards (`NOT`, `NOR`, `NAND`, `IF`) read conditions: `posted_today`,
  `has_new_replies`, `is_banned`, `ran_already_today`, ...
- `{text}` placeholders are replaced by the output of `generate_text`.

Actions available in v0.4.4 — kernel: `visit_read`, `check_replies`,
`http_call`, `post`, `comment`, `like`, `discourse_read_topic`,
`discourse_post_reply` (idempotency, `max_per_day`, propose-mode),
`generate_text`, `store`, `notify_admin`, `wait_approval` (HITL pause);
bundled plugins: `telegram_send`, `discord_send`, `mcp_ping`, `mcp_tools`,
`mcp_call`, `text_guard`, `searxng_search`, `files_write`, `files_read`,
`files_list`, `net_probe`, `net_dns_check`, `llm_ping`, `net_report`,
`log_event`, `log_mark`, `log_tail`, `log_stats` — plus anything your
enabled plugins register.

`http_call` (and every HTTP action) captures its response: JSON responses
become `{response.field.sub}` for later actions, non-JSON wraps as
`{response.raw}`. `store` saves any of those into a named variable:
`{"act": "store", "params": {"var": "my_key", "path": "response.api_key"}}`.

## Data & maintenance

- SQLite at `data/aia.db` (WAL). Nightly backup to `data/backups/` (7 kept),
  manual backup from Settings, automatic pre-mass-delete backup.
- Retention: runs older than `AIA_RUNS_RETENTION_DAYS` (default 30) are
  pruned nightly; trash purges after `AIA_TRASH_DAYS` (default 7);
  expired `wait_approval` verdicts resolve as REJECT nightly.
- `audit_log` and `login_attempts` are never auto-pruned.

## Glossary

| Term | Meaning |
|---|---|
| The Pride | the agent family as a whole — intentional, not a herd |
| AIA | the master agent role (Prime); also the project name |
| AIKI | managed worker agent (one AIKI, many AIKI) — Hunter |
| NEURO | chat-created reasoning agent, tagged by world AI family — Advisor |
| Connect | an external endpoint a AIKI holds (host/port/path/key) |
| Binding | the connect<->AIKI pair carrying the patrol day-plan |
| Patrol | the page where you see who walked, who missed, who failed |
| Plugin | a manifest-driven extension adding action types and hooks |
| MCP | Model Context Protocol — the open tool-plug standard the bridge speaks |
| Approval | a human verdict on a paused (HITL) run: approve / reject |
| waiting | run status: paused on `wait_approval`, resumes on a verdict |

NEURO family taxonomy: top-10 world AI model families by public leaderboards
(Artificial Analysis Intelligence Index, BenchLM frontier top-10,
BenchLeader), verified December 2026 — Anthropic, OpenAI, Google, Moonshot AI,
Alibaba, xAI, Tencent, DeepSeek, Zhipu, Mistral AI, plus `Other`.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
