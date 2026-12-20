# Note: five plugins in the main repository — what to paste where

> tarelgo:composer:v2 · ready-made lines for the README/PLUGINS.md of the
> tarelgo-aia main repository. All the edits are already in the pack (see
> "Files" at the bottom).

## 1. What changed (amendments accepted)

- **All 5 plugins ship with the main repository** (the `plugins/` folder),
  each with `default_on: false` in its manifest — after Rescan they are
  visible but off; the admin enables the ones they need.
- **task-composer rewritten to v2.0.0 for Plugin API 2.x** (`api: ">=2.0"`)
  + a couple of tarelgo_* variables in the pack's tradition: the `TARELGO`
  hub and `TARELGO_COMPOSER_SIGNATURE = "tarelgo:composer:v2"` — without
  going overboard.
- Inside task-composer — **a library of 47 skills** in SKILL.md format
  (kebab-case): top-10 must-have + content / forums / monitoring /
  lead-gen / reports / devops / Solana / meta.

## 2. Ready-made lines for PLUGINS.md (plugin catalog)

Replace the task-composer line in the **Onboarding & composition** section:

```
**task-composer** | v2.0 | The PROMPT-PLUGIN v2, Plugin API 2.x: fuzzy goal -> skill-aware composer prompt -> ONE JSON action tree -> compose_validate against the frozen kernel contract -> compose_submit with the execute-on-approve gate (a plan with side effects defers to a kernel approval; the tarelgo-composer-hitl thread submits on approve — silence is a REJECT) -> compose_status polls the runs. Ships with a 47-skill SKILL.md catalog (compose_skills feeds it to the LLM; compose_guide with params.skill injects a skill body as the plan template). LLM proposes; plugin disposes.
```

Add a section (for example, after "Forum bridge") — **Official TarelGo
Development pack**:

```
**whatsapp-adapter** | v1.0 | AIKI's voice on WhatsApp Cloud API: wa_send / wa_hitl (HITL cards with tarelgo:approve/reject buttons) / wa_chat_read; bridge with Meta echo verification.
**wechat-adapter** | v1.0 | AIKI's voice on WeChat Official/Service Account: wx_send / wx_hitl / wx_chat_read; bridge with echostr verification.
**max-adapter** | v1.0 | AIKI's voice on MAX Bot API (long polling, no bridge): max_send / max_hitl / max_chat_read.
**github-bridge** | v1.0 | AIKI's hands on GitHub REST API: 19 gh_* actions (read/write/push/pull, branch/merge/commits, issue/label/pr/release, actions/status/search/gists/events/api), inbound webhooks on the ingest door (X-Hub-Signature-256, fail-closed), dangerous operations are execute-on-approve.
```

## 3. Line for the main repo's README.md (Plugins section)

Instead of "Fifty-one bundled plugins ship in `plugins/`" (or next to it):

```
Fifty-one bundled plugins plus the official TarelGo Development pack
(all connectors are free-tier) ship in `plugins/`,
all OFF by default (default_on: false) — enable what you need on the
Plugins page: three HITL-voice adapters (WhatsApp, WeChat, MAX),
github-bridge (AIKI's hands on GitHub) and task-composer v2 (fuzzy goal ->
validated Trail, with a 47-skill SKILL.md catalog).
```

## 4. Short plugin descriptions (anywhere — the pack's doc/page/readme)

- **whatsapp-adapter** (P0, voice) — HITL cards and AIKI messages in the
  WhatsApp Cloud API: `wa_send`, `wa_hitl`, `wa_chat_read`. Verdicts are
  attributed as `tarelgo:whatsapp:<wa_id>`.
- **wechat-adapter** (P1, voice) — the same for WeChat: `wx_send`,
  `wx_hitl`, `wx_chat_read` (`tarelgo:wechat:<openid>`).
- **max-adapter** (P1, voice) — the same for the MAX Bot API, long polling,
  no bridge needed: `max_send`, `max_hitl`, `max_chat_read`.
- **github-bridge** (P1, hands) — AIKI works with repos through the GitHub
  REST API: code reading, atomic pushes, PRs, issues, CI, releases, search,
  webhooks (19 `gh_*`); anything dangerous goes through HITL
  execute-on-approve.
- **task-composer v2** (planning, the flagship plugin) — "turn a task
  described in words into a Trail": prompt contract → validation against
  the frozen kernel contract → the execute-on-approve gate → a real kernel
  task. Inside — a catalog of 47 SKILL.md skills (admin skills are added
  to the fs jail without a restart).

## 5. Where to point to the skill catalog

- The task-composer README already references `skills/README.md` (a catalog
  with categories and instructions on "how to add your own skill").
- If the main repo has a "skills" doc — one line:
  `Skill library ships inside plugins/task-composer/skills/ (47 kebab-case
  SKILL.md contracts; admin skills go to data/plugins/task-composer/skills/
  and win over bundled on name collision).`

## 6. Files (what lives where in the pack)

