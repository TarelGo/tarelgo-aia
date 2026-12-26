# TarelGo AIA — Official Plugins

Official TarelGo Development plugin pack for TarelGo AIA.

> **AIA thinks. NEURO reasons. AIKI acts. You decide.**
> Eleven free plugins for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia):
> three transport adapters give AIKI a *voice* (HITL approvals and messages
> via WhatsApp, WeChat, MAX), github-bridge is the *hands* (repositories, code,
> push, PR, CI), task-composer v3 is *the planning brain* (a task in plain
> words → a validated Trail → a real kernel task, 47 skills), web-eye is
> *eyes and hands on the web* (browser + OCR/Vision), pride-call is
> *the telephone*, courier is the *carrier pigeon*, scribe is the *notary*
> (documents and PDF), atlas is the *cartographer*, diagnostics-dashboard is
> the diagnostics *aggregator*. Thin kernel, thick plugins — the kernel stays
> untouched; the plugins implement the kernel's contracts.

**All eleven ship with the main repository (the `plugins/` folder) and are
OFF by default** (`default_on: false` on each): enable only what you need
on the Plugins page.

| Plugin | Priority | Type | Platform | Actions | Verdicts (by=) |
| --- | --- | --- | --- | --- | --- |
| [whatsapp-adapter](whatsapp-adapter/) | P0 | voice | WhatsApp Cloud API (`graph.facebook.com`) | `wa_send`, `wa_hitl`, `wa_chat_read` | `tarelgo:whatsapp:<wa_id>` |
| [max-adapter](max-adapter/) | P1 | voice | MAX Bot API (`platform-api2.max.ru`) | `max_send`, `max_hitl`, `max_chat_read` | `tarelgo:max:<user_id>` |
| [wechat-adapter](wechat-adapter/) | P1 | voice | WeChat Official/Service Account (`api.weixin.qq.com`) | `wx_send`, `wx_hitl`, `wx_chat_read` | `tarelgo:wechat:<openid>` |
| [github-bridge](github-bridge/) | P1 | hands | GitHub REST API (`api.github.com`) | 19 × `gh_*`: repo/read/write/delete/push/pull/branch/merge/commits/issue/label/pr/release/actions/status/search/gists/events/api | verdicts via kernel approvals (execute-on-approve) |
| [task-composer](task-composer/) | — | planning | AIA kernel (Plugin API 2.x, no network) | `compose_guide`, `compose_skills`, `compose_validate`, `compose_submit`, `compose_status`, `compose_board` + a catalog of 47 skills | execute-on-approve gate + `wait_approval` + the drag & drop planning board (board.py sidecar) |
| [web-eye](web-eye/) | P1 | eyes+hands | Playwright bridge + Vision API (`vision.googleapis.com`, Yandex, Baidu) | 6 × `we_*`: open/click/fill/extract/ocr/describe | HITL before submit (execute-on-approve) |
| [pride-call](pride-call/) | P1 | telephone | Twilio / Voximplant / Zadarma / SIP-webhook + TTS (ElevenLabs/OpenAI/Yandex/Piper) | 5 × `pc_*`: call/tts/play/hangup/status | HITL before each call (execute-on-approve) + a daily limit |
| [courier](courier/) | P1 | mail | Gmail API / MS Graph / IMAP bridge | 5 × `mail_*`: list/read/search/classify/digest | read-only; the digest is an event + notify |
| [scribe](scribe/) | P1 | documents | WeasyPrint bridge / Google Docs / MS Graph | 4 × `doc_*`: generate_pdf/fill_template/edit_diff/export | HITL before handing over the artifact |
| [atlas](atlas/) | P1 | maps | OSM / Google / Mapbox / Yandex / 2GIS / Amap | 5 × `places_*`/`maps_*`: search/nearby/geocode/route/link | search only; booking goes through web-eye with its own HITL |
| [diagnostics-dashboard](diagnostics-dashboard/) | P3 | aggregator | net-doctor + tarelgo-logs (via ctx.action_call) | 4 × `dash_*`: overview/providers/errors/health | fail-degraded; no secrets, no network |

## TarelGo branding

Every plugin is built around **one main variable — `TARELGO`**, the brand
hub: kernel context, brand constants, caches, background threads and all
observability. Without going overboard — a couple of unique tarelgo_*
variables per plugin:

