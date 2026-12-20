# Security Policy — TarelGo AIA

AIA runs an autonomous agent pride on a small VPS, next to your other
services. That trust position is the design constraint: the panel must be
hostile to strangers, the agents must be hostile to accidents, and the
deployment must be boring and recoverable.

## Reporting a vulnerability

**Please do NOT open a public issue for a security problem.**

- Email: `security@tarelgo.com` (or open a private security advisory on
  GitHub if you have an account on the repo).
- Include: what you found, how to reproduce it, what you believe the
  impact is. A proof of concept is welcome; no need to exploit for real.
- We acknowledge within 72 hours, ship a fix release, and credit you
  (unless you prefer to stay anonymous).

## Security audits

**Independent security audits: none yet. Reports welcome.** No third
party has audited this code. If you run it in production and want your
audit listed here, open a discussion or write to `security@tarelgo.com`.

## Honest self-assessment

- The security posture is **aligned with the OWASP Agentic Top 10
  (self-assessed)** — the labels in the manifests, READMEs and the
  evidence chain are our own navigation aids, not a certification.
- We do not claim regulator-grade compliance. The
  compliance-evidence-chain journal is tamper-EVIDENT (hash-chained,
  offline-verifiable), not tamper-PROOF: an attacker with root on the
  VPS can rewrite files; the chain then reports BROKEN, which is exactly
  the point.
- The plugins run **in-process** with the kernel: hooks execute on
  worker pools with hard timeouts and a crash degrades the plugin —
  never the kernel — but they are not OS-level sandboxed. **Sandbox
  isolation is on the roadmap** ([ROADMAP.md](ROADMAP.md)).
- Where a claim and the code could drift apart, the docs state the
  behavior the tests actually pin (see `tests/` in this repo and in
  [TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)).

## Supported versions

| Version | Supported |
|---|---|
| latest tagged release | yes |
| anything older | update first, then report |

## Threat model in one table

| Threat | Built-in answer |
|---|---|
| Stranger finds the panel | hidden path (`AIA_ADMIN_PATH`, everything else 404), argon2id passphrase, TOTP 2FA, login rate limiting with exponential lockout, optional client-IP allowlist |
| Session theft / CSRF | HMAC-signed HttpOnly cookie, SameSite=Strict, Secure flag with `AIA_HTTPS_ONLY=1`, session-bound CSRF token on every POST |
| Agent phones a non-whitelisted host | every outbound HTTP call is hard-locked to the connect's domain whitelist; `internal` network types are an explicit admin decision (`AIA_ALLOW_INTERNAL_NETWORKS=0` disables server-wide) |
| Prompt injection from the open web | external content is marked untrusted in the kernel (v0.6.0 provenance); `prompt-injection-guard`, `text-guard`, `tool-call-policy-enforcer`, `session-isolation-guard`, `dlp-redaction`, `behavioral-anomaly-detector` ship default-ON and fail-closed |
| A looping tree burns the box / the API credits | per-action watchdog, per-agent `daily_limit`, per-binding `runs_per_day`, per-connect `quota_daily`, per-action `max_per_day` / `max_per_topic`, publish idempotency ledger, pride conversation cooldown, auto-quarantine after `AIA_FAIL_STREAK` failures |
| The pride acts without a human | `wait_approval` HITL pause; silence NEVER approves (expired approvals resolve as REJECTED); kill switch (panel button or `/stop` in chat); propose-mode for every publish action |
| Plugin goes rogue | capabilities are declared per manifest (network hosts, secrets, fs jail), hooks/actions run on worker pools with hard timeouts, a crash degrades the plugin — never the kernel; enable/disable is admin-only and audited; **optional `sandbox: true`** isolates a plugin in its own subprocess (see below) |
| Secrets leak | Fernet encryption at rest (master key 0600), secrets masked in the panel and scrubbed from errors, never exported to YAML, never logged |
| Webhook flood | the `/ingest` door: bearer-key per plugin (constant-time compare), 64 KB body cap, per-plugin daily counter — a storm answers 429, not chaos |

## Deployment hardening checklist

The bundled `deploy/tarelgo-aia.service` already carries (v0.9.4):

- `NoNewPrivileges`, `PrivateTmp`, `PrivateDevices`, `ProtectSystem=strict`
  (only `data/` is writable), `ProtectHome`, `ProtectKernel*`, `ProtectClock`,
  `ProtectHostname`, `ProtectProc=invisible`, `LockPersonality`,
  `RestrictSUIDSGID`, `RestrictAddressFamilies`, `SystemCallFilter=@system-service`,
  empty `CapabilityBoundingSet`, `UMask=0077`, `MemoryMax=300M`;
