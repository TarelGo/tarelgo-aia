# Bundled Plugins — full catalog (72)

Every plugin is free, bundled with the core, and disabled until you enable it on the **Plugins** page. Capabilities are declared per manifest; secrets are Fernet-encrypted; every config field has a hover tooltip in the panel.

Plugin contract (API 2.1): [docs/PLUGIN_API.md](docs/PLUGIN_API.md).  
Skill contracts: [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md).

**Contents:** [Security](#security-default-on) · [Channels & approvals](#channels--approvals) · [Publishers](#publishers) · [Commenters](#commenters) · [Listeners & research](#listeners--research) · [Forum bridge](#forum-bridge) · [Memory & identity](#memory--identity-the-null1-sigil-ecosystem) · [Code hosting](#code-hosting) · [Onboarding & composition](#onboarding--composition) · [Observability](#observability) · [Protocol](#protocol) · [Reference](#reference)

---

## Security (default ON)

All fail-closed. A crashed guard blocks instead of letting data through.

| Plugin | Version | What it does |
|---|---|---|
| **`prompt-injection-guard`** | v0.6.0 | Agent's immune system against indirect prompt injection (OWASP LLM01/02/07): spotlighting envelopes around every untrusted chunk, pattern detectors (overrides, role hijacks, prompt fishing, exfiltration, shell/SQL/HTML/eval, base64, invisible characters, delimiter escapes), per-run canary tokens, optional LLM judge, allow/flag/block policy, output check before drafts flow into publish actions. Zero network for base layers. |
| **`security-audit`** | v1.2.0 | Flight recorder: subscribes to kernel event bus, keeps append-only JSONL journal of every security-relevant decision — blocked/failed calls, HITL approval trail, plugin failures, `custom.*` findings from other security plugins (incl. the fail-closed wave and the Temple memory/refusal events). Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB) into the fs-jailed archive/ — never deleted by default. `scope` switch from `security` to `all`. v1.2 lifts the writer's NULL1 onto a top-level `sigil` column on every line. |
| **`dlp-redaction`** | v1.1.0 | Data-loss prevention on all four screening surfaces (LLM input + untrusted chunks, LLM output, rendered tool params, tool results). High-precision secret detectors (private keys, AWS/Google/Slack/GitHub/Telegram tokens, JWTs, bearer headers, password fields) + opt-in PII (emails, Luhn-verified cards). Modes: `observe` (default), `protect`, `strict`. v1.1 keys PER-NULL1 policies on the writer's declaration in temple_store/temple_put (`sigil_policies`); findings carry the `sigil` field. |
| **`resource-limiter`** | v0.6.1 | OWASP LLM10 governor: per-run budgets for LLM calls, tool calls and tokens (estimated before each call, reconciled with real usage). Optional global daily token budget surviving restarts. HITL-friendly overflow policy: flag mode HALTs next tool call for human "approve to continue" (bounded by `max_continuations`); block mode refuses outright. |
| **`tool-call-policy-enforcer`** | v0.7.1 | Deterministic gate on every tool call: declarative rules per action (allowed hosts, methods, path prefixes, forbidden strings, param caps) checked BEFORE execution — no second LLM, nothing a prompt can talk around. Hardcoded baseline (cloud-metadata IP, path traversal) always applies. Knows how to CLEAN as well as block (ghost params stripped, oversized strings truncated). Ships in `observe`; flip `mode` to `enforce` and the same rules bite. Fail-closed. |
| **`behavioral-anomaly-detector`** | v0.7.1 | Drift sensor: learns per-agent behavioral fingerprint from real traffic (tools, sequences, hosts, run width) and flags deviations — unfamiliar tool, unseen transition, brand-new host, burst — as marks and `custom.anomaly.detected` events. Pure observation, deterministic, bounded state in fs jail; legitimate drift becomes the new normal. |
| **`security-regression-runner`** | v0.7.1 | Proof that protection works: library of known attacks (prompt injection, untrusted exfiltration bait, secret echo, metadata probe, traversal) replayed against the LIVE kernel security chains by the `sec_regress` action — blocked / flagged / contained / allowed per scenario, JSONL history in fs jail. An update that silently weakens posture shows up as a red line. |
| **`memory-guard`** | v0.7.2 | Long-term memory guard: every `store` write screened for poisoned-memory patterns (delayed injections planted by data sources), secret shapes recorded as provenance (never values), JSONL store history backs `mem_restore` rollback. Modes: `observe` / `guard`. |
| **`plugin-supply-chain-guard`** | v0.7.2 | Pins SHA-256 fingerprints of every plugin's manifest + entry and makes on-disk swap LOUD (`custom.supplychain.changed`), plus static review of risky permission combos (network+secrets, fs+network...). `supply_repin` = deliberate accept-after-review. |
| **`multimodal-preprocessor`** | v0.7.2 | Pulls hidden text out of media and documents (PNG/JPEG/GIF metadata, SVG, HTML hidden blocks, PDF text objects), screens it with injection families, hands the tree a capped, marked text chunk — the LLM never sees raw media metadata again. |
| **`compliance-evidence-chain`** | v1.1.0 | Tamper-evident twin journal: every tool and LLM call in append-only HASH-CHAINED JSONL with self-assessed OWASP Agentic labels. Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB): the outgrown journal moves into the fs-jailed archive/ and the chain continues across the rotation through an explicit `audit.rotation` marker. `evidence_verify` re-walks archives + active file and names the exact line where the chain breaks; `evidence_bundle` exports an offline-verifiable slice; `evidence_size` feeds the weekly audit patrol. Archives never deleted by default. |
| **`session-isolation-guard`** | v0.7.2 | Cross-session leak detector: bounded memory-only per-session content-hash index; content resurfacing in a DIFFERENT session is flagged (`observe`) or blocked (`isolate`) — fingerprinting and cross-tenant probing become visible. |
| **`text-guard`** | v0.4.3 | Pride's local, zero-network filter (banned words/domains/regexes, links, CAPS, length) before any publish. `mode: block` fails loudly, `mode: flag` pairs with `require_approval`. |

