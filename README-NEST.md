# TarelGo Nest — the Nest wave (v1.3.5)

**Two new services + two plugin waves, the AIA core untouched (still
1.3.2).** This is the "Гнездо" (Nest) delivery: one dashboard over up to
5 independent AIA instances, one unified NULL1 registry, invites with
QR, SSO, hard limits, audit everywhere — and the flat grep-first logging
the whole wave is built on.

```
deploy/
  install.sh                  # clean-VPS installer (users, venvs, units, secrets)
  nest.service                # the control plane (127.0.0.1:9000)
  temple-issuer.service       # the unified NULL1 registry (127.0.0.1:9100, loopback)
  nest-backup.{service,timer} # nightly backup pass
  Caddyfile.example           # wildcard TLS + /sso routing + forward_auth variant
  50-nest-systemctl.conf      # sudoers fragment for the non-root variant
nest/                         # Nest 1.0 — control plane (FastAPI + SQLite)
temple-issuer/                # Temple Issuer 1.0 — the ONE NULL1 registry
plugins/sso-gate/             # NEW plugin: instance-side SSO JWT receiver
plugins/temple/               # 3.1.0 → 3.2.0: issuer_mode local|remote
```

## What changed where

| Piece | Version | Change |
|---|---|---|
| `nest/` | **1.0.0** (new service) | logins (argon2id), invites (link+QR+temp password+magic), instances (systemd+venv provisioning, TGA, ports, limits), SSO JWT (HS256 60s + one-time jti), audit, backups, dark RU/EN dashboard |
| `temple-issuer/` | **1.0.0** (new service) | the single source of truth for NULL1: issue (idempotent by issuer\|workspace\|agent_id), resolve, lookup, validate, stats, audit; Crockford Base32 25+check, byte-compatible with temple |
| `plugins/temple` | **3.1.0 → 3.2.0** | `issuer_mode: local\|remote` — in remote mode issuance goes to the Temple Issuer over HTTP; the local sigils table becomes a disposable cache; offline issuance fails closed and loudly |
| `plugins/sso-gate` | **1.0.0** (new plugin) | instance-side SSO receiver via the ingest door: signature + exp + slug + one-time jti, grant ledger, `custom.sso.login/denied` |
| core | untouched | — |

## Install (clean VPS)

```bash
bash deploy/install.sh        # users, venvs, secrets, units, timer
# then DNS *.nest.domain -> host, wildcard TLS (ACME DNS-01), Caddyfile
# open https://nest.example.com -> first admin -> Invites -> first instance
```

Details, API tables and the SSO design (what works without touching the
kernel and why): `nest/README.md`, `temple-issuer/README.md`,
`plugins/sso-gate/README.md`.

## Logs — the wave contract

Both services (and the plugin's ledger) log FLAT single lines:
`2026-12-20T08:30:00+03:00 INFO [nest] sso_accepted actor=acme ip=… target=acme 12ms`.
Grep-first, size-rotated (5 MB x 3), secret keys auto-masked. Recipes:
`grep 'sso_accepted' nest.log`, `grep 'target=acme' nest.log`,
`grep 'sigil_issued' issuer.log` — full lists in both READMEs.

## Tests

`bash tests/run_all.sh` — the whole battery: issuer 22, nest 51,
sso-gate 14, temple-remote 12, logging 15 + every pre-existing suite.
The temple pytest suite (71 checks) runs when the kernel package `aia`
is on PYTHONPATH (core workspace).