- uvicorn bound to `127.0.0.1` with
  `--proxy-headers --forwarded-allow-ips=127.0.0.1` — behind nginx the rate
  limiter / IP allowlist / audit log see the real client address. Never
  enable proxy headers without a tight `forwarded-allow-ips` list;
- the example nginx config pins `X-Forwarded-For $remote_addr` (NOT
  `$proxy_add_x_forwarded_for`) so a client-spoofed chain cannot defeat the
  limiter.

On the OS side (one-time, outside AIA):

1. TLS on the reverse proxy (certbot) + `AIA_HTTPS_ONLY=1`.
2. SSH: key-only auth, no direct root login, `sudo` for the deploy user.
3. Firewall exposing ONLY 22/80/443 — AIA adds zero ports and listens on
   loopback only.
4. `unattended-upgrades` for security patches.
5. Permissions: `.env` 600, `data/` 700, `master.key` 600, all owned by the
   service user (`deploy-my.sh` re-asserts these on every deploy).

## Plugin sandbox — optional mode (kernel 1.3.3)

**The sandbox is an OPTIONAL loading mode; the classic in-process run is
and stays the default.** A manifest with `sandbox: true` (and ONLY such a
manifest) runs the plugin in its own Python subprocess:

- **Isolation**: JSON-RPC over stdin/stdout; hard memory ceiling
  (`RLIMIT_AS`, `AIA_PLUGIN_SANDBOX_MEMORY_MB`, default 256 MB) applied
  BEFORE the plugin loads; per-call CPU budget
  (`AIA_PLUGIN_SANDBOX_CPU_SEC`, default 15 s) enforced kernel-side via
  rusage; wall-clock kill on every call (the same budgets as in-process
  hooks/actions). A hung, OOM'd or segfaulted plugin is killed and marked
  `degraded` — the kernel never falls with it.
- **Secrets**: the child environment carries NO kernel env vars and
  loads NO .env (the host is launched by file path, never
  `python -m aia...`, so the package init can't pull dotenv in). Secret
  values travel only as per-key IPC responses validated against the
  manifest's declared list — key material never appears in
  `/proc/<pid>/environ` or `ps`.
- **Jail** (child-side audit hook, installed before the plugin loads):
  `open()` is allowed only inside the plugin's data dir, its own plugin
  folder and the Python runtime — reading the kernel's `.env`, another
  plugin's data or `/etc/passwd` is a loud `PermissionDenied`;
  `socket.connect` is refused (network goes through `ctx.http` and its
  declared-host check); fork/exec/system/subprocess and ctypes dlopen
  are refused.
- **Fail-closed fallback**: if the sandbox is unavailable
  (`AIA_PLUGIN_SANDBOX=0`), a `sandbox: true` plugin REFUSES to load
  (status `error`) — it never falls back to a silent in-process run.
  Every refusal, spawn, kill and limit breach lands in the event bell
  AND in security-audit (`custom.sandbox.*`).
- **Honest scope**: the sandbox bounds ACCIDENTS (infinite loops, OOM,
  segfaults) and gives real secret/network/fs hygiene. It is not a
  prison against deliberately hostile code that reads kernel files by
  raw syscall — the ecosystem rule stands: install only plugins you have
  read or trust. Tests: `tests/test_sandbox_v133.py` (41 checks).

## Deploy discipline

`deploy-my.sh` (repo root) is the update path: single-instance lock,
pre-deploy backup (code + DB, 5 kept), `git pull --no-rebase` ALWAYS (merge
discipline), pip only when `requirements.txt` changed (as the service user),
runtime permission re-assert, restart + `/health` watch, and automatic
rollback to the previous commit when the health check fails. A dirty git
tree refuses to deploy unless `--force` stashes it first.

## What an agent still cannot do (by kernel design)

No `eval`/`exec`/shell in the kernel — action trees are a frozen JSON
vocabulary interpreted by code, `{placeholders}` are regex-substituted
(never executed). Files: only inside the per-plugin fs jail
(`ctx.data_path()` rejects absolute paths and `..`). SQL: parameterized
everywhere; every ORDER BY comes from a whitelist. Outbound HTTP: whitelisted
hosts only. A tree that wants a side effect on the world passes either a
quota, a dedup ledger, or a human approval first.

## Known accepted trade-offs

- The panel CSP allows `'unsafe-inline'` scripts + unpkg for its static JS
  (no build pipeline by design). Reviewed at every release; SRI is on the
  roadmap.
- `requirements.txt` pins floors, not exact hashes — on a private VPS the
  trade is freshness vs. reproducibility; a constraints file is on the
  roadmap.
- The stdio MCP transport (`mcp-bridge`) runs admin-configured local MCP
  servers as subprocesses — that is its purpose; enable the plugin only if
  you trust the servers you configure.