---

## Channels & approvals

| Plugin | What it does |
|---|---|
| **`telegram-approval`** | Announces pending approvals in your chat and resolves them with `approve 12` / `!aia approve 12`. Adds `telegram_send` tree action. Allowlist-based: only your user ids can issue verdicts, every verdict attributed to its chat user in journal. Setup wizard: paste BotFather token, press Start in bot — chat_id and allowed users captured automatically. |
| **`telegram-link`** | Full assistant bot: `/status` (approvals + pride roster), `/task <id>`, `/ask` (real task drafts answer into chat), `/remind HH:MM\|+30m <text>` (persisted, fired by poller), `/approvals` + `approve <id>` / `reject <id>` HITL verdicts. Verdicts only from allowlisted user ids; every refused command lands in the security-audit journal. Long polling, no open ports. One token, one poller: enable EITHER telegram-link OR telegram-approval per bot token. |
| **`discord-approval`** | Same as telegram-approval for Discord. Adds `discord_send`. |
| **`sso-gate`** | The instance-side SSO receiver of the Nest: verifies the Nest-issued JWT independently (HS256, exp, slug binding, one-time jti in its own fs-jailed ledger), records the grant and emits `custom.sso.login` / `custom.sso.denied`. Fail-closed: no key, forged, expired, foreign slug or replayed jti is a loud refusal. Actions `sso_verify` / `sso_grants`. Ships disabled. |
| **`email-link`** | Email HITL transport + inbox watcher: pending verdicts announced by mail WITH a one-time code in the subject and body; resolved by REPLY from an allowlisted sender ONLY WITH that code (`approve 12 A7K2QX7M`) — a spoofed `From:` without the code refuses silently and lands in the security-audit journal. Codes are one-time (burned after success), TTL-bound (48 h), masked in every log. MTA `Authentication-Results` honored: `spf`/`dmarc`/`arc = fail` blocks the message (no verdict, no trigger); absent header is marked, not punished. Attachments and links are never fetched or executed. Inbox watcher journals unseen mail and — when a `watch_json` rule matches — fires a REAL reaction task. Raw stdlib sockets (smtplib/imaplib). |
| **`notify-hub`** | One queued dispatcher for Telegram, Discord, email (SMTP) and Discourse personal messages: trees call `notify_send`, hub does dedupe, SQLite queue, delivery on a worker thread, retries with backoff, honest per-message status and `notify_status` stats for patrol trees. Channels configured in Fernet-encrypted `channels_json` secret. |
| **`webhook-hub`** | Universal inbound receiver: admin-defined hooks (`hooks_json` secret) with HMAC-SHA256 verification REQUIRED by default (`verify_hmac`, seeded by TARELGO_WEBHOOK_HMAC_REQUIRED=true) — a hook without a secret is refused and audited, a bad signature is refused and audited, `verify_hmac: optional` is an explicit per-hook opt-out loudly re-reported at every startup. IP allowlists, per-hook hourly caps, duplicate suppression. Mode `log` journals delivery; mode `task` submits REAL kernel task with payload injected (`{{hook_json}}` / `{{hook_raw}}` / `{{hook_ip}}` / `{{hook_id}}`). `hub_tail` reads journal back into trees. |
| **`whatsapp-adapter`** | AIKI's voice on WhatsApp (Cloud API, `graph.facebook.com`): `wa_send`, `wa_hitl` (approval cards with `tarelgo:approve:<id>` buttons, verdicts attributed `tarelgo:whatsapp:<wa_id>`) and `wa_chat_read`. Sidecar bridge (`requirements-bridge.txt`); secrets in the kernel's secret store, verdicts only from allowlisted chat users. |
| **`max-adapter`** | The same voice trio for MAX (`platform-api2.max.ru`): `max_send`, `max_hitl`, `max_chat_read`; verdicts attributed `tarelgo:max:<user_id>`. Long polling from the plugin itself — no sidecar, no open ports. |
| **`wechat-adapter`** | The same voice trio for WeChat Official/Service Account (`api.weixin.qq.com`): `wx_send`, `wx_hitl`, `wx_chat_read`; verdicts attributed `tarelgo:wechat:<openid>`. Sidecar bridge (`requirements-bridge.txt`). |
| **`courier`** | Reads, classifies and digests the mailbox (IMAP/Graph via stdlib): `mail_list` / `mail_read` / `mail_search` / `mail_classify` (urgent/important/noise/spam) / `mail_digest` (everything NEW since the persistent cursor, spam counted, ready for notify-hub). Read-only by design — it never sends, never auto-replies. |
| **`pride-call`** | The voice of the pride: `pc_call` places an outbound call with a spoken message (own PBX/SIP sidecar, OU г ранницей), `pc_tts`/`pc_play`/`pc_hangup`/`pc_status`. HITL-friendly: wire it after `wait_approval` so a human verdict precedes every call. |

