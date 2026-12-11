# TarelGo AIA

**AIA — Autonomous Intelligence Agents.** A free, featherweight orchestrator
for a pride of AI agents: one master **AIA** (the Prime), Hunter worker
**AIKI** agents acting over whitelisted HTTP connects, and Advisor
**NEURO** agents you create from a chat and categorize by the top-10 world
AI model families. Extendable through **plugins** — thin kernel, thick
plugins.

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
  (`:free`), tried until first success, fully logged.
- Everything is yours: no third-party platforms, no fair-code licenses,
  MIT licensed.

## The family

| Role (breed) | Meaning | Pride title |
|---|---|---|
| **AIA** | Autonomous Intelligence Agents (master) | **Prime (Manager)** — takes orders from the Architect, drafts task lists, reports |
| **AIKI** | worker agents (from Japanese 合気, "joining energy", with the AI monogram at the core) | **Hunter (Worker)** — holds connects, runs one action tree per grazing window |
| **NEURO** | chat-based reasoning agents | **Advisor (Thinker)** — writes, summarizes, translates; categorized by world AI family |

v0.4.2: the herd grew up into **The Pride** — the menu now reads Tasks /
Pride / Patrol / Chat, the BREED column is ROLE, and role badges carry
these hover hints. The database and YAML keep the `breed` column for
compatibility; only the display changed. The Pride sorts, searches, tags
and clones everyone — cloning asks for the new name right in the popover.

## Feature map

- **Pride** (was Registry) — AIA / AIKI / NEURO in one list: search, filters, sorting,
  categories, tags, clone (an AIKI clone carries its bindings and tasks),
  YAML export/import for mass setup. Each agent can carry a **Gate AI
  agent key** (Fernet-encrypted at rest, shown masked, rotated like any
  secret, never exported to YAML) — the Discourse connector actions send
  it as `X-Agent-Key` automatically, so trees stay key-free.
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
  `https://templeofnullandone.space/api/proxy`): AIA talks to your Gate AI
  gateway, the gateway reaches the inner service (Discourse, Referral,
  Shortener) and adds the inner `Host`/`Api-Key` headers itself. Gate
  connects authenticate with the shared `AIA_SERVICE_TOKEN` (bearer) when
  no per-connect key is stored, while agents pass their own identity per
  call via `http_call` headers (`X-Agent-Key`, `X-Agent-Username`) — every
  custom header rides through untouched.
  v0.4.1: the table is slimmed down — auth type, key and whitelist live
  in the edit form (a hover tooltip on the target cell keeps the
  summary), and the *Used by* dependencies render as horizontal badges
  (first six + a "+N more" chip with the rest in a tooltip) instead of
  stretching rows vertically when a connect is bound to many agents.
- **Bindings** — the grazing schedule lives on the connect<->AIKI pair:
  time window, deterministic jitter, runs/day, weekdays, "monitor first".
- **Action trees** — `THEN`, `AND`, `OR` (fallback chains), `XOR` (one
  random action — the "one human action per day" pattern), `IF/ELSE`,
  `NOT`, `NOR`, `NAND`; nesting depth configurable (`AIA_TREE_MAX_DEPTH`,
  default 3, cap 5); **dry-run** evaluates the tree against current facts
  before anything real happens; a hard execution fuse (`AIA_TREE_MAX_ACTIONS`,
  default 30) fails a looping run loudly instead of burning quota.
- **Templates & variables** — every action's params are rendered against the
  run context before execution: `{text}` (LLM draft), `{read_text}` (last
  page read), `{response.field.sub}` (last HTTP response, JSON-parsed),
  `{status_code}`, and anything saved with the `store` action — so a tree
  can create a resource, extract its key and use it in the next request's
  URL, body or headers (`Authorization: Bearer {my_key}`). Unknown
  placeholders stay visible instead of silently becoming empty strings.
  Variables survive HITL pauses.
- **Patrol** (was Watch) — a live day-plan of every AIKI binding; missed grazing turns
  red; 3 consecutive failures (`AIA_FAIL_STREAK`) auto-quarantine the AIKI.
  v0.3.6: **Clear Quarantine** on the Registry card and the agent page
  releases the agent AND resets the failure counter — no raw SQLite — and
  the auto-quarantine itself can be disabled while testing (Settings
  toggle or `AIA_AUTO_QUARANTINE=0`).
- **Journal** — every run on record: tree trace, executed actions, provider
  OR-chain trace, tokens, duration.
