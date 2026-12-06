# Architecture

TarelGo AIA is a small orchestrator that runs a herd of AI agents on a single
VPS. The design goal is the opposite of "AI platform": it is **thin kernel,
thick plugins** — a compact, auditable core that does the boring work of
scheduling and state, with every optional capability living in a plugin.

> **AIA thinks. NEURO reason. AIKI act.**

---

## The family

Three agent breeds live in one Registry:

| Breed | Meaning | Role |
|---|---|---|
| **AIA** | Autonomous Intelligence Agents (master) | Takes orders from the Architect, drafts task lists, reports |
| **AIKI** | worker agents (from Japanese 合気, "joining energy") | Hold connects, run one action tree per grazing window |
| **NEURO** | chat-based reasoning agents | Write, summarize, translate; categorized by world AI family |

An agent can be one actor in several roles. The Registry sorts, searches,
tags, and clones everyone. A clone carries its bindings and tasks — which
is how you turn one demo AIKI into twenty workers in ten minutes.

---

## Core concepts

### Connects

A **connect** is an external endpoint a AIKI holds: host, port, path,
optional API key (Fernet-encrypted at rest, shown masked as
`sk-****7f3a`), per-connect domain whitelist, and a daily quota.

All outbound HTTP from the kernel is locked to the connect's whitelist.
There is no "make any request to anywhere" mode.

### Bindings

A **binding** is the (connect ↔ AIKI) pair that carries the grazing
schedule:

- time window (e.g. `09:00–10:00`)
- deterministic jitter (hash of binding id + date — reproducible but
  human-looking to outside observers)
- runs per day
- weekdays bitmask
- "monitor first" flag (first run only watches, does not act)

### Grazing

**Grazing** is a single scheduled run inside a window. It is the only
thing AIA does on its own — everything else is on demand.

### Action trees

An **action tree** is the unit of work. It is a JSON structure that
interprets into a sequence of actions with branching logic.

**Operators:**

| Op | Meaning |
|---|---|
| `THEN` | Run children in order |
| `AND` | Run all children, all must succeed |
| `OR` | Run children in order, first success wins (fallback chains) |
| `XOR` | Pick **one** child at random — the "one human action per day" pattern |
| `IF` / `ELSE` | Branch on a condition |
| `NOT` | Negate a condition |
| `NOR` | All of: negate every child |
| `NAND` | At least one: negate |

Nesting depth is capped at **3**. Dry-run evaluates a tree against current
facts without touching the network or spending tokens.

**Conditions** available in the `IF` / `NOT` / `NOR` / `NAND` guards:

`posted_today`, `has_new_replies`, `is_banned`, `ran_already_today`, …

**Actions** built into the kernel (v0.3.1):

- `visit_read` — fetch a URL through a connect
- `check_replies` — list pending replies on a connect
- `http_call` — arbitrary request through a connect's whitelist
- `post`, `comment`, `like` — publishing actions (templated HTTP bodies)
- `generate_text` — call the provider OR-chain, substitute `{text}`
- `notify_admin` — push an event to the bell
- `wait_approval` — pause the run for HITL, serialize state, resume on
  verdict

Publishing actions are plain HTTP templates like
`{"text": "{text}"}`. `{text}` is filled from the output of a preceding
`generate_text`. This keeps the kernel provider-agnostic and lets you point
actions at whatever API your target site exposes.

---

## The tree interpreter and HITL

When an action tree hits `wait_approval`:

1. The run's status flips to `waiting`.
2. The interpreter stack (a list of frames) is serialized into the run row.
3. A pending approval is registered — visible on the run page.
4. The run is **frozen** until a verdict arrives.

A verdict comes from one of three places:

- **In-panel** — Approve / Reject buttons on the run page.
- **Telegram** — a transport plugin (`telegram-approval`) posts the pending
  action with ✅ / ❌ buttons.
- **Discord** — a transport plugin (`discord-approval`) posts the pending
  action in a channel; verdicts arrive as reactions.

Verdict application is **serialized** — two transports racing on the same
approval cannot double-execute the tree. Only the first verdict wins; the
rest are dropped with a logged reason.