- `TARELGO.verdict_source = "tarelgo:<platform>"` — verdict attribution in
  the kernel journal (`tarelgo:max:12345`, `tarelgo:whatsapp:<wa_id>`, ...);
- `TARELGO.event_ns = "custom.tarelgo.<platform>"` — event bus namespaces:
  `custom.tarelgo.github.webhook.push`, `custom.tarelgo.composer.gate_pending`,
  `custom.tarelgo.webeye.open`, `custom.tarelgo.pridecall.call.executed`,
  `custom.tarelgo.courier.digest.ready`, `custom.tarelgo.atlas.route`, ...;
- `TARELGO.log_tag = "[tarelgo:<plugin>]"` — the prefix in the event bell;
- messenger button payloads: `tarelgo:approve:<id>` / `tarelgo:reject:<id>`;
- background threads: `tarelgo-max-longpoll`, `tarelgo-github-hitl`,
  `tarelgo-composer-hitl`, `tarelgo-webeye-hitl`, `tarelgo-pridecall-hitl`,
  `tarelgo-scribe-hitl`, ...;
- greppable signatures: `tarelgo:composer:v2`, `tarelgo:web-eye:v1`,
  `tarelgo:pride-call:v1`, `tarelgo:courier:v1`, `tarelgo:scribe:v1`,
  `tarelgo:atlas:v1`, `tarelgo:diagnostics-dashboard:v1` — on every audit
  entry, deferred op and approval card.

## Common to all eleven

- The kernel stays untouched: the adapters implement `message.send` /
  `hitl.request` / `chat.read`, the bridge does webhook ingest + kernel
  approvals, the composer does tasks/pride/approvals, web-eye does a local
  browser bridge + vision providers, pride-call does telephony/TTS adapters,
  courier does mail providers, scribe does render providers, atlas does map
  providers, the dashboard calls the actions of other plugins; action node
  names have no dots (AIA validator: `[a-z][a-z0-9_]`).
