# service-onboarder

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The onboarding desk for external services — the honest answer to
"automate the registration on GitHub / Telegram / Notion / ...":

- **Registration stays human.** Every provider guards signup with
  captcha, e-mail/2FA confirmation and terms that forbid automation —
  and none of them offers an official "create account" API. This pack
  ships nothing without an official API, so no plugin fills signup
  forms. What the desk does instead:
- **`onboard_checklist`** renders the service's registration checklist:
  the official start URL, the exact steps, what to bring back (the
  credential shape), where it is pasted in AIA, and how the result is
  checked. A tree can mail it, post it to a chat, or print it into the
  run trace.
- **`onboard_verify`** checks a freshly pasted credential against the
  service's **official whoami endpoint** BEFORE any publisher is allowed
  to trust it. The token lives in the plugin's declared secrets
  (Fernet-encrypted at rest), is never echoed, never lands in facts,
  letters or the event bell — the result names the ACCOUNT, not the key.

## Supported services

| `service=` | Guide | Live verify | Credential | Pasted into |
|---|---|---|---|---|
| `github` | account + fine-grained PAT | yes (`api.github.com /user`) | `github_pat_...` | `github_token` of github-link-pro / github-access-manager |
| `telegram-bot` | BotFather walkthrough | yes (`/bot<token>/getMe`) | bot token | telegram-link / telegram-publisher / telegram-approval |
| `discord-bot` | developer application + OAuth invite | yes (`/api/v10/users/@me`) | bot token | discord-publisher / discord-comments / discord-approval |
| `notion` | internal integration + Connections | yes (`/v1/users`) | `ntn_...` | notion-pro token secret |
| `google-cloud` | project + Sheets/Drive API + service-account JSON | — (JWT per request; plugins self-test) | JSON file | google-sheets-pro / google-drive-pro |
| `smtp` | 2FA + app password | — (a real letter is the test) | app password | notify-hub `channels_json` / Pro smtp-mailer |
| `mastodon` | Preferences → Development → new application | yes (instance `/api/v1/accounts/verify_credentials`) | token + base URL | mastodon-publisher |
| `bluesky` | app password | — (handle+password pair) | app password | bluesky-publisher |
| `openai` | platform key | yes (`/v1/models`) | `sk-...` | llm-providers-pro / ways-pro |
| `anthropic` | console key | yes (`/v1/models`) | `sk-ant-...` | llm-providers-pro / ways-pro |
| `discourse` | admin API key (bot user) | — (kernel connection test) | API key | kernel Discourse connect |

`onboard_list` prints this catalogue into `{onboard_list}`;
`onboard_checklist service="list"` is the same list.

## Actions

| Action | Params | Result |
|---|---|---|
| `onboard_list` | — | catalogue into `{onboard_list}`, counts into facts |
| `onboard_checklist` | `service` (required; `list` = catalogue), `purpose` (optional) | checklist into `{onboard_checklist}`, `onboard_service`, `onboard_steps`, `onboard_verifiable` facts |
| `onboard_verify` | `service` (required), `instance_url` (mastodon only) | `onboard_verified` = yes/no, `onboard_account` facts; detail names the account |

## Permissions

| Permission | Value | Why |
|---|---|---|
| network | — (none declared) | verification rides direct `httpx` with in-code host guards (the mastodon-publisher posture) |
| secrets | `github_token`, `telegram_bot_token`, `discord_bot_token`, `notion_token`, `openai_api_key`, `anthropic_api_key`, `mastodon_access_token` | the tokens verified by `onboard_verify`; decrypted only at call time |
| fs | false | nothing stored, nothing to clean up |
| approvals | false | the desk never decides anything |

## Config

| Key | Default | Meaning |
|---|---|---|
| `allowed_hosts` | empty | hosts the **Mastodon** verify may call (comma-separated, `*.example.com` wildcards). Empty = mastodon verify refused. Every other service is pinned to its official host. |
| `verify_timeout` | `10` | per-call timeout, clamped 3..20 s; response body capped at 20 KB |
| `api_overrides` | empty | JSON like `{"github": "http://127.0.0.1:8123"}` — **loopback only** (tests / GitHub Enterprise). Plain http is refused everywhere else; live tokens always go to the official host. |

## Security posture

- Fixed official hosts for everything except Mastodon; no URL comes
  from a tree, so a prompt-injected plan cannot aim a token anywhere.
- The token is scrubbed from every error message (`***`), and the
  Telegram verify builds its URL inside the plugin — the token never
  appears in details, facts or the bell.
- HTTP refusals are explained honestly: 401 = wrong/expired,
  403 = valid but insufficient rights.
- No background threads, no open ports, no fs writes, no new
  dependencies (`httpx` is already a kernel dependency).

## Setup

1. Copy the folder into `AIA_PLUGINS_DIR` (default `plugins/`), press
   **Rescan**, enable the plugin (it ships disabled).
2. Paste the credential you want verified into the matching **secret**
   on the Plugins page (e.g. `github_token`).
3. For Mastodon set `allowed_hosts` to your instance host.

## Example trees

Mail yourself the GitHub checklist:

```json
{"op": "THEN", "items": [
  {"act": "onboard_checklist", "params": {"service": "github",
          "purpose": "buyer onboarding for the Pro storefronts"}},
  {"act": "notify_send", "params": {"channel": "email", "title": "GitHub checklist",
          "text": "{onboard_checklist}"}}
]}
```

Prove a token works before the first publish (HITL in front of the
side effect, per the house rule):

```json
{"op": "THEN", "items": [
  {"act": "onboard_verify", "params": {"service": "telegram"}},
  {"act": "wait_approval", "params": {"prompt": "Telegram credential "
          "{facts.onboard_verified} for {facts.onboard_account} — publish?", "via": "telegram"}},
  {"act": "tg_post", "params": {"title": "...", "body": "{text}"}}
]}
```