**Fail-safe**: an unanswered approval expires after its configured timeout
and resolves as **REJECT**. Silence never approves an action.

---

## Providers (OR-chain)

The `generate_text` action calls the provider chain:

```
Gemini → Groq → OpenRouter
```

Each provider is tried in order until one succeeds. The attempt trace is
recorded in the run's journal entry, so you can see exactly which provider
served which call. Empty API keys are skipped at startup — one key is
enough to run, three keys is the safe configuration.

There is no fallback to a paid tier. If all free tiers are exhausted, the
call fails with a clear reason and the tree takes the corresponding
branch.

---

## Plugin system

The kernel knows nothing about plugins until one is loaded. A plugin is a
folder with a `plugin.yaml` manifest and a Python entry point; the
`PluginManager` discovers it in `plugins/`, validates the manifest, and
loads it on request (or at startup if enabled).

**Everything is opt-in.** A plugin must declare its permissions up front:

```yaml
permissions:
  network: [api.example.com]   # outbound HTTP allowlist
  secrets: [token]             # Fernet-encrypted namespace
  fs: false                    # filesystem access
  config: true                 # render a settings form
  approvals: true              # unlock the HITL transport capability
```

**Isolation guarantees:**

- Every hook and plugin action runs on a worker pool with hard timeouts.
- A timeout or crash marks the plugin `degraded` — the kernel never falls
  with it.
- Secrets are encrypted under a plugin-only namespace and decrypted only
  at call time.
- `ctx.http()` is locked to the hosts declared in `permissions.network`.
- Trees referencing a disabled plugin action validate fine and fail
  gracefully at run time with a clear message.

Full contract: [plugin-api.md](plugin-api.md).

---

## Security posture

The panel is hostile to strangers by design:

1. Hidden panel path (`AIA_ADMIN_PATH`) — anything else answers plain 404
2. Passphrase hashed with **argon2id**
3. **TOTP 2FA** (RFC 6238) — secret stored encrypted, QR + otpauth URI at
   setup
4. Login rate limiting: 5 fails → 15 min block, exponential escalation
5. **HMAC-signed session cookie**: HttpOnly, SameSite=Strict, Secure flag
   (enable `AIA_HTTPS_ONLY=1` behind TLS), 30-minute sliding TTL, cookie
   scoped to the hidden path
6. **CSRF tokens** on every POST
7. Optional client-IP allowlist (`AIA_IP_ALLOWLIST`)
8. Secrets encrypted with Fernet (master key file, mode 0600)
9. Full **audit log** of admin actions
10. Outbound HTTP locked to per-connect domain whitelists

---

## Data and maintenance

- **SQLite** at `data/aia.db` (WAL mode). No external database.
- **Nightly backup** to `data/backups/` — 7 kept, rolling.
- **Manual backup** from Settings.
- **Pre-delete backup** taken automatically before any mass deletion.
- **Retention**: runs older than `AIA_RUNS_RETENTION_DAYS` (default 30)
  are pruned nightly; trash purges after `AIA_TRASH_DAYS` (default 7);
  expired `wait_approval` verdicts resolve as REJECT nightly.
- `audit_log` and `login_attempts` are **never** auto-pruned.

Backup `data/` **together with `.env`** — the Fernet master key
(`data/master.key`, 0600) is required to decrypt any stored secrets.

---

## File layout

```
tarelgo-aia/
├── aia/
│   ├── config.py           # version, settings
│   ├── web/app.py          # FastAPI app, routes
│   ├── core/               # tree interpreter, scheduler, registry
│   ├── plugins/            # PluginManager, manifest schema
│   └── ...
├── plugins/                # user-installed plugin folders
│   ├── example-hello/
│   ├── telegram-approval/
│   └── discord-approval/
├── docs/
│   ├── quickstart.md
│   ├── architecture.md     # this file
│   └── plugin-api.md
├── demo/                   # static admin panel previews
├── deploy/                 # systemd unit, nginx example
├── data/                   # SQLite, backups, master key (gitignored)
├── .env.example
├── requirements.txt
└── README.md
```

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)