- Security: fail-closed (`on_failure: fail-closed`), audit in JSONL
  (`data/plugins/<name>/audit.jsonl`), secrets only in the kernel's secrets
  store; allowlists (web-eye domains / GitHub protected paths / messenger
  admins / the composer's frozen tree contract), privacy in code: form
  values, email bodies, document contents and phone numbers never reach
  the audit.
- Observability: event bus `custom.tarelgo.*` (AIA v0.6.0+), logs in the
  event bell.
- HITL: `wait_approval` with `via="whatsapp"|"wechat"|"max"` — the transport
  announces the card itself and resolves the verdict; silence before TTL =
  REJECT. In github-bridge, task-composer, web-eye (submit), pride-call
  (call) and scribe (export) the HITL works the other way around: the
  dangerous operation is saved and **executes by itself** after "approve"
  (execute-on-approve).
- Dependencies: zero for the plugin cores (all HTTP via `ctx.http` with a
  host allowlist); fastapi+uvicorn are needed only by the whatsapp/wechat
  bridges, web-eye (playwright), courier (imaplib inside, fastapi only),
  scribe (weasyprint) and the pride-call TTS bridge (piper) —
  `requirements-bridge.txt` in each folder. github-bridge, task-composer,
  atlas and diagnostics-dashboard need no bridges.
- Tests: `python -m pytest tests/ -q` — fully offline, on a fake kernel
  context (59 adapters + 50 github-bridge + 59 task-composer + 23 web-eye +
  24 pride-call + 27 courier + 25 scribe + 22 atlas + 20 dashboard = 309).

## Typical GitHub loop (hand it to a task, into the Trail)

```
gh_search → gh_read → gh_branch op=create → gh_push (hitl=true)
→ gh_pr op=create → gh_actions op=runs → gh_pr op=merge (hitl=true)
→ gh_pull — the next run sees the new commits via the cursor
```

Repo webhooks knock on the kernel's ingest door; the plugin verifies
`X-Hub-Signature-256`, puts the delivery into the inbox and fires
`custom.tarelgo.github.webhook.*` — a push or a failed CI can start a
Trail, and the HITL verdict can be clicked from any messenger in this
pack: **GitHub asks — MAX/WhatsApp/WeChat confirm.**

## Typical planning loop (a task in plain words → Trail)

```
compose_skills → compose_guide (skill=watch-page-changes)
→ generate_text ({composer_prompt}) → compose_validate
→ wait_approval → compose_submit (gate for side effects)
→ compose_status
```

The skill catalog holds 47 entries in kebab-case (top-10 must-have +
content / forums / monitoring / lead-gen / reports / devops / Solana /
meta), each a prompt contract wired to real kernel and plugin actions.
Your own skills go into `data/plugins/task-composer/skills/<name>/SKILL.md`.

## Typical "act in the outside world" loop (the new six)

```
courier.mail_digest → IF urgent → wait_approval → pride-call.pc_call
atlas.places_nearby → atlas.maps_link → web-eye.we_open (booking, HITL submit)
scribe.doc_fill_template → scribe.doc_generate_pdf → wait_approval → scribe.doc_export
dash_health → IF degraded → dash_overview → notify_admin
```

Providers everywhere switch on a single config key (`we_provider`,
`pc_tel_provider`, `pc_tts_provider`, `mail_provider`, `sc_provider`,
`atlas_provider`): the international ones are the default; the Russian and
Chinese ones are separate adapters pluggable without touching the kernel.

## Installation

1. The plugins already live in `plugins/` of the main repo (or copy the
   folder into `AIA_PLUGINS_DIR`). Plugins page → **Rescan**.
2. Enable the plugin you need (**Enable**) — everything is off by default.
3. Fill in secrets and config on the plugin's page (the tables in each
   plugin's README).
4. For bridges, run the sidecar: `pip install -r requirements-bridge.txt &&
   python main.py serve` (env variables are described in the README and
   docstring; web-eye: + `playwright install chromium`). whatsapp-adapter,
   max-adapter, github-bridge, task-composer, atlas and
   diagnostics-dashboard work without bridges.
5. Run an example Trail from `examples/` — the card arrives in the
   messenger / the patch lands in GitHub / the email becomes a digest /
   the call goes out after approve.

## Pack contents

```
tarelgo-official-plugins/
├── README.md                  ← this file
├── LICENSE                    ← MIT (publishing rules §8 PLUGIN_API)
├── INSTRUCTIONS-GITHUB.md     ← (the single Russian-language file — GitHub publishing how-to)
├── specs/                     ← original specs (whatsapp/wechat — from the customer,
│                                 max, github-bridge — specs from the repo,
│                                 2026-12-six-plugins.md — the new-six spec)
├── whatsapp-adapter/          plugin.yaml · main.py · README · tests/ · examples/ · bridge reqs
├── wechat-adapter/            plugin.yaml · main.py · README · tests/ · examples/ · bridge reqs
├── max-adapter/               plugin.yaml · main.py · README · tests/ · examples/
├── github-bridge/             plugin.yaml · main.py · README · tests/ · examples/
├── task-composer/             plugin.yaml · plugin.py · README · tests/ · examples/
│                              └── skills/ — 47 SKILL.md + catalog README
├── web-eye/                   plugin.yaml · main.py · README · tests/ · examples/ · bridge reqs
├── pride-call/                plugin.yaml · main.py · README · tests/ · examples/ · TTS-bridge reqs
├── courier/                   plugin.yaml · main.py · README · tests/ · examples/ · bridge reqs
├── scribe/                    plugin.yaml · main.py · README · tests/ · examples/ · bridge reqs
├── atlas/                     plugin.yaml · main.py · README · tests/ · examples/
└── diagnostics-dashboard/     plugin.yaml · plugin.py · README · tests/
```

Each folder is ready to live in `plugins/` of the main repo (or to become
a standalone repo `tarelgo-plugin-<name>` — see INSTRUCTIONS-GITHUB.md).

## Status

- Code: adapters + github-bridge v1.0.0; task-composer **v3.0.0**; the new
  six (web-eye, pride-call, courier, scribe, atlas,
  diagnostics-dashboard) v1.0.0 — all on Plugin API 2.x. Offline tests:
  59 + 50 + 59 + 23 + 24 + 27 + 25 + 22 + 20 = **309, all green**.
- The transports' HITL follows the `telegram-approval` reference; the HITL
  of github-bridge, the composer, web-eye, pride-call and scribe is
  execute-on-approve on top of `ctx.approval_request` /
  `ctx.approval_result`.
- Live API calls for each platform are run against test accounts
  (Meta test number, WeChat test account, MAX dev bot, GitHub test repo,
  test Twilio number, Vision/TTS keys) — that's the next step after
  hooking up the secrets.
