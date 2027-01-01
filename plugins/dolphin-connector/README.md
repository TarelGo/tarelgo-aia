# dolphin-connector (Dolphin Anty Connector for TarelGo AIA)

**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

Manages **Dolphin Anty** browser profiles through the Anty **Local API**
(default `http://127.0.0.1:3001`, available while the desktop app is
running and authorized) and hands running profiles to CDP consumers.
v1.1.0 adds **namespaced bindings** and the **AUTOMATION_NOT_ALLOWED**
error code for the connector wave (facebook / instagram / tiktok / reels).

What it adds to AIA, per the TZ:

- **profile lifecycle**: create (platform, proxy, timezone, locale,
  useragent + free-form passthrough), list, start **with automation**
  (`automation=1` → DevTools port + ws endpoint), stop, delete;
- **`dolphin_attach` = `attach_browser(profile_id)`** →
  `{port, ws_endpoint, cdp_http, cdp_ws}` — the hand-off point for
  **Playwright / Patchright / Selenium / Puppeteer**. The plugin opens the
  door; it never drives pages itself (no browser automation inside the
  kernel process — that is what keeps it stdlib-only and safe). The port
  and ws path ALWAYS come from the start-API response — every automation
  start mints a NEW RANDOM port, and the plugin refuses to hardcode one;
- **`dolphin_ensure_account_profile` = `ensure_profile_for_account(account_id, namespace?)`**
  → the strict **1:1 account-to-profile binding** (persisted in the fs
  jail): two accounts NEVER share a browser context, and the call is
  idempotent — an existing binding always wins. v1.1.0: bindings live in
  **namespaces** (`facebook` / `instagram` / `tiktok` / `reels` / …), so
  an Instagram account and a TikTok account with the same id never share
  a profile by accident; the empty namespace keeps the pre-1.1 flat keys,
  so existing Facebook bindings survive the upgrade untouched;
- **`dolphin_bindings` / `dolphin_unbind`** (v1.1.0): list bindings (one
  namespace or all) and release a binding without touching the profile;
- **structured error codes** the whole stack can branch on:
  `BAD_CONFIG`, `DOLPHIN_UNAVAILABLE`, `AUTH_FAILED`, `PROFILE_NOT_FOUND`,
  `PROFILE_ALREADY_RUNNING`, **`AUTOMATION_NOT_ALLOWED`** (403 — the Anty
  plan forbids automation starts; Starter or higher is needed),
  `ATTACH_FAILED`, `CREATE_FAILED`, `DELETE_FAILED`, `API_ERROR`.

![dolphin-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/dolphin-connector.png)

## Requirements

- Dolphin Anty desktop app **running and authorized** on the same machine
  as this plugin (loopback only — the network allowlist is
  `127.0.0.1`/`localhost`, and any other base is refused);
- Anty plan **Starter or higher** — API automation is not available on
  Free (the plugin surfaces the honest error Anty gives, with a hint);
- the Anty **API token** (Anty settings → API & Automation).

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `127.0.0.1`, `localhost` | the Anty Local API, loopback only |
| `secrets` | `dolphin_api_token` | Fernet-encrypted; scrubbed from every log |
| `fs` | yes | `bindings.json` (1:1 map), `auth.json` (JWT cache), `journal.jsonl` |

## Config (all fields have hover tooltips on the Plugins page)

| Key | Default | Meaning |
|---|---|---|
| `dolphin_api_base` | `http://127.0.0.1:3001` | Anty Local API base |
| `request_timeout` | `20` | per-call timeout, 1–20 s |
| `start_headless` | `0` | start profiles headless by default (`1`) or with a visible window (`0`) |
| `default_timezone` | — | IANA timezone for newly created profiles (e.g. `Europe/Moscow`) |
| `default_locale` | — | locale for newly created profiles (e.g. `en-US`) |

## Authentication — the documented ladder

1. Every call first tries `Authorization: Bearer <api-token>`.
2. On `401` the plugin exchanges the token via the documented
   `POST /v1.0/auth/login-with-token` and caches the JWT (memory +
   fs jail, so a restart does not re-login).
3. A second `401` becomes a loud `AUTH_FAILED` — never a silent retry
   loop.

## Actions

