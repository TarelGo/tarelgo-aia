# oauth-token-manager

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo AIA token-keeper** — the token lifecycle for the whole pride:
register once, stay fresh forever, revoke loudly. Free plugin, ships
disabled.

Removes the whole class of «every publisher pulls its own refresh» errors:
the manager owns registration, refresh, status and revocation; publishers
keep their own secret plumbing, but the freshness problem stops being theirs.

| Action | What it does |
|---|---|
| `oauth_register` | Stages a client (token/auth/revoke endpoints, grant, scopes, PKCE) and creates **ONE admin approval** — the client is usable only after the Chief approves. Credentials (`client_id` / `client_secret` / password-grant fields) live ONLY in the `clients_json` secret, never in trees. Stores `{oauth.<client>.approval_id}` / `{oauth.<client>.status}`. |
| `oauth_refresh` | Exchange a code (authorization_code + PKCE S256), refresh a token, or run `client_credentials` / `password` grants. Exponential backoff (5→300 s) + an error-code dictionary. Stores `{oauth.<client>.fresh}` / `{oauth.<client>.last_refresh}`. |
| `oauth_status` | Lifetime, 401 counters, masked token hints (`Ey12****(842)`), pending-authorization URLs (PKCE verifier stored, never shown) into `{oauth.status_text}`. |
| `oauth_revoke` | RFC 7009 revocation at the provider + local wipe. |

## The security spine

- **Registration under HITL.** `oauth_register` writes a `staged` entry and
  a pending approval; the reconciler activates it only on APPROVE
  (`custom.oauth.registered`, `status: activated`). A REJECT refuses the
  registration (`custom.oauth.refused`). A prompt-injected tree cannot aim
  credentials at an attacker's token URL — only the Chief can.
- **Tokens never leave the store.** The token store (`tokens.enc`) is
  Fernet-encrypted with the kernel master key (same mechanism as every
  fs-jailed secret). Journals, audit events and tree variables carry masked
  hints and freshness flags only — the full token value appears nowhere:
  not in the bell, not in `security-audit`, not in `tarelgo-logs`, not in
  run facts.
- **Reuse detection burns the family.** A refresh with a retired refresh
  token, or `invalid_grant` from the provider during refresh, wipes EVERY
  token of that client locally and fires `custom.oauth.family_revoked`
  (RFC 6749 BCP 2.4.1.1). Re-register to start over.
- **Network refused by default.** Stdlib `urllib`, https-only, redirects
  refused, userinfo URLs refused, private/loopback/link-local/cloud-metadata
  targets refused (`allow_private_addrs: 1` is the explicit admin opt-out
  for a self-hosted Keycloak on the LAN).
- **No heavy SDK.** Stdlib `urllib.request` + `hmac`/`hashlib` for PKCE S256 —
  nothing to install, nothing to update, VPS-friendly.

## The transparent 401 hook (`after_tool_call`)

Plugin API 2.0 ships the `after_tool_call` decision point — so the hook
exists (the TZ's fallback «explicit tree step» is also here as
`oauth_refresh`). Flow:

1. a publisher action returns `ok: False` with `401` in the detail;
2. the hook finds the client registered with that `publisher_action`
   (e.g. `x_post`);
3. the token is refreshed once (debounced by `refresh_debounce_s`, default
   60 s; bounded by `refresh_timeout_s`, default 8 s);
4. the hook returns `modify(detail + " | oauth-token-manager: client 'x'
   token refreshed transparently — retry this node")` — the tree (or the
   agent) retries the node against the fresh token.

The hook is **fail-open by design** (`on_failure: fail-open`): it is an
optimizer, not a gate — a crashed hook never punishes a publisher. Auto
refresh can be switched off (`auto_refresh: 0`), keeping the explicit
`oauth_refresh` action as the only path.

## Setup (first client — the proof loop)

1. Put credentials into the `clients_json` secret (Plugins page), one entry
   per client:

   ```json
   {
     "x-main": {
       "client_id": "your-client-id",
       "client_secret": "your-client-secret"
     }
   }
   ```

2. Register from a tree (or the agent):

   ```json
   {"act": "oauth_register", "params": {
       "client": "x-main",
       "grant": "authorization_code",
       "token_url": "https://api.x.com/2/oauth2/token",
       "auth_url": "https://api.x.com/2/oauth2/authorize",
       "scope": "tweet.read tweet.write users.read offline.access",
       "pkce": true,
       "publisher_action": "x_post"}}
   ```

3. Approve the pending approval (any HITL transport / admin panel).
4. `oauth_status` shows the authorization URL (PKCE challenge included);
   authorize in the browser, paste the code:
   `oauth_refresh {client: "x-main", code: "<code>"}` — tokens stored.
5. From then on: `oauth_refresh {client: "x-main"}` keeps it fresh; the
   401 hook keeps publishers fresh; `oauth_revoke` burns it cleanly.

`client_credentials` and `password` grants skip the browser dance (password
grant only for services already using it — migrate away when possible).

## Permissions

| Permission | Why |
|---|---|
| `network` | empty — endpoints are admin-registered and called over stdlib with the checks above (mcp-bridge / net-doctor trust model). |
| `secrets` | `clients_json` — the admin-edited credentials map, Fernet at rest. |
| `fs` | Private jail: `clients.json` (metadata, NO credentials), `tokens.enc` (Fernet-encrypted), `state.db` (counters). |
| `approvals` | The registration approval (`ctx.approval_request` / `ctx.approval_result`). |

Events: `custom.oauth.refused`, `custom.oauth.registered`,
`custom.oauth.refresh_failed`, `custom.oauth.family_revoked`,
`custom.oauth.revoked`. None of them ever carries token material.

## Honest limitations

- Publishers still read their own static `api_key` secrets — the manager
  keeps tokens fresh and revokes families, but feeding a rotated token INTO
  a publisher's secret store automatically is a kernel-side change and
  deliberately out of scope here (no kernel edits in this pack). The 401
  hook + retry loop is the bridge until then.
- `password` grant is supported only because some services still use it —
  every new client should be authorization_code (+PKCE) or
  client_credentials.
- The reconciler polls approval state every 10 s — an approval granted
  mid-second activates within one cycle.
- No refresh-token rotation across MULTIPLE instances of AIA sharing one
  client — one pride per client credentials, or the family revocation will
  fire (that is the RFC-correct behavior, not a bug).

## License

MIT — see `LICENSE` in this folder.