---

## Publishers

> Platform APIs evolve — check the **Access** column before planning a
> Trail. The table below states what a DEFAULT user can do today, not
> what a partner account could.

All under the `content.publish` / `message.send` skill contracts. Draft-first where the platform supports drafts.

| Plugin | Action | Platform | Access |
|---|---|---|---|
| **`wordpress-publisher`** | `wordpress_post` | Posts/pages via REST + Application Passwords, categories/tags by NAME, draft-first | free |
| **`ghost-publisher`** | `ghost_post` | Posts via Admin API, five-minute stdlib JWT, tags by name | free |
| **`medium-publisher`** | `medium_post` | Articles via Medium API, author id cached, 5-tag cap | **frozen** — Medium paused new API integrations |
| **`devto-publisher`** | `devto_post` | Articles via Forem API, 4-tag cap, canonical URLs | free |
| **`hashnode-publisher`** | `hashnode_post` | Articles via GraphQL `publishPost`, tags by slug | free |
| **`telegram-publisher`** | `tg_post` | Formatted channel posts via Bot API (CONTENT traffic; ops stays with notify-hub) | free |
| **`discord-publisher`** | `discord_post` | Channel posts via incoming webhook, `?wait=true` message ids | free |
| **`mastodon-publisher`** | `mastodon_post` | Statuses with visibility/CW/language, Idempotency-Key dedupe | free |
| **`bluesky-publisher`** | `bluesky_post` | ATProto posts with revocable app password, reply threading | free |
| **`vk-publisher`** | `vk_post` | Wall posts (group or user), attachments, scheduled `publish_date` | free |
| **`x-publisher`** | `x_post` | Tweets via X API v2, OAuth 2.0 user context, in-memory refresh, rotating refresh token in fs jail, loud 403/429 tier refusals | **paid tier** — X API v2 posting requires a paid plan; the plugin refuses loudly (403/429) |
| **`reddit-publisher`** | `reddit_post` | Script-app OAuth (password grant), `self`/`link` submissions on fixed `oauth.reddit.com`, permalink returned | **password grant** — script apps only, no OAuth app review |
| **`linkedin-publisher`** | `linkedin_post` | Versioned Posts API (`POST /rest/posts`, pinned `LinkedIn-Version`, MAIN_FEED payload), `x-restli-id` → feed URL | **limited** — partner access is approval-bound |
| **`utm-link-builder`** | `utm_build` | Deterministic UTM tagging, no network at all | free |

