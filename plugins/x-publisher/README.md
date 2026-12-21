# x-publisher (content.publish → `x_post`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Posts tweets through the **X API v2** (`POST https://api.x.com/2/tweets`)
with an OAuth 2.0 **user-context** access token. The API host is fixed to
`api.x.com` — the adapter cannot be aimed anywhere else, so a
prompt-injected tree can at worst post to YOUR account, never leak the
tokens to an attacker.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed host `api.x.com`, hard-coded in the module) | no admin-configured targets |
| `secrets` | `client_id`, `client_secret`, `access_token`, `refresh_token` | OAuth 2.0 user-context credentials, Fernet-encrypted at rest |
| `fs` | yes | the fs jail keeps the CURRENT rotated refresh token (`refresh.json`) so scheduled publishing survives AIA restarts |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Secrets — the one-time PKCE flow

X OAuth 2.0 user context needs a consent dance exactly once; the plugin
never opens a port for it — you run three commands by hand:

1. **Developer portal** (developer.x.com): create a Project + App with
   *User authentication settings* → Request **Offline access** and
   **Write** scopes, Callback URI `http://localhost` (never actually
   contacted), app type *Confidential*. Note the **Client ID** and
   **Client Secret**.
2. **Consent URL** (browser, logged in as the posting account):

   ```
   https://x.com/i/oauth2/authorize?response_type=code&client_id=CLIENT_ID
     &redirect_uri=http://localhost&scope=tweet.read%20tweet.write%20offline.access
     &state=st1&code_challenge=CHALLENGE&code_challenge_method=S256
   ```
   where `CHALLENGE` = base64url(sha256(random verifier)) — one line of
   Python: `import hashlib,base64; v="any-long-random-string";
   print(base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"="))`
3. **Exchange the code** for tokens:

   ```
   curl -u 'CLIENT_ID:CLIENT_SECRET' -d 'grant_type=authorization_code&
     code=CODE_FROM_REDIRECT&client_id=CLIENT_ID&redirect_uri=http://localhost&
     code_verifier=VERIFIER' https://api.x.com/2/oauth2/token
   ```

Paste the response's `access_token` and `refresh_token` into the secrets
on the Plugins page. That's all — from here the plugin refreshes the
access token itself (in memory, ~2 h cycle) and keeps the ROTATED refresh
token in the fs jail; after a restart the jail token is used first and
the pasted one is the fallback. **Revoke anything, any time** from the
developer portal — the adapter just starts refusing, loudly.

## Action `x_post`

| Param | Required | Meaning |
|---|---|---|
| `text` | yes | the tweet body; `{text}` is replaced by the run's draft |
| `title` | no | X has no titles — prepended as the first line |

Caps: 280 chars (standard X limit) — longer input is refused, not
truncated. Returns the `x.com` status URL of the tweet.

## Tree recipe

```json
{"act": "x_post", "params": {"text": "{text} {utm.link}", "title": "Launch"}}
```

> **Tip (HITL):** put `{"act": "wait_approval", "params": {"prompt":
> "Post to X?", "via": "telegram"}}` right before `x_post` — X has no
> drafts, so a human verdict IS the draft gate.

## Honest refusals

- `403` — the app's tier lacks write access or hit its monthly post cap
  (the cheapest honest tier is the target: the adapter never retries a
  tier refusal);
- `429` — the tier's rate cap is exhausted; the message says so;
- `401` — one clean token refresh + one retry, then a loud refusal.
