# TarelGo AIA

**AIA — Autonomous Intelligence Agents.**  
A featherweight, self-hosted orchestrator for your personal **Pride** of AI agents — built to execute **any task** through universal **Connects**, scheduled **Trails**, and human-in-the-loop **HITL** control on a cheap VPS.

> **AIA thinks. NEURO reasons. AIKI acts. You decide.**

**Pride (who) + Trails (what) + Connects (where) + HITL (control) = Any task, autonomous & safe.**

![The pet Trail in 30 seconds: RSS -> NEURO -> guard -> HITL -> publish](docs/pet-trail.gif)

**The seven words** (the whole vocabulary):

| Word | Meaning |
|---|---|
| **Pride** | your crew of agents — AIA Prime, AIKI hunters, NEURO advisors |
| **Trail** | one automation scenario — a JSON action tree a task executes |
| **Patrol** | the scheduler that fires Trails on windows and schedules |
| **Connect** | one whitelisted outside service the agents may touch |
| **NULL1** | the ONE identity sigil of every entity (`NULL1-XXXXX-…-C`) |
| **Temple** | the memory & reincarnation carrier of the pride |
| **Nest** | the control plane over up to 5 instances — [nest/README.md](nest/README.md) |

Six ready Trails (the pet case above included) install with one command — see [templates/README.md](templates/README.md) and [TRAIL_LIBRARY.md](TRAIL_LIBRARY.md).