```
tarelgo-official-plugins/
├── README.md                ← rewritten: 5 plugins, "ship with the main repo, OFF by default"
├── whatsapp-adapter/ wechat-adapter/ max-adapter/   ← unchanged, default_on: false was already there
├── github-bridge/           ← unchanged (default_on: false was already there)
├── task-composer/           ← REWRITTEN: v2.0.0, api >=2.0
│   ├── plugin.yaml          ← events (custom.tarelgo.composer.*), approvals, config with tips
│   ├── plugin.py            ← TARELGO hub + skill catalog + gate + tarelgo-composer-hitl thread
│   ├── skills/              ← 47 × <name>/SKILL.md + README (catalog)
│   ├── examples/compose.trail.json
│   ├── tests/               ← 38 offline tests (pytest, all green)
│   └── README.md            ← v2 overview, chat loop, gate, What changed v1 → v2
└── specs/                   ← specs unchanged
```

Tests: `cd task-composer && python -m pytest tests/ -q` → 38 passed.
Archive for transfer: `download/tarelgo-official-plugins.zip`.

---

# Appendix 2026-12-17: the new six (web-eye, pride-call, courier, scribe, atlas, diagnostics-dashboard)

> The spec — `specs/2026-12-six-plugins.md`. All six are Plugin API 2.x,
> `default_on: false`, `on_failure: fail-closed`, offline tests green.
> Providers switch on a single config key: the international ones are the
> default; the Russian and Chinese ones are adapters that need no kernel
> changes.

## 7. Ready-made lines for PLUGINS.md (Official TarelGo Development pack, continued)

```
**web-eye** | v1.0 | The eyes and hands of the pride: 6 we_* actions (open/click/fill/extract/ocr/describe) via a local Playwright bridge + vision providers (bridge-tesseract, Google Vision, Yandex Vision, Baidu OCR). Fail-closed domain allowlist (empty = everything denied), HITL before form-submit (execute-on-approve), form values and page bodies never reach the audit.
**pride-call** | v1.0 | The voice of the pride: pc_call/pc_tts/pc_play/pc_hangup/pc_status; telephony twilio (TwiML), voximplant, zadarma (RFC signature), sip-webhook; TTS piper-bridge/ElevenLabs/OpenAI/Yandex SpeechKit. A call = HITL by default + a daily fuse; numbers are masked in the audit (+79•••4567).
**courier** | v1.0 | The postal pigeon: mail_list/read/search/classify/digest; providers Gmail API, MS Graph and a local IMAP bridge (stdlib imaplib — Yandex/Mail.ru/QQ/NetEase/corporate). The urgent/important/noise/spam classifier (heuristics + NEURO through the kernel), a digest with a persistent cursor; READ-ONLY, email bodies never reach the audit.
**scribe** | v1.0 | The notary: doc_generate_pdf (WeasyPrint bridge / Google Docs / MS Graph), doc_fill_template and doc_edit_diff (stdlib, offline; unfilled {{var}} are preserved for legal drafts), doc_export with an HITL gate. Artifacts in an fs-jail, document contents never reach the audit.
**atlas** | v1.0 | The mapreader: places_search/nearby, maps_geocode/route/link; providers OSM (Nominatim+Overpass+OSRM, no keys), Google, Mapbox, Yandex, 2GIS, Amap. A TTL cache and a sliding rate limiter in code; deep links offline; atlas finds — web-eye does the booking with its own HITL.
**diagnostics-dashboard** | v1.0 | The aggregator: dash_overview/providers/errors/health on top of net-doctor and tarelgo-logs via ctx.action_call. Fail-degraded: an unavailable dependency = partial + warnings, not a crash; a 30 s cache; auto_enable_dependencies off by default; every call goes into the security audit. Stdlib only, no network of its own.
```

## 8. Line for the main repo's README.md

```
Fifty-one bundled plugins plus the official TarelGo Development pack
(eleven plugins: 3 messenger adapters, GitHub bridge, task composer,
web-eye, pride-call, courier, scribe, atlas, diagnostics-dashboard)
ship in `plugins/`,
```

## 9. Files of the six

```
tarelgo-official-plugins/
├── web-eye/          plugin.yaml · main.py (bridge serve) · requirements-bridge.txt · tests/ (23) · examples/
├── pride-call/       plugin.yaml · main.py (TTS bridge serve-tts) · requirements-bridge.txt · tests/ (24) · examples/
├── courier/          plugin.yaml · main.py (IMAP bridge serve) · requirements-bridge.txt · tests/ (27) · examples/
├── scribe/           plugin.yaml · main.py (WeasyPrint bridge serve) · requirements-bridge.txt · tests/ (25) · examples/
├── atlas/            plugin.yaml · main.py (no bridge) · tests/ (22) · examples/
├── diagnostics-dashboard/  plugin.yaml · plugin.py (no network) · tests/ (20)
└── specs/2026-12-six-plugins.md
```

Tests of the six: `for p in web-eye pride-call courier scribe atlas
diagnostics-dashboard; do (cd $p && python -m pytest tests/ -q); done`
→ 23 + 24 + 27 + 25 + 22 + 20 = 141 passed. The whole pack: 309 passed.