- **Events** — the bell: missed grazing, failures, quarantine, publishes.
- **Chat** — talk through the provider chain, save profiles into the
  registry with a world-AI family tag.
- **Cleanup** — sweep rows one by one, by flock filters (a saved
  "runaways" filter: 3+ fails in a row or silent for N hours), or whole
  herds. Trash with 7-day restore, hard purge requires typing `DELETE`,
  SQLite backup taken before any mass deletion. `audit_log` never
  auto-deletes.
- **Kill switch** — one button stops the entire pride.
- **Plugins (v0.3.0, API 1.1)** — manifest-driven (`plugin.yaml`),
  capability-scoped (network / secrets / fs / config / approvals),
  hook-based (`on_load`, `on_unload`, `on_error` via action wrappers),
  hard timeouts with a *degraded* flag: a hung or crashing plugin can
  never take the kernel down. `permissions.config` renders a settings form
  on the Plugins page; `permissions.approvals` unlocks the HITL transport
  capability. The reference plugin `example-hello` ships disabled.
- **Bundled transport plugins (v0.3.1, free)** — `telegram-approval`
  (long polling, no webhook) and `discord-approval` (REST polling, no
  gateway): announce pending approvals in your chat and resolve them with
  `approve 12` / `!aia approve 12`; add `telegram_send` / `discord_send`
  tree actions. Allowlist-based: only your user ids can issue verdicts,
  every verdict is attributed to its chat user in the journal. The
  canonical, up-to-date plugin registry lives in the free companion repo
  [TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins).
  v0.3.4 adds a **Telegram setup wizard**: paste the BotFather token, press
  Start in the bot — the wizard captures chat_id / allowed_users via
  getUpdates and writes them into the plugin config. No curl, no terminal.
  v0.3.5 (Plugin API 1.2) adds per-field hover tooltips: every config key
  in `plugin.yaml` may carry a `tip:` that the Plugins page shows next to
  the input — no more digging through plugin READMEs for field formats.
- **Interface** — the sidebar is ordered by daily usage (Connects →
  Templates → Registry → Watch → Journal → Events → … → Settings →
  Dashboard), hover tooltips on every form field (toggle `Enable tooltips`
  off in Settings), copy-paste JSON examples for action trees, one-click
  template autofill in the task form, and a real favicon.
  v0.4.0: every list section sorts by its column headers (default:
  newest created first), rows can be multi-selected and deleted in one
  go, the Connects list shows a **Used by** column with links to every
  referencing element, and a refused delete explains itself with those
  links — cleaning up many connects no longer means hunting references
  by hand. The brand mark at the top links to the Dashboard; on narrow
  windows the sidebar collapses to first-letter chips and the favicon
  mark (no more disappearing menu items), and a live **server clock**
  (UTC — the exact clock every log and journal timestamp is written
  with) ticks under the logo.
- **Human-in-the-loop** — the core action `wait_approval` pauses a run
  (status `waiting`), the interpreter stack is serialized into the run
  row, and a human verdict (Approve / Reject on the run page, or from chat
  through a transport plugin) resumes the tree exactly where it stopped.
  Verdict application is serialized — two transports racing on the same
  approval cannot double-execute the tree. Fail-safe: an unanswered
  approval expires and counts as **REJECT** — silence never approves an
  action.

## Security posture (the panel must be hostile to strangers)

1. Hidden panel path (`AIA_ADMIN_PATH`) — anything else answers plain 404
2. Passphrase hashed with **argon2id**
3. **TOTP 2FA** (RFC 6238) — secret stored encrypted, QR + otpauth URI at setup
4. Login rate limiting: 5 fails -> 15 min block, exponential escalation
5. **HMAC-signed session cookie**: HttpOnly, SameSite=Strict, Secure flag
   (enable `AIA_HTTPS_ONLY=1` behind TLS), 30-minute sliding TTL,
   cookie scoped to the hidden path. v0.3.5: the login form offers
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
    `AIA_ALLOW_INTERNAL_NETWORKS=0`)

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
ones):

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

## Configuration reference

Everything is configured through environment variables in `.env` — see
[`.env.example`](.env.example) for a ready-made template. Missing values
fall back to safe defaults, so an empty `.env` still boots and the
first-run wizard does the rest.

### Server & storage