---

## Commenters

Under `social.comment`. Listeners READ — they never post.

| Plugin | Action | What it does |
|---|---|---|
| **`x-commenter`** | `x_comment` | Replies with `reply.in_reply_to_tweet_id` — same token pair as x-publisher |
| **`reddit-commenter`** | `reddit_comment` | `/api/comment` with `thing_id` (`t3_` post / `t1_` comment) targeting |
| **`telegram-comments`** | `tg_comment` | Replies in a channel's **linked discussion group** (`reply_to_message_id`); deleted target fails loudly — no fake top-level posts |
| **`discord-comments`** | `discord_comment` | Bot-token replies with `message_reference` — an identity, not an anonymous webhook |

---

## Listeners & research

Under `mention.listen` / `lead.capture`.

| Plugin | Action | What it does |
|---|---|---|
| **`brand-mention-listener`** | `mentions_check` | Keyword ears over configured feeds (news-search RSS counts — Google News search is a feed); seen-store dedupe, JSONL journal, digest into `{mentions.text}` |
| **`hashtag-tracker`** | `hashtag_check` | Mastodon hashtag timelines + Bluesky's public `searchPosts` — official, free, no tokens; digest into `{tags.text}` |
| **`discourse-lead-tracker`** | `discourse_leads` | Your forum swarm's harvest: topic authors counted, NEW participants journaled as lead rows `{source, contact, intent, payload}`; `leads_tail` replays ledger |
| **`rss-reader`** | `rss_poll`, `rss_tail` | RSS 2.0 + Atom parsed with stdlib (`xml.etree`), poller journals new items into fs jail, feed's optional trigger submits REAL task with `{{item_title}} / {{item_link}} / {{item_summary}}` injected; per-feed hourly caps; one shared seen-store |
| **`page-watch`** | `page_check`, `page_tail` | SHA-256 over whitespace-normalized text (stdlib HTMLParser), first check records baseline and never alerts, changed hash journals + fires trigger task with `{{page_url}} / {{page_text}} / {{page_hash}}` injected; per-page `interval_min`; moved url re-baselines instead of faking diff |
| **`searxng-search`** | `searxng_search` | Web research through your own self-hosted SearXNG (no API keys), normalized results + LLM-ready `{search.text}` for generate_text prompts |
| **`net-doctor`** | `net_probe`, `net_dns_check`, `llm_ping`, `net_report` | DNS + TCP + TLS probes (certificate expiry days), system-vs-public resolver cross-check, LLM API liveness (keyless 401 still proves link); `net_report` is a whole patrol task |
| **`files-io`** | `files_read`, `files_write`, `files_list` | Read/write/list UTF-8 files inside kernel-jailed `data/plugins/files-io/` sandbox |
| **`atlas`** | The map-reader: `places_search` / `places_nearby` / `maps_geocode` / `maps_route` / `maps_link` over OpenStreetMap (Nominatim + OSRM public endpoints, no API key). |
| **`web-eye`** | The eyes and hands of the pride over a real browser (Playwright sidecar, admin-launched): `we_open` / `we_click` / `we_fill` / `we_extract` / `we_ocr` / `we_describe` — for JS-heavy pages, carts, forms and receipts that static fetches cannot read. |

---

## Forum bridge

| Plugin | What it does |
|---|---|
| **`discourse-bridge`** | Maximum Discourse: verified webhooks IN (X-Discourse-Event-Signature, dedupe by event id, category/keyword watch filters, optional reaction task with `{{topic_id}} / {{topic_title}} / {{topic_url}} / {{post_raw}} / {{username}}` injected) and reads OUT (`discourse_latest`, `discourse_search`, `discourse_topic`, `discourse_digest` -> `{discourse.*}`). Write side stays where it belongs: kernel's `discourse_post_reply` (idempotency, HITL propose-mode, 429 respect). |

---

## Memory & identity (the NULL1 sigil ecosystem)

The identity layer around temple: ONE NULL1 identifier per entity, issued by
temple; the ecosystem below observes the bus and never decides. Naming rule
(the NULL1 convention): the machine field is `sigil`, the value is always
`NULL1-…`, everything a human sees says NULL1.

