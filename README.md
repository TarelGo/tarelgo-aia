# TarelGo AIA

**AIA — Autonomous Intelligence Agents.** A free, featherweight orchestrator
for a herd of AI agents: one master **AIA**, a flock of worker **AIKI**
(managed agents acting over whitelisted HTTP connects), and reasoning
**NEURO** agents you create from a chat and categorize by the top-10 world
AI model families.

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
| Registry · AIKI | <https://tarelgo.com/aia/demo_aiki/> |
| Registry · NEURO | <https://tarelgo.com/aia/demo_neuro/> |
| Connects | <https://tarelgo.com/aia/demo_connects/> |
| Templates & Tasks | <https://tarelgo.com/aia/demo_tasks/> |
| Watch | <https://tarelgo.com/aia/demo_watch/> |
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

| Breed | Meaning | Role |
|---|---|---|
| **AIA** | Autonomous Intelligence Agents (master) | Takes orders from the Architect, drafts task lists, reports |
| **AIKI** | worker agents (from Japanese 合気, "joining energy", with the AI monogram at the core) | Hold connects, run one action tree per grazing window |
| **NEURO** | chat-based reasoning agents | Write, summarize, translate; categorized by world AI family |

One agent can be a single actor in several roles; the Registry sorts,
searches, tags and clones everyone.

## Feature map

- **Registry** — AIA / AIKI / NEURO in one list: search, filters, sorting,
  categories, tags, clone (an AIKI clone carries its bindings and tasks),
  YAML export/import for mass setup.
- **Connects** — host, port, path, API key (Fernet-encrypted at rest,
  shown masked like `sk-****7f3a`), per-connect domain whitelist and daily
  quota. A one-click connection test.
- **Bindings** — the grazing schedule lives on the connect<->AIKI pair:
  time window, deterministic jitter, runs/day, weekdays, "monitor first".
- **Action trees** — `THEN`, `AND`, `OR` (fallback chains), `XOR` (one
  random action — the "one human action per day" pattern), `IF/ELSE`,
  `NOT`, `NOR`, `NAND`; nesting depth capped at 3; **dry-run** evaluates the
  tree against current facts before anything real happens.
- **Watch** — a live day-plan of every AIKI binding; missed grazing turns
  red; 3 consecutive failures auto-quarantine the AIKI.
- **Journal** — every run on record: tree trace, executed actions, provider
  OR-chain trace, tokens, duration.
- **Events** — the bell: missed grazing, failures, quarantine, publishes.
- **Chat NEURO** — talk through the provider chain, save profiles into the
  registry with a world-AI family tag.
- **Cleanup** — sweep rows one by one, by flock filters (a saved
  "runaways" filter: 3+ fails in a row or silent for N hours), or whole
  herds. Trash with 7-day restore, hard purge requires typing `DELETE`,
  SQLite backup taken before any mass deletion. `audit_log` never
  auto-deletes.
- **Kill switch** — one button stops the entire herd.

## Security posture (the panel must be hostile to strangers)

1. Hidden panel path (`AIA_ADMIN_PATH`) — anything else answers plain 404
2. Passphrase hashed with **argon2id**
3. **TOTP 2FA** (RFC 6238) — secret stored encrypted, QR + otpauth URI at setup
4. Login rate limiting: 5 fails -> 15 min block, exponential escalation
5. **HMAC-signed session cookie**: HttpOnly, SameSite=Strict, Secure flag
   (enable `AIA_HTTPS_ONLY=1` behind TLS), 30-minute sliding TTL,
   cookie scoped to the hidden path
6. **CSRF tokens** on every POST
7. Optional client-IP allowlist (`AIA_IP_ALLOWLIST`)
8. Secrets encrypted with Fernet (master key file, 0600)
9. Full **audit log** of admin actions
10. Outbound HTTP locked to per-connect domain whitelists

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

Actions available in v0.2.0: `visit_read`, `check_replies`, `http_call`,
`post`, `comment`, `like`, `generate_text`, `notify_admin`. Publishing
actions are plain HTTP templates executed against the connect's whitelist —
point them at whatever API your target site exposes.

## Data & maintenance

- SQLite at `data/aia.db` (WAL). Nightly backup to `data/backups/` (7 kept),
  manual backup from Settings, automatic pre-mass-delete backup.
- Retention: runs older than `AIA_RUNS_RETENTION_DAYS` (default 30) are
  pruned nightly; trash purges after `AIA_TRASH_DAYS` (default 7).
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
| Watch | the page where you see who walked, who missed, who failed |

NEURO family taxonomy: top-10 world AI model families by public leaderboards
(Artificial Analysis Intelligence Index, BenchLM frontier top-10,
BenchLeader), verified December 2026 — Anthropic, OpenAI, Google, Moonshot AI,
Alibaba, xAI, Tencent, DeepSeek, Zhipu, Mistral AI, plus `Other`.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