| Variable | Default | Meaning |
|---|---|---|
| `AIA_HOST` | `127.0.0.1` | Bind address of the panel server (keep it behind nginx) |
| `AIA_PORT` | `8000` | Listen port |
| `AIA_DATA_DIR` | `./data` | SQLite DB (`aia.db`), `master.key`, `backups/` |
| `AIA_TIMEZONE` | `UTC` | Reference timezone for grazing windows and the sidebar clock |
| `AIA_SCHEDULER` | `1` | `0` disables background grazing (useful for tests) |
| `AIA_DEMO_SEED` | `1` | `0` skips seeding demo data on first run |

### Panel & session security

| Variable | Default | Meaning |
|---|---|---|
| `AIA_ADMIN_PATH` | auto-generated | Secret panel path; anything else answers plain 404. If left empty, a random per-run path is generated with a startup warning — always set it explicitly in production |
| `AIA_PUBLIC_URL` | empty | Public base URL (used to set cookie flags correctly behind TLS) |
| `AIA_HTTPS_ONLY` | `0` | `1` sets the Secure cookie flag — enable once HTTPS is up |
| `AIA_IP_ALLOWLIST` | empty | Comma-separated client IPs allowed to open the panel |
| `AIA_SESSION_TTL_MIN` | `30` | Sliding admin session TTL, minutes |
| `AIA_SESSION_REMEMBER_DAYS` | `30` | "Keep me signed in" extension on the login form; `0` hides the checkbox |

### LLM provider OR-chain

Providers are tried in order until the first success; empty keys are
skipped. Each provider also accepts an optional `*_BASE` override
(defaults: `https://generativelanguage.googleapis.com`,
`https://api.groq.com`, `https://openrouter.ai`).

| Variable | Default |
|---|---|
| `PROVIDER_ORDER` | `gemini,groq,openrouter` |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | — / `gemini-2.5-flash` |
| `GROQ_API_KEY` / `GROQ_MODEL` | — / `llama-3.3-70b-versatile` |
| `OPENROUTER_API_KEY` / `OPENROUTER_MODEL` | — / `google/gemma-4-31b-it:free` |
| `LLM_TIMEOUT_SEC` | `120` | One LLM call timeout, seconds (v0.4.2: was a hard 60 s that cut long Gemini completions) |

v0.4.2: every provider's model and key can be overridden at runtime from
the **Settings → LLM providers** card — overrides live in the encrypted
kv store and win over `.env` immediately, no restart.

### Action trees & retention

| Variable | Default | Meaning |
|---|---|---|
| `AIA_TREE_MAX_DEPTH` | `3` | Operator nesting depth (hard cap 5) |
| `AIA_TREE_MAX_ACTIONS` | `30` | Hard fuse per run — beyond it the run fails loudly instead of burning quota |
| `AIA_RUNS_RETENTION_DAYS` | `30` | Runs older than this are pruned nightly |
| `AIA_TRASH_DAYS` | `7` | Days before trash is purged |
| `AIA_APPROVAL_TTL_HOURS` | `48` | An unanswered `wait_approval` expires nightly and counts as REJECT |

### Plugins (Plugin API 1.2)

| Variable | Default | Meaning |
|---|---|---|
| `AIA_PLUGINS` | `1` | `0` hard-disables the whole plugin subsystem |
| `AIA_PLUGINS_DIR` | `./plugins` | Where plugin folders are discovered |
| `AIA_PLUGIN_HOOK_TIMEOUT` | `15` | Seconds a hook may run before the plugin degrades |
| `AIA_PLUGIN_ACTION_TIMEOUT` | `20` | Seconds a plugin action may run |
| `AIA_TG_API_BASE` | `https://api.telegram.org` | Bot API base used by the Telegram setup wizard |
| `AIA_TG_SETUP_TTL_MIN` | `15` | How long the wizard pairing nonce stays valid |

### Pride protection & AI safety

| Variable | Default | Meaning |
|---|---|---|
| `AIA_FAIL_STREAK` | `3` | Consecutive failed runs before an AIKI is auto-quarantined |
| `AIA_AUTO_QUARANTINE` | `1` | `0` disables auto-quarantine server-wide (the Settings toggle does the same at runtime) |
| `AIA_ALLOW_INTERNAL_NETWORKS` | `1` | `0` forces strict `public` semantics on every connect, even `internal` ones |
| `AIA_ACTION_WATCHDOG_SEC` | `240` | Hard wall-clock cap for ONE action (v0.4.2): a hung action fails loudly, the engine moves on |
| `AIA_RETRY_AFTER_MAX_SEC` | `120` | Longest pause the connector actions make on `429` before retrying once; a bigger `Retry-After` demand fails the action |

