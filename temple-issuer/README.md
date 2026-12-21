# Temple Issuer 1.0 — the unified NULL1 registry

The single source of truth for NULL1 sigils of the whole Nest (the Nest
spec section 2). Nest issues owner sigils here; every instance's Temple in
`issuer_mode=remote` issues agent sigils here and keeps only a disposable
local cache. **No NULL1 exists until this service says so.**

- FastAPI + SQLite (WAL), ~25 MB RAM, stdlib + fastapi/uvicorn only.
- Loopback by default (`ISSUER_HOST=127.0.0.1`): never expose it to the
  internet — Nest and the instances reach it over the private network.
- Bearer key (`ISSUER_API_KEY`, >= 16 chars; the service REFUSES to boot
  without one). No secrets are stored — the registry holds identities,
  not credentials.
- Flat single-line logs (grep-first), size-rotated 5 MB x 3.

## NULL1 format (unchanged, byte-compatible with temple 3.1+)

`NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C` — 25 Crockford Base32 symbols
(alphabet `0123456789ABCDEFGHJKMNPQRSTVWXYZ`, no I/L/O/U), check symbol
= `Σ v(ch)·2^i mod 37` over the reversed serial, encoded over the
37-symbol alphabet (32 + `*~$=U`). Serial space: 32^25 ≈ 10^37 — far
beyond any collision concern.

## API

| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/issue` | `{agent_id?, class, owner_null1?, workspace?, tga?, issuer}` | `{sigil, serial, created}` — **idempotent** by `issuer|workspace|agent_id`: the same params always return the same sigil |
| POST | `/resolve` | `{agent_id, workspace?}` | `{sigil, class, workspace, tga}` |
| POST | `/lookup` | `{sigil}` | the full card (issuer, owner, workspace, tga, created_at) |
| POST | `/validate` | `{sigil}` | `{valid, reason, exists}` — format + check char + registry |
| GET | `/stats` | — | counts by class / workspace / issuer |
| GET | `/audit` | `?limit=&action=` | the audit tail |
| GET | `/health` | — | liveness (no key) |

Classes: `CORE | PLUGIN | OTHER` (the Nest spec set) plus the temple breeds
`PRM | HNT | ADV | EXT | SQD | TRL` (instances register their agents).

## Run

```bash
pip install -r requirements.txt
ISSUER_API_KEY=$(openssl rand -hex 24) python3 run.py   # 127.0.0.1:9100
```

Production: `deploy/temple-issuer.service` (User=issuer, hardened, data
in `/srv/temple-issuer/data`), installed by `deploy/install.sh`.

## Logs — grep recipes

```
tail -f /srv/temple-issuer/data/issuer.log
grep 'sigil_issued'       issuer.log
grep 'sigil_issued .*replayed=True' issuer.log   # idempotent replays
grep ' class_=PLUGIN'     issuer.log
grep 'auth_rejected'      issuer.log             # bad-key attempts
grep 'ERROR'              issuer.log
```

Every line: `2026-12-20T08:30:00+03:00 INFO [issuer] sigil_issued req=a1b2 sigil=NULL1-… class_=PLUGIN 12ms`.
Keys that look secret-ish (`*key*`, `*token*`, `*password*`) are masked
automatically — `abcd…wz` fingerprints stay greppable without leaking.

## Tests

`python3 tests/test_issuer_service.py` (from the repo root) — 22 checks:
issue → valid NULL1, idempotent re-issue, typo detection, resolve/lookup,
key auth, classes, stats, audit.
