# linkedin-publisher (content.publish → `linkedin_post`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Publishes feed posts through the **versioned Posts API** (`POST
https://api.linkedin.com/rest/posts`) with a member access token.
Host fixed, version pinned — the adapter cannot be aimed anywhere else.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed host `api.linkedin.com`, hard-coded) | no admin-configured targets |
| `secrets` | `access_token` | the member token, Fernet-encrypted at rest |
| `fs` | no | nothing to store |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Setup — the honest path (no magic)

1. developer.linkedin.com → **Create app** (you need a LinkedIn company
   page). In **Products**, request **Share on LinkedIn** — the
   `w_member_social` scope. Approval for your own account is quick.
2. **Auth** tab: add a redirect URL, then run the OAuth 2.0 three-legged
   flow for YOUR account (LinkedIn's built-in *Token generator* tool on
   the app page does this in one click for your own member).
3. Paste the `access_token` into the secret. Member tokens live about
   **60 days** — the plugin's refusal on 401 says so, no mystery.
4. The **author URN**: call
   `GET https://api.linkedin.com/v2/userinfo` with the same token — the
   `sub` field is the member id. Fill `author_urn` =
   `urn:li:person:<sub>` on the Plugins page.

## Action `linkedin_post`

| Param | Required | Meaning |
|---|---|---|
| `text` | yes | the commentary; `{text}` is replaced by the run's draft |
| `title` | no | LinkedIn has no title field — prepended as the first line |
| `visibility` | no | `PUBLIC` (default) / `CONNECTIONS` / `LOGGED_IN` |

Caps: 3000 chars (commentary limit). Returns the
`linkedin.com/feed/update/…` URL.

## Tree recipe

```json
{"act": "linkedin_post", "params": {"text": "{text} {utm.link}", "title": "Release"}}
```

> **Tip (HITL):** LinkedIn has no drafts. The house pattern is a
> `wait_approval` node right before `linkedin_post` — a human verdict is
> the draft gate, silence never publishes.

## Honest refusals

- `403` — the app lacks the Share-on-LinkedIn product / the member never
  granted `w_member_social` — reported with the platform detail;
- `401` — the 60-day member token expired: re-mint in the Auth tab;
- 4xx — the RestLi error JSON surfaces, scrubbed.
