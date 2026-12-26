# auth-connect — Sign in with Google / Apple ID verification

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). The
authentication category: OIDC ID tokens minted by Google and Apple are
verified locally — **RS256 (RSA, PKCS#1 v1.5) on the standard library
only**, public keys from the vendor JWKS endpoints. No vendor SDK, no
secrets, no external verifier service.

## Providers

| Provider | JWKS endpoint | Issuer | Audience config |
|---|---|---|---|
| Google | `https://www.googleapis.com/oauth2/v3/certs` | `https://accounts.google.com` | `google_aud` (OAuth client id) |
| Apple | `https://appleid.apple.com/auth/keys` | `https://appleid.apple.com` | `apple_aud` (Services ID) |

## Actions

| Action | Params | What it does |
|---|---|---|
| `auth_providers` | — | catalog + the audience config each provider needs |
| `auth_jwks` | `provider` | list the vendor's current signing keys (kid, bit length) → `vars["auth"]["keys"]` |
| `auth_verify_id_token` | `provider`, `id_token` | FULL verification — claims land in `vars["auth"]["claims"]`, `sub`/`email` on top level |
| `auth_decode_claims` | `provider`, `id_token` | UNSAFE decode without signature check — explicitly labeled, debugging only |

## What verification enforces (in order)

1. shape: three base64url segments, ≤ 8 KB, charset allowlist;
2. `alg` pinned to **RS256** — `none` / HS256 downgrades refused;
3. `kid` present and known in the vendor's current JWKS;
4. RS256 signature verifies against the fetched RSA key (pure
   `pow`-based RSA + PKCS#1 v1.5 padding compare with
   `hmac.compare_digest`);
5. `iss` equals the vendor issuer;
6. `aud` equals the configured audience — **verification REFUSES while
   `google_aud` / `apple_aud` is unset**: a token issued for another
   client must never pass;
7. `exp` in the future (clock skew configurable, default 60 s).

Every refusal emits `custom.auth.refused`; the failure detail says
exactly which check failed.

## Security posture

- **No secrets** — verification is public-key work; nothing to leak;
- the audience check binds a verified token to YOUR application (the
  aud claim is what prevents token replay across apps);
- tokens are never echoed: details carry `sub`/`email` only, capped;
- `auth_decode_claims` results are stored under `auth.unverified=true`
  and its detail is prefixed UNVERIFIED — never use it for access
  decisions (the README says it, the detail says it, the code means it);
- answers capped at 20 KB, 25 s timeout, https-only vendor hosts.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `www.googleapis.com`, `appleid.apple.com` | JWKS endpoints |
| `secrets` | — | none needed (public-key verification) |
| `fs` | false | stateless — keys are fetched per call |
| `approvals` / `tasks` / `pride` / `ingest` | false | verification bridge only |

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/auth-connect/tests -q
```

The suite mints and signs real tokens with a bundled RSA test key
(pure-python signing) and verifies them through the plugin's own RS256
path — no network, no kernel.

## Notes

- The token comes from your frontend's Google/Apple sign-in flow
  (`credential` / `identityToken`); this plugin is the SERVER-SIDE
  verifier your AIA scenario runs before trusting the identity.
- Google tokens rotate keys roughly daily; Apple rarely. The plugin
  fetches JWKS per verification — stateless by design (a cached-key
  mode can be added later without breaking the contract).
- `email` is checked only for presence — Google's `email_verified`
  claim stays available inside `auth.claims` for your scenario logic.