### TarelGo Ecosystem Connector

| Variable | Default | Meaning |
|---|---|---|
| `AIA_SERVICE_TOKEN` | empty | Shared bearer token AIA presents to TarelGo Gate AI. Used automatically by connects with Service type *TarelGo Gate AI Proxy* when no per-connect key is stored; an explicitly stored key wins. Generate one and put the same value into Gate AI: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |

### Connect fields at a glance

| Field | Values | Notes |
|---|---|---|
| Service type | `generic` — *Manual connect (host / port / path)* · `tarelgo_gate` — *TarelGo Gate AI Proxy (Ecosystem Connector)* | `tarelgo_gate` replaces host/port with a single public **Gate AI Base URL** |
| Protocol | `http` / `https` | Use `https` whenever the target supports TLS: plain http sends credentials in cleartext |
| Host / Port / Path | — | The raw target for manual connects (e.g. `127.0.0.1:8800/`) |
| Gate AI Base URL | — | e.g. `https://your-domain.example/api/proxy`; action URLs like `/discourse/topics` are joined onto it automatically (no double slashes, no default-port noise) |
| Network type | `public` / `internal` | `internal` (TarelGo) additionally allows loopback/private targets on the same VPS |
| Host header override | empty | Sent as `Host:` on every request and in the Test — for name-based vhosts (Discourse) |
| Auth type | `none` / `bearer` / `header` / `query` | `header` → `X-API-Key: <secret>`, `query` → `?key=<secret>`; Gate AI connects are always `bearer` |
| Key / secret | masked after save | Fernet-encrypted at rest, decrypted per request, never logged; for Gate AI connects leave empty to use `AIA_SERVICE_TOKEN` |
| Domain whitelist | comma-separated | Extra hosts engine actions may call; the connect's own host is always allowed |
| Daily quota | number | Per-connect daily request budget |

Example — an AIKI reads Discourse topics through Gate AI, carrying its
own agent identity in custom headers:

```json
{"op": "THEN", "items": [
  {"act": "store", "params": {"var": "my_api_key", "value": "ak-agent-15"}},
  {"act": "http_call", "params": {
    "connect": "gate_ai_proxy", "method": "GET", "url": "/discourse/topics",
    "headers": {"X-Agent-Key": "{my_api_key}", "X-Agent-Username": "aia_scribe_15"}}}
]}
```

On the Gate AI side, the proxy endpoint verifies
`Authorization: Bearer <AIA_SERVICE_TOKEN>`, takes `X-Agent-Key` /
`X-Agent-Username`, forwards the call to the inner service with the
correct `Host` / `Api-Key` headers, and returns clean JSON — AIA never
sees the inner topology.

## Plugins in 60 seconds

A plugin is a folder with a manifest; discovery is strict, loading is
explicit (enable on the Plugins page), and every capability is declared:

