# Quickstart

Get TarelGo AIA running on a small VPS in about ten minutes. No Docker,
no external databases, no mandatory cloud services.

> **TarelGo AIA** — free, featherweight orchestrator for a herd of AI agents.
> AIA thinks. NEURO reason. AIKI act.

---

## Requirements

- Linux (any modern distro; tested on Ubuntu 24.04)
- Python 3.10 or newer
- ~150–200 MB RAM at idle
- Any subset of free LLM API keys:
  - **Gemini** — https://aistudio.google.com/apikey (~1,500 req/day)
  - **Groq** — https://console.groq.com/keys (~14,400 tokens/min)
  - **OpenRouter** — https://openrouter.ai/keys (50 req/day on `:free`)

The provider chain tries each key in order (Gemini → Groq → OpenRouter) until
one succeeds. Empty keys are skipped — one key is enough to start.

---

## Install

```bash
# 1. clone the repository
git clone https://github.com/TarelGo/tarelgo-aia.git
cd tarelgo-aia

# 2. create a virtualenv and install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. copy the example env file
cp .env.example .env

# 4. generate the hidden panel path (put it into .env as AIA_ADMIN_PATH)
python -c "import secrets; print('panel-' + secrets.token_urlsafe(16))"
```

Open `.env` in your editor and fill in at minimum:

```env
AIA_ADMIN_PATH=panel-xxxxxxxxxxxxxxxx
GEMINI_API_KEY=...
GROQ_API_KEY=...
OPENROUTER_API_KEY=...
```

The panel path **must** be set before first run — otherwise a random path is
generated on every start and you will not be able to find the admin page.

---

## First run

```bash
uvicorn aia.web.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/<your-hidden-panel-path>` in a browser.

On the first visit, a setup wizard asks for:

1. A **passphrase** (16+ characters). Hashed with argon2id.
2. **TOTP enrollment** — scan the QR code with any TOTP app
   (Aegis, 1Password, Authy). The secret is stored encrypted.

After setup, **demo data** is seeded automatically so you can explore without
touching a real endpoint:

- 1 master AIA
- 2 AIKI workers
- 1 NEURO reasoner
- 1 safe loopback connect (`http://127.0.0.1`)
- 2 example tasks

---

## Add your first real agent

1. **Connects** page → add a real endpoint
   (host, port, path, API key if needed, per-connect domain whitelist,
   daily quota).
2. **Registry** page → clone one of the demo AIKI or create a new one.
3. **Bindings** tab on the AIKI → attach the new connect, pick a time
   window, set `runs/day`, enable weekdays.
4. **Templates** page → write an action tree (see
   [architecture.md](architecture.md#action-trees) for the DSL).
5. **Watch** page → confirm the schedule looks right.
6. Hit **Dry-run** on the AIKI first — this evaluates the tree against
   current facts without touching the network or spending LLM tokens.

---

## Enable your first plugin

Plugins are optional. AIA's core works on its own; plugins extend it.

```bash
# core ships with three bundled plugins
ls plugins/
# example-hello  telegram-approval  discord-approval

# in the admin panel:
# Settings → Plugins → enable "example-hello"
```

`example-hello` registers a single safe action (`hello_ping`) that writes a
line into the event bell. It is the minimal reference skeleton for writing
your own plugin — see [plugin-api.md](plugin-api.md).

For HITL approvals via Telegram or Discord, enable the corresponding
transport plugin and follow its README (in the plugins repo —
https://github.com/TarelGo/tarelgo-aia-plugins).

---

## Production deployment

Two files in `deploy/` cover the common case:

- `tarelgo-aia.service` — systemd unit for running the app under a
  dedicated user, restart-on-failure, logs to journald.
- `nginx.conf.example` — reverse proxy with WebSocket-safe settings and
  TLS termination via certbot.

```bash
# copy the systemd unit
sudo cp deploy/tarelgo-aia.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tarelgo-aia

# nginx + certbot
sudo cp deploy/nginx.conf.example /etc/nginx/sites-available/tarelgo-aia
sudo ln -s /etc/nginx/sites-available/tarelgo-aia /etc/nginx/sites-enabled/
sudo certbot --nginx -d your-domain.example
```

Then in `.env`:

```env
AIA_HTTPS_ONLY=1
AIA_PUBLIC_URL=https://your-domain.example
```

`/health` is an unauthenticated liveness probe for uptime monitoring.

---

## Optional hardening

- `AIA_IP_ALLOWLIST` — comma-separated IPs or CIDRs; only these can reach
  the panel.
- `AIA_RUNS_RETENTION_DAYS` — how long to keep run history (default 30).
- `AIA_TRASH_DAYS` — how long deleted rows stay in trash (default 7).

`audit_log` and `login_attempts` are **never** auto-pruned.

---

## Next steps

- [architecture.md](architecture.md) — how the family, tree interpreter,
  and plugin system fit together.
- [plugin-api.md](plugin-api.md) — full contract for writing plugins.
- [PLUGIN_API.md on GitHub](https://github.com/TarelGo/tarelgo-aia/blob/main/docs/PLUGIN_API.md) —
  the version that ships with the repo.
- Free plugin pack — https://github.com/TarelGo/tarelgo-aia-plugins

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)