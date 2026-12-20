# Contributing to TarelGo AIA

**AIA thinks. NEURO reasons. AIKI acts. You decide.**

Thanks for wanting to improve TarelGo AIA. This project is built around a few strict principles — understanding them first will make every PR smooth and welcome.

Part of the **TarelGo** ecosystem — [tarelgo.com](https://tarelgo.com)  
*(neighbors: Gate, Gate AI, Captcha AI, Pay)*

---

## Ground rules

1. **Thin kernel, thick plugins.**  
   The core stays lean (FastAPI + SQLite + APScheduler, ~150–200 MB RAM, no Docker, no new daemons). Platform-specific logic, publishers, listeners, and integrations belong in `plugins/` — never in the kernel.

2. **Fail-closed security by default.**  
   Untrusted input is untrusted data. Never bypass `prompt-injection-guard`, `dlp-redaction`, `resource-limiter`, or `tool-call-policy-enforcer`. Secrets are Fernet-encrypted at rest and must be scrubbed from every error, log, fact, and event bell.

3. **The human approves the irreversible.**  
   Any side-effect action (`*_post`, `*_send`, `*_grant`, payments, etc.) must support or require `wait_approval` / propose-mode. Silence never approves.

4. **Free core stays free.**  
   The MIT tier is full-featured. Do not add proprietary/fair-code dependencies or gated core features to the free path.

5. **Respect the small-VPS footprint.**  
   Before adding a dependency, ask: does this need to be in the kernel, or can it be a plugin? No heavyweight runtimes or mandatory Docker.

---

## Ways to contribute

- **Bugs & regressions** — use the Issue templates.
- **Plugins** — new publishers, listeners, transports, or MCP bridges.
- **Skill contract adapters** — implement the five contracts (`content.publish`, `social.comment`, `message.send`, `lead.capture`, `mention.listen`) — see [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md).
- **Security scenarios** — add known attacks to `security-regression-runner` (`sec_regress`).
- **Docs & recipes** — new ready-to-use Connects in [RECIPES.md](RECIPES.md) or playbooks in [PLAYBOOKS.md](PLAYBOOKS.md).

---

## Development setup

```bash
git clone https://github.com/TarelGo/tarelgo-aia.git
cd tarelgo-aia

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# generate the hidden panel path and put it into .env:
python -c "import secrets; print('panel-' + secrets.token_urlsafe(16))"

uvicorn aia.web.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/<your hidden panel path>` and complete the first-run wizard (passphrase + TOTP). Demo data is seeded automatically.

Quick walkthrough: [QUICKSTART.md](QUICKSTART.md).

---

## Writing a plugin

- Start from [`plugins/example-hello`](plugins/example-hello) — minimal manifest + action.
- Declare every capability explicitly in `plugin.yaml` (`network`, `secrets`, `fs`, `config`, `approvals`, `tasks`, `pride`, `ingest`).
- No hidden network calls: `ctx.http()` is locked to `permissions.network`.
- Handle timeouts and failures gracefully — return `(False, reason)`, never crash the kernel.
- Store results in run variables so trees can chain with `{var.field}`.
- Full contract: [docs/PLUGIN_API.md](docs/PLUGIN_API.md).

---

## Pull request discipline

- Keep PRs focused: one feature/fix per PR.
- Do not rewrite published history (`main` uses merge discipline; `deploy-my.sh` enforces `--no-rebase`).
- Ensure `/health` stays green after restart.
- If you touch security hooks or guards, run the security regression suite (`sec_regress`) and attach the result.
- If you add or change a plugin, update [PLUGINS.md](PLUGINS.md) and (if relevant) [PLAYBOOKS.md](PLAYBOOKS.md) / [RECIPES.md](RECIPES.md).
- Use clear commit/PR prefixes:
  - `core: ...`
  - `plugin/<name>: ...`
  - `security: ...`
  - `docs: ...`
  - `deploy: ...`

Suggested PR checklist is enforced by `.github/pull_request_template.md`.

---

## Maintainers

| Path | Owner |
|---|---|
| everything (`*`) | @TarelGo |
| `aia/` (kernel) | @TarelGo |
| `plugins/` (bundled pack, per category) | @TarelGo — see [CODEOWNERS](.github/CODEOWNERS) |
| `nest/` + `temple-issuer/` (services) | @TarelGo |

**Bus factor: 1.** This is stated honestly, not hidden. The full plan —
the co-maintainer ladder, the rights and the ready-to-post issue — lives
in [docs/MAINTAINERS.md](docs/MAINTAINERS.md). In short:

- **Criteria to become a co-maintainer**: 5+ accepted PRs across at
  least two plugin families, one security-relevant review, and a
  demonstrated understanding of the kernel's guarantees (hook chain,
  crash isolation, the fail-closed sandbox of kernel 1.3.3).
- **Rights**: co-maintainers get `write` on `plugins/` and `review` on
  the PRs of their category (CODEOWNERS requests them automatically);
  the kernel (`aia/`) unlocks only after a 3-month probation and one
  clean release wave.
- **How to start**: open the issue titled "Find a co-maintainer for
  core" (label `help wanted`, draft in docs/MAINTAINERS.md), link your
  track record, and begin with a few `good first issue` fixes.
- CODEOWNERS maps every path, so any PR automatically requests the
  right reviewer.

## Reporting security issues

**Do not open a public issue for vulnerabilities.**  
Follow the policy in [SECURITY.md](SECURITY.md) and report privately with reproduction steps, impact, and affected version.

---

## Community

- Be direct, technical, and respectful — see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- For ecosystem questions and announcements: [tarelgo.com](https://tarelgo.com).
- License: MIT (see [LICENSE](LICENSE)).