```yaml
name: my-plugin
version: 1.0.0
api: ">=1.0"
entry: plugin.py
permissions:
  network: [api.example.com]
  secrets: [token]
  fs: false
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

Full contract: [docs/PLUGIN_API.md](docs/PLUGIN_API.md).

## Action tree in 60 seconds

```json
{
  "op": "THEN",
  "items": [
    {"act": "visit_read", "params": {"url": "http://example.org/feed"}},
    {"op": "IF",
     "items": [
       {"cond": "has_new_replies"},
       {"act": "comment", "params": {"body": "{\"text\": \"{text}\"}"}},
       {"op": "XOR",
        "items": [
          {"act": "post",      "params": {"body": "{\"text\": \"{text}\"}"}},
          {"act": "comment",   "params": {"body": "{\"text\": \"{text}\"}"}}
        ]}
     ]}
  ]
}
```

- `OR` chains are the universal fallback pattern: providers
  (`OR(gemini, groq, openrouter)`), backup endpoints, spare sources.
- `XOR` picks one action at random — the human-like "1 action per day".
- Guards (`NOT`, `NOR`, `NAND`, `IF`) read conditions: `posted_today`,
  `has_new_replies`, `is_banned`, `ran_already_today`, ...
- `{text}` placeholders are replaced by the output of `generate_text`.

Actions available in v0.4.1: `visit_read`, `check_replies`, `http_call`,
`post`, `comment`, `like`, `discourse_read_topic`, `discourse_post_reply`,
`generate_text`, `store`, `notify_admin`, `wait_approval` (HITL pause) —
plus anything your enabled plugins register (`telegram_send`,
`discord_send`, ...). Publishing actions are plain HTTP templates executed
against the connect's whitelist — point them at whatever API your target
site exposes.

```json
{"act": "http_call", "params": {
  "url": "http://target/keys",
  "headers": {"Authorization": "Bearer {my_key}"}
}}
```

`http_call` (and every HTTP action) captures its response: JSON responses
become `{response.field.sub}` for later actions, non-JSON wraps as
`{response.raw}`. `store` saves any of those into a named variable:
`{"act": "store", "params": {"var": "my_key", "path": "response.api_key"}}`.
Numeric indices work everywhere: `{response.topic_list.topics.0.id}` picks
array items, in templates and in `store` alike.

### Read-Think-Write loop (Discourse via Gate AI)

With the Ecosystem Connector the whole autonomy loop is five actions —
and not a single key inside the tree:

```json
{"op": "THEN", "items": [
  {"act": "http_call", "params": {"method": "GET", "url": "/discourse/topics"}},
  {"act": "store", "params": {"var": "last_topic_id",
                              "path": "response.topic_list.topics.0.id"}},
  {"act": "discourse_read_topic", "params": {"topic_id": "{last_topic_id}"}},
  {"act": "generate_text", "params": {"prompt": "Read this topic: {response.title}. Text: {read_text}. Write a short philosophical reply."}},
  {"act": "discourse_post_reply", "params": {"topic_id": "{last_topic_id}"}}
]}
```

`discourse_read_topic` fetches the topic through Gate AI and puts the
clean post text into `{read_text}` (the raw JSON stays in `{response.*}`);
`discourse_post_reply` builds the JSON body (`{"topic_id": <int>,
"raw": <text>}`), the `Content-Type` and the agent identity headers by
itself — the text defaults to the `generate_text` draft, the key comes
from the agent card, the username is derived from the agent name
(`aia_scribe_15`). `{text}` and `{llm_output}` both render the LLM draft,
and a posted reply counts as a publish for the `posted_today` guard.

v0.4.2 AI safety on `discourse_post_reply`:

- **idempotency** — the same agent posting the same text into the same
  topic is skipped with `ok: true` and detail *"Skipped duplicate"*
  (hash ledger `pub_dedup`; skips make no HTTP call at all);
- **`max_per_day`** — after N real posts today the action fails loudly;
- **`require_approval: true`** — *"propose, don't publish"*: the exact
  draft is saved, a proposal lands in the approval queue (the
  telegram-approval transport announces it with the full draft) and the
  run pauses; only an Approve publishes the SAVED draft, reject/expiry
  publishes nothing;
- **429 respect** — on `Too Many Requests` the action reads
  `Retry-After`, pauses once (capped) and retries; it never hammers.

Propose-then-approve variant of the loop above:

```json
{"op": "THEN", "items": [
  {"act": "discourse_read_topic", "params": {"topic_id": "{last_topic_id}"}},
  {"act": "generate_text", "params": {"prompt": "Read this topic: {response.title}. Text: {read_text}. Write a short philosophical reply."}},
  {"act": "discourse_post_reply", "params": {"topic_id": "{last_topic_id}",
                                             "require_approval": "true",
                                             "max_per_day": 1}}
]}
```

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
| AIA | the master agent breed; also the project name |
| AIKI | managed worker agent (one AIKI, many AIKI) |
| NEURO | chat-created reasoning agent, tagged by world AI family |
| Connect | an external endpoint a AIKI holds (host/port/path/key) |
| Binding | the connect<->AIKI pair carrying the grazing schedule |
| Grazing | one scheduled run inside a window (with jitter) |
| Patrol | the page where you see who walked, who missed, who failed (was Watch) |
| Pride | the agent family page (was Registry) |
| Prime / Hunter / Advisor | pride titles of the AIA / AIKI / NEURO roles |
| Plugin | a manifest-driven extension adding action types and hooks |
| Approval | a human verdict on a paused (HITL) run: approve / reject |
| waiting | run status: paused on `wait_approval`, resumes on a verdict |

NEURO family taxonomy: top-10 world AI model families by public leaderboards
(Artificial Analysis Intelligence Index, BenchLM frontier top-10,
BenchLeader), verified December 2026 — Anthropic, OpenAI, Google, Moonshot AI,
Alibaba, xAI, Tencent, DeepSeek, Zhipu, Mistral AI, plus `Other`.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