Part of the **TarelGo** ecosystem — [tarelgo.com](https://tarelgo.com)  
*(neighbors: Gate, Gate AI, Captcha AI, Pay)*

---

### 📚 Documentation map

| Document | What's inside |
|---|---|
| **README.md** *(this file)* | Paradigm, architecture, install, security, core concepts |
| [QUICKSTART.md](QUICKSTART.md) | From zero to your first useful agent in 15 minutes |
| [RECIPES.md](RECIPES.md) | 5 real-world Connects recipes (Notion, Google Sheets, Solana, page-watch, Telegram) |
| [PLAYBOOKS.md](PLAYBOOKS.md) | Full scenario playbooks: forum swarm, outreach, conversation, onboarding, flight recorder |
| [PLUGINS.md](PLUGINS.md) | Full catalog of 112 bundled plugins |
| [OPEN_CORE.md](OPEN_CORE.md) | Free vs Pro vs Enterprise matrix + roadmap |
| [SECURITY.md](SECURITY.md) | Vulnerability reporting policy and OS hardening checklist |
| [docs/PLUGIN_API.md](docs/PLUGIN_API.md) | Plugin contract (API 2.1) |
| [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md) | Five skill contracts for publishers/listeners |
| [TarelGo Standards](https://github.com/TarelGo/tarelgo-standards) | The open standards AIA speaks: TRAIL/CONNECT/PROFILE (TGS-1..3) + Skill Pack / Agent Door / Ingest (TGS-4..6) |

---

## Paradigm

TarelGo AIA is not a chatbot calculator, not a heavy cloud platform, and not a code-only framework. It is your **personal team of AI agents** with universal hands.

- **Pride, not a herd.** Agents are structured roles with hierarchy: a master **AIA (Prime)**, worker **AIKI (Hunters)**, and reasoning **NEURO (Advisors)**.
- **Connects are universal hands.** Agents are not locked to one service. A Connect is a gateway to any external world: REST API, database, forum, social network, CRM, webhook, file system, or blockchain node.
- **Trails (Action Trees) are the logic.** `THEN`, `IF/ELSE`, `OR`, `XOR` chains turn Connects and LLM reasoning into autonomous work.
- **The Human is the Leader.** Agents draft, research, and prepare; irreversible actions require human approval (HITL). Silence never approves.
- **Thin kernel, thick plugins.** Core stays lean (~150–200 MB RAM, FastAPI + SQLite + APScheduler, no Docker). Everything heavy or platform-specific lives in capability-scoped plugins.
- **Open Core & fail-closed security.** The free MIT core is complete. Security, audit, DLP, prompt-injection defense, and plugin supply-chain guards are built in, not bolted on.

---

## Why this exists

- **ChatGPT is a calculator.** It answers, but does not act 24/7, does not keep long-term operational context, and is not connected to your services.
- **Corporate orchestrators (Dify, n8n, Flowise, Grok Bot) are heavy.** Subscriptions, cloud lock-in, gigabytes of RAM, and your data living on someone else's server.
- **Frameworks (CrewAI, LangGraph) are for developers.** You write glue code from scratch before getting any real automation.
- **TarelGo AIA is the off-road vehicle with universal hands.** Runs next to heavier apps on a cheap VPS: **no Docker**, roughly **150–200 MB RAM**, SQLite-backed, and powered by an **OR-chain across LLM providers** (local Ollama first, then the free Gemini → Groq → OpenRouter tiers) until first success, with per-provider model/key overrides editable at runtime.

---

## Live demo (static walkthrough)

Every page below is a **static preview with sample data** (v1.3.1): same layout, same design tokens as the real admin panel, but every action is disabled.

| Page | Preview |
|---|---|
| Demo hub | <https://tarelgo.com/aia/> |
| Dashboard (Command Deck) | <https://tarelgo.com/aia/demo_admin_panel/> |
| Connects | <https://tarelgo.com/aia/demo_connects/> |
| Tasks | <https://tarelgo.com/aia/demo_tasks/> |
| Pride · AIKI | <https://tarelgo.com/aia/demo_aiki/> |
| Pride · NEURO | <https://tarelgo.com/aia/demo_neuro/> |
| Patrol | <https://tarelgo.com/aia/demo_watch/> |
| Journal | <https://tarelgo.com/aia/demo_runs/> |
| Events | <https://tarelgo.com/aia/demo_events/> |
| Chat | <https://tarelgo.com/aia/demo_chat/> |
| Plugins | <https://tarelgo.com/aia/demo_plugins/> |
| Forge | <https://tarelgo.com/aia/demo_forge/> |
| Skills | <https://tarelgo.com/aia/demo_skills/> |
| Federation | <https://tarelgo.com/aia/demo_federation/> |
| API | <https://tarelgo.com/aia/demo_api/> |
| Cleanup | <https://tarelgo.com/aia/demo_cleanup/> |
| Settings | <https://tarelgo.com/aia/demo_settings/> |

---

## Inside the panel (fresh screenshots)

Snapshots of the running panel — the full-resolution set lives in
[`docs/screenshots/`](docs/screenshots/), and **every plugin's README embeds
its own panel card** (all 72 plugins).

| Command Deck | Plugins (72 loaded) |
|---|---|
| ![Command Deck](docs/screenshots/panel/dashboard.png) | ![Plugins](docs/screenshots/panel/plugins.png) |
| **Journal** | **Federation** |
| ![Journal](docs/screenshots/panel/journal.png) | ![Federation](docs/screenshots/panel/federation.png) |

---

## The Nest wave — many instances, one nest

[nest/](nest/) (the **TarelGo Nest** control plane) and [temple-issuer/](temple-issuer/) (the **unified NULL1 registry**) ship next to the frozen core: up to **5 independent AIA instances**, invites with QR, one-click SSO (self-contained JWT, one-time jti), per-instance RAM/CPU limits on systemd units, full audit, backups — with a dark RU/EN dashboard. **Access WITHOUT any domains**: `access_mode: port` gives every admin panel its own port on one local IP — built for `ssh -L` port forwarding. The core stays untouched (v1.3.2). See [nest/README.md](nest/README.md).

---

## The Pride & Connects

| Role | Who it is | What it does |
|---|---|---|
| **AIA Prime** | Master / Manager | Strategy, drafting task lists, coordinating squads, reporting to the Leader |
| **AIKI Hunter** | Worker agent | Holds Connects, executes Action Trees during patrol windows, gathers results |
| **NEURO Advisor** | Reasoning agent | Chat-created advisors tagged by top-10 world AI model family; analyzes, summarizes, translates |
| **Leader (Human)** | Owner / Вожак | Sets Trails, approves irreversible actions via HITL, holds the Kill Switch |
| **Connects** | Universal gateways | REST/HTTP, internal microservices, Gate AI proxy, webhooks, files, blockchain/Solana signer |

Core concepts:

- **Pride** — the agent family as a whole.
- **Patrol** — the autonomous schedule (bindings, windows, deterministic jitter, runs/day, weekdays).
- **Trail / Action Tree** — the executable logic (`THEN`, `AND`, `OR`, `XOR`, `IF/ELSE`, guards).
- **Squads** — team labels on agents; pause/release one squad without stopping the whole Pride.
- **Signals (Events)** — the event bell: missed patrols, failures, quarantine, proposals.
- **Chronicles (Journal)** — full run history: tree trace, provider chain, tokens, duration, errors.
- **Council (Chat)** — talk through the provider chain and save useful profiles into the Pride.

---

## Core features

- **Connects (universal access):** protocol (`http`/`https`), host, port, path, API key (Fernet-encrypted, masked like `sk-****7f3a`), per-connect domain whitelist and daily quota, one-click connection test, `public` / `internal` network types, optional Host header override, **TarelGo Ecosystem Connector** (Gate AI proxy), agent identity via `X-Agent-Key` / `X-Agent-Username`.
- **Action Trees (Trails):** `THEN`, `AND`, `OR`, `XOR`, `IF/ELSE`, `NOT`, `NOR`, `NAND`; configurable nesting depth; dry-run; hard execution fuse; per-action watchdog; rich variables (`{text}`, `{response.field.sub}`, `{search.results.0.url}`, `{status_code}`, plugin outputs); variables survive HITL pauses.
- **Patrol & Squads:** live day-plan, missed patrols turn red, auto-quarantine after 3 consecutive failures, Clear Quarantine, squad pause/release from Patrol page or chat (`/squad <name> off|on`).
- **HITL (Human-in-the-loop):** `wait_approval` pauses a run, serializes interpreter stack, resumes on Approve/Reject from Telegram / Discord / Email / panel; silence = REJECT; verdict application is serialized against race conditions.
- **AI safety & guardrails:** idempotency ledger, `max_per_day`, `max_per_topic`, instance-wide `pride_cooldown_min`, propose-mode (`require_approval: true`), 429 respect (`Retry-After` once, capped), conversation memory (`last_posts: N`), configurable LLM timeouts.
- **Observability:** Journal with full tree trace and first failing action detail; flight recorder (`tarelgo-logs`) with `log_search`, `log_health`, `log_export`, `log_wipe`; Cleanup with filters, 7-day trash restore, pre-mass-delete backup, never-pruned `audit_log`.
- **Kill switch:** panel button or `/stop`, `/go` from chat; every flip lands in Events + Audit Log.
- **Plugins (API 2.1) & MCP:** manifest-driven, capability-scoped, worker-pool execution with hard timeouts and `degraded` flag; token-gated `POST /ingest/<plugin>` webhook door; security decision hooks; event bus; data provenance; `provider_select` (dynamic provider spec pinning — the Ways building block; the only Pro-tier hook in the kernel); **MCP native** via `mcp-bridge` (Streamable HTTP + local stdio).
- **TarelGo Skill Pack 1.0 & external agents:** skills are data, never code — `SKILL.md` bundles in the `tarelgo-skill/1.0` format (signed with ed25519, auto-quarantined on drift, admin-reviewed before agents see them); skills travel between instances as signed `.tskill` artifacts (`tarelgo-artifact/1.0` — bundle + manifest + detached signature, tamper-refusing export/import via panel or `/api/v1/skills` doors); external AI agents drive the instance through OAuth 2.1 + PKCE `/api/v1` doors (tasks, approvals, skills, events and the plugin catalog — `GET /api/v1/plugins`, the count derived at call time); every external door identifies itself (`X-TarelGo-AIA`, `User-Agent: TarelGo-AIA/<version>`), so a TarelGo skill or API is recognizable anywhere.
- **GitHub for the pride (`tarelgo-github`):** read repos/files/branches, push one-file commits, open/comment/merge PRs, manage issues and releases, search GitHub — and signed webhooks (HMAC fail-closed, retry dedupe) hand issues/PRs/pushes/releases off into REAL kernel tasks.
- **Forge (visual plugin constructor):** drag blocks on a canvas at `/forge`, press Export — get a ready plugin package (manifest, runnable hook skeletons, a `tarelgo-skill/1.0` procedure, tests, sha256 MANIFEST.json); graphs are data, generation is Jinja2-only, auto-HITL enforces approvals before side effects, `Trail` exports `tarelgo-trail/1.0` (see [TarelGo Standards](https://github.com/TarelGo/tarelgo-standards)).
- **Interface:** sidebar ordered by daily usage, hover tooltips on every field, copy-paste JSON examples, one-click template autofill, sortable tables, live UTC clock, brand mark linking to Dashboard.
- **The mind of the pride on every page (1.8.x):** a topbar LLM lamp (green / warming / red / grey) + a Command Deck tile with the probe latency, the tokens spent and what is LEFT — the provider's own ledger (DeepSeek CNY/USD `/user/balance`, OpenRouter credits) and the owner's monthly token budget. The provider catalog is **CN-first** (DeepSeek, z.ai/GLM, Qwen/DashScope, Moonshot/Kimi), then the local host (Ollama / LM Studio / vLLM / llama.cpp, one-click port presets), then the global flavors (Gemini, Groq, OpenRouter, OpenAI) and a universal CUSTOM slot for any OpenAI-compatible endpoint. The welcome tour configures the provider as step one, tests it live, and the chain (`deepseek → zai → local → … → custom`) falls through until one answers.

Full plugin catalog: [PLUGINS.md](PLUGINS.md).  
Plugin contract: [docs/PLUGIN_API.md](docs/PLUGIN_API.md).

---

## Federation & TarelGo Hub (1.2.0)

Any copy of AIA can now be a **TarelGo Hub**. Its owner creates a federation
(one click — the owner alone holds that right), and any other aia-service
copy on the internet **joins** it through a signed handshake (Ed25519:
hello -> challenge -> proof -> accept -> certificate). Members keep the
membership alive with signed heartbeats, discover each other, verify
certificates through a public verify-URL — and can leave at any time
(kill-switch). The data model carries `tga_` / `tgf_` identities, signed
membership certificates and an append-only SHA-256 hash-chain ledger.

- Panel -> **Federation** — create, rename (exactly once), join, leave,
  download the certificate, encrypted identity backup.
- `/.well-known/tarelgo-hub.json` — the public door other owners join with
  (forward `/hub/*` and `/.well-known/*` through your reverse proxy).
- `TARELGO_FEDERATION_MODE`: `preview` (data only, default) / `core`
  (the Hub network is on) / `off`.
- Plugins **tarelgo-hub** and **diagnostics-station** ship installed but
  DISABLED — enable them on the Plugins page when you want the actions.

Wire protocol and the security model: [README-FEDERATION.md](README-FEDERATION.md).

## Ways Hub (1.3.0) — external participants (tgw_)

External orchestrators of LLM, external providers and agents join the
federation through one-shot steward invitations: API keys (kid/jkt,
rotation + reuse detection) and OAuth 2.1 + PKCE (S256, one-shot code,
refresh rotation whose reuse revokes the family). The door
(`/ways/v1/*`) is a read-only sandbox with per-tgw_ quotas, and every
call is ledger-recorded with `via=direct|gate_ai_proxy`. Opt-in:
`TARELGO_WAYS_HUB_ENABLED=1` + core mode, else 503 ways_closed.
Panel -> Federation -> **Ways Hub**. Wire protocol:
[README-WAYS.md](README-WAYS.md).

## Quick Start (15 minutes)

```bash
curl -fsSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/install.sh | bash
```

Press **Enter** at every question to accept the default. When it finishes, the installer prints:

- the panel URL (something like `http://127.0.0.1:8000/panel-xxxxxxxx`),
- the SSH-tunnel line,
- the update command.

Open `http://127.0.0.1:8000/<your hidden panel path>` — the first-run setup wizard asks for a passphrase (16+ chars) and TOTP enrollment. Demo data (a safe loopback connect, 2 AIKI, 1 NEURO, 2 tasks) is seeded automatically.

Add provider keys to `.env` (any subset works — the chain skips the empty ones), or later through the panel: **Settings → LLM providers**.

**Fully offline:** set `LOCAL_LLM_BASE_URL=http://127.0.0.1:11434` (+ `LOCAL_LLM_MODEL`, e.g. `llama3.1`) and a local Ollama / llama.cpp / vLLM server takes the FIRST slot of the OR-chain — the pride runs Patrols with zero cloud keys. net-doctor's `llm_ping` watches the local server too.

```env
GEMINI_API_KEY=...
GROQ_API_KEY=...
OPENROUTER_API_KEY=...
```

Production: `deploy/tarelgo-aia.service` + `deploy/nginx.conf.example`. `/health` is the unauthenticated liveness probe.

---

## Install on a VPS — one line

The whole Pride lives on ONE small box next to your other apps. Copy ONE line into a fresh server, answer a few questions — **Enter accepts the default every time** — and the panel is running.

**Once** (Ubuntu 22.04+ / Debian 12+ recommended; ~2 GB RAM is plenty; no Docker, no new open ports by default):

```bash
curl -fsSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/install.sh | bash
```

Read before pipe:

```bash
curl -fsSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/install.sh -o install.sh && less install.sh && bash install.sh
```

With parameters (note `-s --`):

```bash
curl -fsSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/install.sh | bash -s -- \
  --path /opt/tarelgo-aia --port 8000 --timezone Europe/Berlin --no-demo
```

### What it asks (Enter = default)

| Question | Default | Meaning |
|---|---|---|
| Install path | `/opt/tarelgo-aia` (root) · `~/tarelgo-aia` (user) | where repo, venv, data live |
| Port | `8000` | panel port; busy port refused with hint |
| Listen address | `127.0.0.1` | private by default — reach via SSH tunnel or nginx; "no" binds `0.0.0.0` with warning + firewall hint |
| Timezone | server TZ | scheduler windows and patrol plans follow it |
| Demo data | yes | safe loopback connect, 2 AIKI, 1 NEURO, 2 tasks seeded |
| systemd service | yes | auto-start + `journalctl -u tarelgo-aia` |
| LLM API key | skip | optional Gemini / Groq / OpenRouter key (hidden input); add more later in Settings |

**Never asked in terminal:** admin passphrase and TOTP secret are created in the BROWSER on first visit (first-run wizard). Hidden panel path (`AIA_ADMIN_PATH`) is generated and printed at the end (`grep AIA_ADMIN_PATH /opt/tarelgo-aia/.env`).

### What it does, in order

1. **Pre-flight** — OS, git, Python ≥ 3.10 (+ `python3-venv`), 500 MB free disk, RAM/swap advice, port probe; installs missing apt packages (unless `--no-apt`).
2. **Refuses dangerous targets** — system dirs, non-empty folders, existing install (offers UPDATE via `deploy-my.sh`).
3. **Clones** repo (`--repo URL --ref branch-or-tag` supported).
4. **Builds `.venv` + pip** — root installs run pip as unprivileged system user `aia`; venv never root-owned.
5. **Writes `.env` (0600)** — host, port, timezone, hidden panel path, demo seed, keys; `data/` is `0700`.
6. **Installs hardened systemd unit** — `ProtectSystem=strict`, empty capability set, `MemoryMax=300M`, `--proxy-headers --forwarded-allow-ips=127.0.0.1`. Home install relaxes only `ProtectHome=read-only`.
7. **Waits up to 90 s for `/health`**, prints panel URL, SSH-tunnel line, update command. Exit codes: `0` installed · `1` refused · `2` clone/network failure · `3` health check failed.
8. **`--dry-run`** resolves every question, prints plan, touches nothing.

Flags win over env, env over interactive asks:  
`--path --port --bind --timezone --demo/--no-demo --service/--no-service --service-name --run-as --repo --ref --gemini-key --groq-key --openrouter-key --public-url --no-apt --yes --dry-run`.  
Env twins: `AIA_PATH AIA_PORT AIA_BIND AIA_TIMEZONE AIA_DEMO_SEED AIA_REPO AIA_REF AIA_SERVICE_NAME AIA_RUN_AS` (+ `*_API_KEY`). Cron/CI: `--yes`.

### Manual install (from git)

No one-liners, you drive every step:

```bash
git clone https://github.com/TarelGo/tarelgo-aia.git tarelgo-aia
cd tarelgo-aia
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then edit: host, port, AIA_ADMIN_PATH, keys
.venv/bin/uvicorn aia.web.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/<AIA_ADMIN_PATH>` for the first-run wizard. For the bundled plugin pack (the same folders under `plugins/`) nothing else is needed — they ship with the repo; to work ON the pack itself, see the
[plugin-pack repo](https://github.com/TarelGo/tarelgo-aia-plugins) (`make install`, `make test`).

### First login

Panel listens on `127.0.0.1` by default. From your laptop:

```bash
ssh -L 8080:127.0.0.1:8000 you@your-server.example
```

Open `http://localhost:8080/<panel-path printed by installer>` — setup wizard asks passphrase (16+ chars) + TOTP 2FA. Demo data is in place; add provider keys in **Settings → LLM providers**, connect Telegram bot on Plugins page (long polling, no open ports), and the Pride is yours.

### Production checklist

1. TLS in front: `deploy/nginx.conf.example` (certbot; pins `X-Forwarded-For $remote_addr` so login limiter sees real client IP).
2. After HTTPS: `AIA_HTTPS_ONLY=1` and `AIA_PUBLIC_URL=https://your-domain.example` in `.env`, then `sudo systemctl restart tarelgo-aia`.
3. Optional: `AIA_IP_ALLOWLIST` (comma-separated client IPs). Hidden panel path stays hidden.
4. Service capped at `MemoryMax=300M`.

## Deploy on a VPS — one line

Every next update of an existing install:

```bash
sudo bash /opt/tarelgo-aia/deploy-my.sh --yes
```

Finds install, takes single-instance lock, backs up code + SQLite DB into `backups/` (5 kept), merge-pulls (always `--no-rebase`), refreshes venv only if `requirements.txt` changed, fixes permissions (`.env` 600, `data/` 700, `master.key` 600), restarts, watches `/health`; auto-rolls back to previous commit if health fails.

Flags: `--dir PATH`, `--service NAME`, `--branch NAME`, `--health-url URL`, `--health-timeout N`, `--pip`/`--skip-pip`, `--no-backup`, `--no-rollback`, `--force`, `--dry-run`, `-y/--yes`.  
Env: `AIA_DIR`, `AIA_SERVICE`, `AIA_BRANCH`, `AIA_HEALTH_URL`. Exit codes: `0` deployed, `1` refused, `2` git failure, `3` deploy failed.

### Uninstall

```bash
sudo systemctl disable --now tarelgo-aia
sudo rm /etc/systemd/system/tarelgo-aia.service && sudo systemctl daemon-reload
tar -czf ~/aia-data-backup.tar.gz -C /opt/tarelgo-aia data .env
sudo rm -rf /opt/tarelgo-aia
```

---

## Security posture (the panel must be hostile to strangers)

1. Hidden panel path (`AIA_ADMIN_PATH`) — anything else answers plain 404.
2. Passphrase hashed with **argon2id**.
3. **TOTP 2FA** (RFC 6238), encrypted secret, QR + otpauth URI at setup.
4. Login rate limiting: 5 fails → 15 min block, exponential escalation.
5. **HMAC-signed session cookie**: HttpOnly, SameSite=Strict, Secure flag (`AIA_HTTPS_ONLY=1`), 30-minute sliding TTL, scoped to hidden path. Optional "Keep me signed in" (`AIA_SESSION_REMEMBER_DAYS`, default 30).
6. **CSRF tokens** on every POST.
7. Optional client-IP allowlist (`AIA_IP_ALLOWLIST`).
8. Secrets encrypted with Fernet (`master.key`, 0600).
9. Full **audit log** of admin actions.
10. Outbound HTTP locked to per-connect domain whitelists (`internal` network type opens loopback/private deliberately; disable via `AIA_ALLOW_INTERNAL_NETWORKS=0`). Plugin network capabilities declared per manifest.
11. **Agent-side security wave (v0.6.0+):** kernel marks external chunks as untrusted data; decision hooks (`before/after llm_call`, `before/after tool_call`), versioned event bus, per-plugin failure policy. Bundled default-ON fail-closed guards:
    - `prompt-injection-guard` (OWASP LLM01/02/07: spotlighting, canary tokens, pattern detectors, optional LLM judge, flag/block modes).
    - `security-audit` (append-only JSONL decision journal with rotation).
    - `dlp-redaction` (secret/PII detectors across input, output, tool params, tool results; observe/protect/strict).
    - `resource-limiter` (OWASP LLM10: per-run budgets for LLM/tool calls/tokens, global daily budget, HITL overflow).
    - `tool-call-policy-enforcer` (deterministic pre-execution rules, baseline metadata/traversal blocks, param cleaning).
    - `behavioral-anomaly-detector` (per-agent behavioral fingerprint drift sensor).
    - `security-regression-runner` (replays known attacks against live chains via `sec_regress`).
    - `memory-guard` (screens `store` writes for poisoned memory, provenance + `mem_restore`).
    - `plugin-supply-chain-guard` (SHA-256 pinning of manifests/entries, risky permission combos).
    - `multimodal-preprocessor` (extracts/screens hidden text in media & docs).
    - `compliance-evidence-chain` (hash-chained JSONL with OWASP Agentic labels, `evidence_verify`, `evidence_bundle`).
    - `session-isolation-guard` (cross-session leak detection: observe/isolate).
12. **Host isolation + real client IPs (v0.9.4):** systemd `ProtectSystem=strict`, `PrivateDevices`, `ProtectKernel*`, `LockPersonality`, `RestrictAddressFamilies`, `SystemCallFilter=@system-service`, empty capability set; uvicorn `--proxy-headers --forwarded-allow-ips=127.0.0.1`; nginx pins `X-Forwarded-For $remote_addr`.
13. **Deploy discipline:** pre-deploy backups, dirty-tree refusal, merge-only pulls, automatic health-based rollback. See [SECURITY.md](SECURITY.md).

---

## Action tree in 60 seconds

Example: read context, research via Connects, draft, guard, and require human approval before publishing:

```json
{
  "op": "THEN",
  "items": [
    {"act": "discourse_read_topic", "params": {"topic_id": "42", "last_posts": "8"}},
    {"act": "searxng_search", "params": {"query": "{read_text}", "limit": "5"}},
    {"act": "generate_text",
     "params": {"prompt": "Reply to this topic using the research.\n\nResearch:\n{search.text}\n\nTopic:\n{read_text}"}},
    {"act": "text_guard", "params": {"mode": "block"}},
    {"act": "discourse_post_reply",
     "params": {"topic_id": "42", "require_approval": "true"}}
  ]
}
```

- `OR` chains are universal fallback: providers (`OR(gemini, groq, openrouter)`), backup endpoints, spare sources.
- `XOR` picks one action at random — human-like pacing.
- Guards (`NOT`, `NOR`, `NAND`, `IF`) read conditions: `posted_today`, `has_new_replies`, `is_banned`, `ran_already_today`, etc.
- `{text}` / `{response.field.sub}` / plugin variables bridge actions together; `store` saves any path for later headers/URLs (`Authorization: Bearer {my_key}`). Unknown placeholders stay visible.

Kernel actions: `visit_read`, `check_replies`, `http_call`, `post`, `comment`, `like`, `discourse_read_topic`, `discourse_post_reply`, `discourse_post_topic`, `generate_text`, `store`, `notify_admin`, `wait_approval`.  
All plugin actions join the same tree.

---

## Data & maintenance

- SQLite at `data/aia.db` (WAL). Nightly backup to `data/backups/` (7 kept), manual backup in Settings, pre-mass-delete backup.
- Retention: runs older than `AIA_RUNS_RETENTION_DAYS` (30) pruned nightly; trash purges after `AIA_TRASH_DAYS` (7); expired `wait_approval` resolves as REJECT nightly.
- `audit_log` and `login_attempts` are never auto-pruned.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Installer refuses: port busy | `ss -ltnp \| grep 8000`, re-run with `--port 9000` (installer never kills anything) |
| Installer refuses: target not empty / system dir | pick fresh path (`--path /opt/tarelgo-aia` default) |
| Forgot hidden panel path | `grep AIA_ADMIN_PATH /opt/tarelgo-aia/.env` |
| Service won't start | `journalctl -u tarelgo-aia -n 50` — port conflict, `.env` typo, failed pip |
| Locked out after wrong passphrase tries | wait out block (5 fails → 15 min escalating); panel answers 404 on wrong path |
| Lost passphrase / TOTP | stop service, `sqlite3 /opt/tarelgo-aia/data/aia.db "DELETE FROM kv WHERE key IN ('admin_hash','totp_enabled','totp_secret_enc')"`, start, open panel path — wizard recreates them; agents/connects/tasks/history untouched |
| Health never came up after update | `deploy-my.sh` auto-rolled back — inspect journal, fix, deploy again; pre-deploy backup in `backups/` |
| Disk filling up | `data/backups/` holds 7 nightly + 5 pre-deploy; runs prune after 30 days, trash after 7 |
| Want panel reachable directly | prefer tunnel/nginx; if must: `AIA_HOST=0.0.0.0`, `sudo ufw allow 8000/tcp`, TLS; default stays private |

---

## Glossary

| Term | Meaning |
|---|---|
| **Pride** | the agent family as a whole |
| **AIA / Prime** | master agent role; also project name |
| **AIKI / Hunter** | managed worker agent executing Trails over Connects |
| **NEURO / Advisor** | chat-created reasoning agent tagged by world AI model family |
| **Leader (Human)** | owner who sets Trails, approves irreversible actions, holds Kill Switch |
| **Connect / Territory** | external endpoint or gateway a AIKI holds (API, DB, forum, blockchain, webhook, FS) |
| **Trail / Action Tree** | executable logic (`THEN`, `OR`, `XOR`, `IF/ELSE`, guards) |
| **Patrol** | autonomous schedule/bindings day-plan; also the panel page |
| **Squad** | team label shared by agents; pause/release as one unit |
| **Signals / Events** | event bell: missed patrols, failures, quarantine, proposals |
| **Chronicles / Journal** | full run history and audit trail |
| **Council / Chat** | provider-chain chat for drafting and creating NEURO profiles |
| **Binding** | connect ↔ AIKI pair carrying the patrol day-plan |
| **Conversation guard** | instance-wide cooldown against AI-to-AI ping-pong |
| **Plugin** | manifest-driven extension adding actions/hooks (API 2.1) |
| **MCP** | Model Context Protocol — tool/server standard spoken by `mcp-bridge` |
| **HITL / Approval** | human verdict on paused run (`wait_approval`); silence = REJECT |
| **waiting** | run status paused on approval |

**NEURO family taxonomy:** top-10 world AI model families by public leaderboards (Artificial Analysis Intelligence Index, BenchLM frontier top-10, BenchLeader), verified December 2026 — Anthropic, OpenAI, Google, Moonshot AI, Alibaba, xAI, Tencent, DeepSeek, Zhipu, Mistral AI, plus `Other`.

---

## Open Core, Roadmap & who it's NOT for

See [OPEN_CORE.md](OPEN_CORE.md) for the full free/Pro/Enterprise matrix and roadmap.

**TL;DR:**
- **Free (MIT):** core orchestrator, Pride/Connects/Trails/Patrol/HITL, all bundled free plugins (112), channels, security suite, MCP, observability.
- **Paid / Enterprise (OCVSAL):** SSO/SAML, RBAC, enterprise audit exports, advanced memory, priority support, Pro plugins (`TarelGo Ways`, `smtp-mailer`, `rss-monitor-pro`).
- **Managed Cloud:** *TarelGo Cloud* for those who don't want to administer a VPS.
- **Rules:** free tier stays full-featured; never move free functionality behind a paywall; organizations pay, not individual engineers.

**Who it's NOT for:**
- Those expecting a magic "do everything" button without configuring Connects and Trails.
- Corporations needing a ready SaaS with SLA out of the box (target: TarelGo Cloud).
- Teams that prefer heavy drag-and-drop platforms with maximum prebuilt integrations (use Dify/n8n).

---

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