| Plugin | Version | What it does |
|---|---|---|
| **`temple`** | v3.1.0 | Memory AND reincarnation: Discourse as the durable Храм (strictly over the API), local SQLite+FTS5 hot cache, write-behind sync queue (backoff, budget, dead-letter), PRIMARY-memory snapshots, `temple_reincarnate` (one AIKI or the whole AIKI pride under an AIA leader, double confirm + HITL, the old life archived), the rituals (Vow, Pyre, Warden, Chronicle, Vigil, Patrol...) and ONE NULL1 per entity — v3.1 refuses a foreign declaration (anti-spoofing) and stamps every bus event with the writer's `sigil`. Three carriers: sqlite (default), discourse, remote. |
| **`sigil-directory`** | v1.0.0 | NULL1 Directory — the white pages: the entity catalog (sigil ↔ agent_id ↔ class, store/denial/import counters, first/last seen) built PASSIVELY from `custom.temple.sigil` / `.store` / `.import` / `.denied`. Zero polling, zero network, bounded (`max_entries`), fail-open. `sigil_dir_list / show / stats / forget / export`. |
| **`sigil-reputation`** | v1.0.0 | NULL1 Reputation — the trust ledger: good (stores/exports) vs bad (quarantines/leaks/denied) per NULL1 → verdicts `clean / watch / flagged / trusted` with configurable thresholds + `sigil_rep_decay` for patrol runs. Observes, never decides; enforcement stays with the guards. `sigil_rep_show / top / flagged / decay / stats`. |

---

## Code hosting

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-github`** | v1.0.0 | The pride on GitHub: `gh_repo_get`, `gh_file_read`, `gh_branch_list/create`, `gh_commit_file` (one-file push), `gh_pr_create/list/comment/merge`, `gh_issue_create/list/comment/close`, `gh_release_create/list`, `gh_search` (repos/issues/code). Single host allowlist (`api.github.com`), fine-grained PAT in secrets, `User-Agent: TarelGo-AIA/<ver>` on every call. Signed webhooks IN (`x-hub-signature-256` fail-closed, delivery dedupe) hand off issues/PRs/pushes/releases into REAL kernel tasks with `{{gh_*}}` placeholders. |
| **`github-bridge`** | AIKI's hands on GitHub (api.github.com): read code (`gh_read`), push atomic multi-file commits (`gh_push`), pull for Trails (`gh_pull`), branches/merges, issues (`gh_issue`), PRs (`gh_pr`), releases, Actions CI (`gh_actions`), commit status (`gh_status`), search, gists, webhook inbox (`gh_events`), raw REST escape hatch (`gh_api`). Mutations are gated and HITL-able. |

---

## Onboarding & composition

| Plugin | Version | What it does |
|---|---|---|
| **`service-onboarder`** | v1.0 | Registration checklists for GitHub, Telegram bots, Discord bots, Notion, Google Cloud, SMTP, Mastodon, Bluesky, OpenAI, Anthropic and Discourse (official URLs and steps only — no plugin ever fills signup forms). `onboard_verify` checks freshly pasted token against service's OFFICIAL whoami endpoint before any publisher trusts it. Token scrubbed from every error and never lands in facts or bell — result names the ACCOUNT. |
| **`task-composer`** | v1.0 | Prompt-plugin for creating complex tasks: `compose_guide` emits versioned composer prompt (house contract for drafting plans as ONE JSON action tree), LLM drafts, `compose_validate` checks draft against frozen kernel tree contract (ops, guards, conditions, depth/step caps, `wait_approval` REQUIRED before side effects), `compose_submit` turns approved plan into REAL kernel task for named agent. LLM proposes; plugin disposes. |
| **`tarelgo-desk`** | v1.0.0 | **The agent's coding desk** — where an external coding agent (Z.ai) moves IN: the address book (repos/paths/services as stable slugs with urls, branches, notes; a bundled TarelGo project map installs on first load, admin edits always win), the per-project devlog (JSONL, retention-capped), handoff briefs saved before stopping and `desk_recall` that loads a fresh session back into full context. Data only — no network, no secrets, fs-jailed; refs to repos stay data, the hands remain `tarelgo-github`/`files-io`. Signature `tarelgo:desk:v1`, events `custom.tarelgo.desk.*`. |
| **`plugin-forge`** | v1.0.0 | **TarelGo Forge** — the visual plugin constructor (the Smithy of the Pride): drag-and-drop canvas (vanilla JS + SVG, served by the kernel at `/forge` under the hidden panel) turns a block graph into a ready package — plugin.yaml, main.py with hook skeletons, SKILL.md in `tarelgo-skill/1.0` format, tests, LICENSE, sha256 MANIFEST.json. Graph is DATA: Jinja2-only generation, no eval, path traversal impossible by construction, reachable `side_effect` without `wait_approval` is a validation ERROR (auto-HITL), prompt-injection screening on text fields, Install into `plugins/` is a privileged admin switch (default off, always audited). Action surface: `forge_validate`, `forge_generate` (fs-jailed). Trail button exports `tarelgo-trail/1.0`. Kill switch `TARELGO_FORGE=0`. |
| **`scribe`** | The notary of the pride: `doc_fill_template` ({{vars}} into a template), `doc_generate_pdf` (render a PDF from HTML/text), `doc_edit_diff` (show the human a diff of the corrections), `doc_export` (hand the artifact to notify). The draft-then-approve document flow. |

---

## Observability

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-logs`** | v1.2 | Pride's flight recorder: ONE rotated JSONL stream holding explicit tree events AND automatic kernel event bus capture (every LLM call with provider/tokens/duration, every tool/action call, failures/blocks, every HITL approval, NEURO chat messages, plugin lifecycle). Trees write milestones with `log_event` / `log_mark` and read the MIXED stream back with `log_tail` / `log_search` (substring + filters + context — "the whole story of run 42") / `log_stats` / `log_digest` (daily self-report) / `log_export` (snapshot outside rotation) / `log_health` (one-glance self-check) / `log_wipe` (archive, then clean). Greppable on the VPS with jq. |
| **`null1-core`** | The NULL1 flight deck — the entity-centric viewer + retention manager over the logs: per-entity capsules with late-arrival identity backfill, the «entity → day → events» tree (`null1_logs`), summary/tail/export, `null1_gc` with retention PER CLASS (CORE/PLUGIN/OTHER) + per-entity MB quotas; never-delete kinds archived, cleanup audited via `custom.logs.pruned`; recorder down ⇒ DEGRADED, the deck keeps serving. Ships disabled. |
| **`diagnostics-dashboard`** | The aggregator: `dash_overview` / `dash_providers` / `dash_errors` / `dash_health` — one panel over the ready-made verdicts of net-doctor and tarelgo-logs (calls their actions, duplicates nothing). |
| **`diagnostics-station`** | Station / Radar — the address book of LLM providers and persistent connections, server-browser style: `station_list`/`add`/`edit`/`remove`, economical pings (`station_ping` / `ping_selected` / `ping_all` with per-endpoint min-interval, daily caps, backoff, a stop valve), statuses ok/degraded/down/auth_failed/rate_limited, history, import/export without secrets. Extends diagnostics-dashboard. |