| Action | Params | Result |
|---|---|---|
| `dolphin_status` | — | reachability + auth probe |
| `dolphin_profiles` | `search?`, `limit?≤100` | `{dolphin.profiles}` (id, name, status, platform — whitelisted fields only) |
| `dolphin_profile_create` | `name`, `platform?`, `proxy?`, `timezone?`, `locale?`, `useragent?`, `extra_json?` | profile id into `{dolphin.profile_id}` |
| `dolphin_start` | `profile_id`, `headless?` | automation start → `{dolphin.start}` = `{port, ws_endpoint, cdp_http, headless}` |
| `dolphin_stop` | `profile_id` | stops the profile (GET per docs, defensive POST retry on 405) |
| `dolphin_attach` | `profile_id` | `attach_browser` → `{dolphin.attach}` = `{port, cdp_http, cdp_ws}` |
| `dolphin_ensure_account_profile` | `account_id`, `namespace?`, `name?`, `create_missing?`, `create_params?` | `{dolphin.binding}` = `{account_id, namespace, profile_id, profile_name}` |
| `dolphin_bindings` | `namespace?` | `{dolphin.bindings}` — the 1:1 map (one namespace or all) |
| `dolphin_unbind` | `account_id`, `namespace?` | releases the binding; the profile stays untouched |
| `dolphin_delete` | `profile_id` | irreversible delete + unbind |

The `proxy` param follows the Anty API shape
(`{"type": "http", "host": "…", "port": 8080, "user": "…", "pass": "…"}`);
`extra_json` passes through ANY other documented Anty field verbatim, so a
new Anty capability never waits for a plugin release. Proxy passwords are
never returned, logged or journalled — list output is a whitelist of safe
fields, not a redaction pass.

## Attaching automation tools to a started profile

`dolphin_start` / `dolphin_attach` return the documented Anty automation
payload:

```json
{"port": 50568, "ws_endpoint": "ws://127.0.0.1:50568/devtools/browser/c71c…",
 "cdp_http": "http://127.0.0.1:50568"}
```

- **Playwright / Patchright**:
  `browser = pw.chromium.connect_over_cdp("http://127.0.0.1:50568")`
- **Selenium**: use Anty's patched ChromeDriver against the same port
  (Anty ships its own undetected driver — link in their docs)
- **Puppeteer**: `puppeteer.connect({browserWSEndpoint: ws_endpoint})`

The Anty `wsEndpoint` is a PATH; the plugin composes the full
`ws://127.0.0.1:{port}{path}` for you. A profile that is already open
answers `409` → `PROFILE_ALREADY_RUNNING` with the stop-first hint (Anty
reports an automation port only on an automation start).

## Tree recipes

```json
{"act": "dolphin_ensure_account_profile", "params": {"account_id": "fb-main"}}
```

```json
{"act": "dolphin_ensure_account_profile",
 "params": {"account_id": "ig-client-7", "namespace": "instagram"}}
```

```json
{"act": "dolphin_start", "params": {"profile_id": "{dolphin.binding.profile_id}"}}
```

```json
{"act": "dolphin_stop", "params": {"profile_id": "42"}}
```

## Composition, not plugin-to-plugin calls

House rule of the pack: no plugin imports another plugin. The connector
plugins (`facebook-connector`, `instagram-connector`, `tiktok-connector`,
`reels-connector`) in dolphin mode talk to the SAME Anty API (through
their bridge sidecars for proxy-aware calls and CDP jobs) and carry their
own `profile_id` per account — all plugins stay independent, and trees
compose them:

```json
{"act": "dolphin_ensure_account_profile",
 "params": {"account_id": "fb-client-7"}}
```

```json
{"act": "dolphin_ensure_account_profile",
 "params": {"account_id": "tt-pool-2", "namespace": "tiktok"}}
```

## Journal & events

Every mutation (created / started / stopped / deleted / bound / unbound /
auth-failed / automation-refused) lands in the fs-jailed `journal.jsonl`
and on the event bus (declared `custom.dolphin.*` names):
`profile_created`, `profile_started`, `profile_stopped`,
`binding_removed`, `refused`. `security-audit` picks the `refused` rows
up automatically.

## Honest limits

- **Archive is not implemented**: the Local API exposes no archive route
  in its documentation — deletion is offered, archiving stays in the Anty
  UI; the plugin refuses to pretend otherwise.
- The plugin cannot drive pages (by design). For browser-side actions use
  the returned CDP endpoints from your own tooling, or the connector
  bridges in dolphin mode (`facebook-connector`, `instagram-connector`,
  `tiktok-connector`, `reels-connector`).
- Anty response shapes vary between builds; the plugin handles the
  documented `{data: [...]}` and bare-list forms, and anything else comes
  back as a structured `API_ERROR` with the raw (scrubbed) excerpt.
