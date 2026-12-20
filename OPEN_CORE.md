# Open Core — what's free, what's paid, what's next

TarelGo AIA is Open Core: the free MIT tier is complete and stays complete. Paid tiers exist for organizations and for convenience — never to move free functionality behind a paywall.

---

## Free — MIT

Everything you need to run a real Pride on your own VPS.

**Core:**
- Orchestrator (FastAPI + SQLite + APScheduler, no Docker)
- The Pride: AIA Prime, AIKI Hunters, NEURO Advisors
- Connects (public + internal network types, domain whitelist, quotas, Gate AI proxy)
- Action Trees (all operators, guards, variables, dry-run, watchdog, execution fuse)
- Patrol (bindings, windows, deterministic jitter, runs/day, weekdays, auto-quarantine, Clear Quarantine)
- Squads (labels, pause/release from panel or chat)
- HITL: `wait_approval`, serialized verdict application, Telegram / Discord / Email / panel transports
- Kill switch (panel + chat `/stop`, `/go`)
- Journal, Events, Chat, Cleanup with 7-day trash restore
- OR-chain LLM providers (Gemini, Groq, OpenRouter free tiers)
- Per-provider model/key overrides at runtime

**Security (all default-ON, fail-closed):**
- Hidden panel path, argon2id, TOTP 2FA, login rate limiting, HMAC session cookie, CSRF, IP allowlist
- Fernet encryption at rest for all secrets
- `prompt-injection-guard`, `security-audit`, `dlp-redaction`, `resource-limiter`
- `tool-call-policy-enforcer`, `behavioral-anomaly-detector`, `security-regression-runner`
- `memory-guard`, `plugin-supply-chain-guard`, `multimodal-preprocessor`
- `compliance-evidence-chain`, `session-isolation-guard`
- Host isolation (systemd `ProtectSystem=strict`, empty capability set, `MemoryMax=300M`)

**Bundled plugins (51):**
- **Channels & approvals:** `telegram-approval`, `telegram-link`, `discord-approval`, `email-link`, `notify-hub`, `webhook-hub`
- **Publishers:** WordPress, Ghost, Medium, Dev.to, Hashnode, Telegram, Discord, Mastodon, Bluesky, VK, X, Reddit, LinkedIn, UTM builder
- **Commenters:** X, Reddit, Telegram comments, Discord comments
- **Listeners & research:** `brand-mention-listener`, `hashtag-tracker`, `discourse-lead-tracker`, `rss-reader`, `page-watch`, `searxng-search`, `net-doctor`, `files-io`
- **Forum bridge:** `discourse-bridge`
- **Onboarding & composition:** `service-onboarder`, `task-composer`
- **Observability:** `tarelgo-logs` (flight recorder)
- **Protocol:** `mcp-bridge` (MCP native: Streamable HTTP + local stdio)
- **Reference:** `example-hello`

**Interface:**
- Sidebar ordered by daily usage, hover tooltips on every field, copy-paste JSON examples, one-click template autofill, sortable tables, live UTC clock

**Install & operations:**
- One-line VPS installer with `--dry-run`, `--yes`, and full flag/env coverage
- `deploy-my.sh` with pre-deploy backup, merge-only pulls, health-based auto-rollback
- systemd unit, nginx example config, certbot instructions
- `journalctl` logs, `/health` probe, troubleshooting table

---

## Pro — OCVSAL

> The **only** kernel-level monetization hook is `provider_select`
> (served by TarelGo Ways). The kernel never locks functionality
> behind a tier: everything else in Pro ships as separate plugins
> and services next to the frozen MIT core.


Convenience and advanced routing for teams and power users. Everything in Free, plus:

**Pro plugins:**
- **`TarelGo Ways`** — dynamic per-agent neural routing. Bind each agent (or squad breed) to its own LLM provider/model via `provider_select` (API 2.1). Fallbacks and built-in OR-chain as last resort. Lets you route the swarm to a cheap cloud model and the hunters to another, without touching the tree.
- **`smtp-mailer`** — arbitrary outbound email from trees (`email_send`), not just HITL transports.
- **`rss-monitor-pro`** — advanced RSS monitoring with curation, filtering, dedupe.
- **`webhook-out`** — outbound webhooks from trees (`webhook_send`) with HMAC signing and retry.
- **`solana-signer`** — local Solana signer for payments. Keys stay on your server; every transaction requires human approval. The Pride drafts, you approve, the signer sends.

**Advanced memory:**
- Long-term memory across runs with configurable retention and search.
- Memory import/export between instances.

**Priority support:**
- Email support with 48-hour response (business days).

---

## Enterprise — OCVSAL

For organizations that need governance and SSO. Everything in Pro, plus:

- **SSO / SAML** — Okta, Azure AD, Google Workspace, generic SAML 2.0.
- **RBAC** — roles and permissions for multiple operators (Admin, Operator, Viewer).
- **Enterprise audit exports** — streaming export to your SIEM (Splunk, Elastic, Datadog) and S3-compatible storage.
- **Advanced compliance** — configurable retention policies per data type, legal hold, custom OWASP Agentic labels.
- **Custom SLA** — negotiated uptime and response times.
- **Onboarding assistance** — a TarelGo engineer helps you deploy and configure.

---

## Managed Cloud — TarelGo Cloud

For those who don't want to administer a VPS at all.

- Fully managed TarelGo AIA instance.
- Automatic updates and backups.
- TLS, domain, monitoring included.
- Region selection (EU, US, Asia).
- Monthly subscription, no lock-in — export your data at any time.

---

## Rules

1. **The free tier stays full-featured.** Never move free functionality behind a paywall.
2. **Organizations pay, not individual engineers.** Solo developers and small teams can run the free tier indefinitely.
3. **Pro is convenience, not capability.** Every Pro plugin adds convenience or scale; the underlying capability (an HTTP call, an RSS feed, a webhook) is always available in Free via trees and Connects.
4. **No telemetry by default.** The Free tier makes no outbound calls except to the LLM providers and the endpoints you configure. Pro/Cloud may collect aggregate usage metrics for billing and reliability — always opt-in, always documented.
5. **MIT stays MIT.** The free core is MIT-licensed, forkable, and self-hostable forever.

---

## Roadmap

Near-term (next 2–3 minor releases):

- **`done-checker`** — result verification: a tree can assert that its own side effects actually landed (e.g. "the post exists", "the row is in the sheet"), failing loudly if not.
- **Replay** — re-run a past run against the same tree and facts for debugging, with a diff of what changed.
- **OTLP export** — optional OpenTelemetry export of kernel events to your observability stack.
- **Connects marketplace** — a registry of community-contributed Connects and plugins (`awesome-tarelgo-plugins`), with one-click install from the panel.
- **Single-binary distribution** — a lightweight launcher for users who don't want to manage Python/venv themselves.

Medium-term:

- **Payment layer integration** — first-class `TarelGo Pay` connectors (in addition to the local Solana signer).
- **Internal Pride economy** — agents earn and pay each other for services, tracked in the audit log.
- **Voice control** — optional lightweight client + pluggable STT/TTS.
- **Template gallery** — one-click installable Trails for common scenarios (price monitor, RSS digest, forum reply, CRM sync).

Long-term:

- **Federated Prides** — multiple AIA instances discover each other via a shared registry and delegate tasks, with HITL preserved at every hop.
- **A2A protocol support** — interoperate with other agent platforms speaking Agent-to-Agent.