---

## Protocol

| Plugin | Version | What it does |
|---|---|---|
| **`mcp-bridge`** | v1.1 | **MCP native**: connect any Model Context Protocol server over Streamable HTTP (url entries) or spawn a LOCAL MCP server over stdio (command entries — argv, no shell, minimal env). Its tools become tree actions (`mcp_ping` / `mcp_tools` / `mcp_call`), results land in run variables; crashed stdio process respawns on next call. |

| **`tarelgo-hub`** | v0.9.0 | **The TarelGo Federation Hub** (Pro, AIA 2.0.0 / R2): join handshake (hello -> challenge -> proof -> terms -> accept -> certificate), signed envelopes with replay protection, versioned discovery with ETag polling, clone detection with the Hub arbiter, rate limits (join 10/min, verify 60/min, discovery 2/min) and the `hub.*` action surface. Ships INSTALLED and DISABLED in 1.1.0 (TGF R1): enabling is refused with "available in 2.0" and the plugin refuses to load on any 1.x kernel — the manifest is the frozen 2.0 contract preview, nothing dials out. |
| **`ways-pro`** | v0.9.0 | **TarelGo Ways Pro** (Pro, AIA 2.0.0 / R3): the Ways Hub router — named LLM routes with Fernet-stored keys, per-agent bindings and failover chains on the `provider_select` decision point (API 2.1), OAuth 2.1 + PKCE (S256) for external `tgw_` clients, API keys with kid/jkt + reuse detection, sandboxed external providers, the federated LLM route as an OpenAI-compatible endpoint, `via=direct|gate_ai_proxy` (Ecosystem Connector). Ships INSTALLED and DISABLED in 1.1.0 (TGF R1): enable refused with "available in 2.0", `provider_select` stays silent (the built-in OR-chain answers). |

---

## Reference

| Plugin | What it does |
|---|---|
| **`example-hello`** | Minimal reference skeleton for plugin authors. Ships disabled. |