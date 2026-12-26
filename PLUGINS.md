# Bundled Plugins — full catalog (91)

Every plugin is free, bundled with the core, and disabled until you enable it on the **Plugins** page. Capabilities are declared per manifest; secrets are Fernet-encrypted; every config field has a hover tooltip in the panel.

Plugin contract (API 2.1): [docs/PLUGIN_API.md](docs/PLUGIN_API.md).  
Skill contracts: [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md).

**Contents:** [Security](#security-default-on) · [Channels & approvals](#channels--approvals) · [Cross-publishing & feedback](#cross-publishing--feedback) · [Publishers](#publishers) · [Commenters](#commenters) · [Listeners & research](#listeners--research) · [Forum bridge](#forum-bridge) · [Memory & identity](#memory--identity-the-null1-sigil-ecosystem) · [Code hosting](#code-hosting) · [Credentials & quality](#credentials--quality) · [Integrations](#integrations-cross-system) · [Onboarding & composition](#onboarding--composition) · [Observability](#observability) · [Protocol](#protocol) · [Reference](#reference)

---

## Security (default ON)

All fail-closed. A crashed guard blocks instead of letting data through.

| Plugin | Version | What it does |
|---|---|---|
| **`prompt-injection-guard`** | v1.0.1 | Agent's immune system against indirect prompt injection (OWASP LLM01/02/07): spotlighting envelopes around every untrusted chunk, pattern detectors (overrides, role hijacks, prompt fishing, exfiltration, shell/SQL/HTML/eval, base64, invisible characters, delimiter escapes), per-run canary tokens, optional LLM judge, allow/flag/block policy, output check before drafts flow into publish actions. Zero network for base layers. |
| **`security-audit`** | v1.2.2 | Flight recorder: subscribes to kernel event bus, keeps append-only JSONL journal of every security-relevant decision — blocked/failed calls, HITL approval trail, plugin failures, `custom.*` findings from other security plugins (incl. the fail-closed wave, the Temple memory/refusal events, since v1.2.1 the log-cleanup notices `custom.logs.pruned`, since v1.3 the sandbox / budget / federation families and — v1.3.1 — the NULL1 Nexus registry family `custom.nexus.*`: every movement of the PRIMARY NULL1 records with the writer's sigil). Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB) into the fs-jailed archive/ — never deleted by default. `scope` switch from `security` to `all`. v1.2 lifts the writer's NULL1 onto a top-level `sigil` column on every line. |
| **`dlp-redaction`** | v1.1.1 | Data-loss prevention on all four screening surfaces (LLM input + untrusted chunks, LLM output, rendered tool params, tool results). High-precision secret detectors (private keys, AWS/Google/Slack/GitHub/Telegram tokens, JWTs, bearer headers, password fields) + opt-in PII (emails, Luhn-verified cards). Modes: `observe` (default), `protect`, `strict`. v1.1 keys PER-NULL1 policies on the writer's declaration in temple_store/temple_put (`sigil_policies`); findings carry the `sigil` field. |
| **`resource-limiter`** | v1.1.1 | OWASP LLM10 governor: per-run budgets for LLM calls, tool calls and tokens (estimated before each call, reconciled with real usage). Optional global daily token budget surviving restarts. HITL-friendly overflow policy: flag mode HALTs next tool call for human "approve to continue" (bounded by `max_continuations`); block mode refuses outright. |
| **`tool-call-policy-enforcer`** | v1.0.1 | Deterministic gate on every tool call: declarative rules per action (allowed hosts, methods, path prefixes, forbidden strings, param caps) checked BEFORE execution — no second LLM, nothing a prompt can talk around. Hardcoded baseline (cloud-metadata IP, path traversal) always applies. Knows how to CLEAN as well as block (ghost params stripped, oversized strings truncated). Ships in `observe`; flip `mode` to `enforce` and the same rules bite. Fail-closed. |
| **`behavioral-anomaly-detector`** | v1.0.1 | Drift sensor: learns per-agent behavioral fingerprint from real traffic (tools, sequences, hosts, run width) and flags deviations — unfamiliar tool, unseen transition, brand-new host, burst — as marks and `custom.anomaly.detected` events. Pure observation, deterministic, bounded state in fs jail; legitimate drift becomes the new normal. |
| **`security-regression-runner`** | v1.0.1 | Proof that protection works: library of known attacks (prompt injection, untrusted exfiltration bait, secret echo, metadata probe, traversal) replayed against the LIVE kernel security chains by the `sec_regress` action — blocked / flagged / contained / allowed per scenario, JSONL history in fs jail. An update that silently weakens posture shows up as a red line. |
| **`memory-guard`** | v1.0.1 | Long-term memory guard: every `store` write screened for poisoned-memory patterns (delayed injections planted by data sources), secret shapes recorded as provenance (never values), JSONL store history backs `mem_restore` rollback. Modes: `observe` / `guard`. |
| **`plugin-supply-chain-guard`** | v1.0.1 | Pins SHA-256 fingerprints of every plugin's manifest + entry and makes on-disk swap LOUD (`custom.supplychain.changed`), plus static review of risky permission combos (network+secrets, fs+network...). `supply_repin` = deliberate accept-after-review. |
| **`multimodal-preprocessor`** | v1.0.1 | Pulls hidden text out of media and documents (PNG/JPEG/GIF metadata, SVG, HTML hidden blocks, PDF text objects), screens it with injection families, hands the tree a capped, marked text chunk — the LLM never sees raw media metadata again. |
| **`compliance-evidence-chain`** | v1.1.1 | Tamper-evident twin journal: every tool and LLM call in append-only HASH-CHAINED JSONL with self-assessed OWASP Agentic labels. Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB): the outgrown journal moves into the fs-jailed archive/ and the chain continues across the rotation through an explicit `audit.rotation` marker. `evidence_verify` re-walks archives + active file and names the exact line where the chain breaks; `evidence_bundle` exports an offline-verifiable slice; `evidence_size` feeds the weekly audit patrol. Archives never deleted by default. |
| **`session-isolation-guard`** | v1.0.1 | Cross-session leak detector: bounded memory-only per-session content-hash index; content resurfacing in a DIFFERENT session is flagged (`observe`) or blocked (`isolate`) — fingerprinting and cross-tenant probing become visible. |
| **`text-guard`** | v1.0.1 | Pride's local, zero-network filter (banned words/domains/regexes, links, CAPS, length) before any publish. `mode: block` fails loudly, `mode: flag` pairs with `require_approval`. |

---

## Channels & approvals

| Plugin | What it does |
|---|---|
| **`telegram-approval`** | Announces pending approvals in your chat and resolves them with `approve 12` / `!aia approve 12`. Adds `telegram_send` tree action. Allowlist-based: only your user ids can issue verdicts, every verdict attributed to its chat user in journal. Setup wizard: paste BotFather token, press Start in bot — chat_id and allowed users captured automatically. |
| **`telegram-link`** | Full assistant bot: `/status` (approvals + pride roster), `/task <id>`, `/ask` (real task drafts answer into chat), `/remind HH:MM\|+30m <text>` (persisted, fired by poller), `/approvals` + `approve <id>` / `reject <id>` HITL verdicts. Verdicts only from allowlisted user ids; every refused command lands in the security-audit journal. Long polling, no open ports. One token, one poller: enable EITHER telegram-link OR telegram-approval per bot token. |
| **`channel-relay`** | v1.0.0 | The cargo deck: channel-to-channel retranslator — watches Telegram or MAX channels (public via the t.me/s preview, bot-admin via channel_post with real media file_ids, MAX via the Bot API history) and relays every new post into YOUR channel on the other network, videos and photos included (`copyMessage` server-side on Telegram; the size-capped download + MAX two-step upload for the cross-network route). Template captions drive the automatic background conveyor; `relay_scan -> generate_text -> relay_repost (caption={llm_output})` is the curated LLM pipeline. Dedup by (channel, post id), per-source + fleet-wide daily caps, media host-allowlisted to Telegram CDN suffixes, 12 h media retention, JSONL journal. Ships with the conveyor OFF. |
| **`discord-approval`** | Same as telegram-approval for Discord. Adds `discord_send`. |
| **`email-link`** | Email HITL transport + inbox watcher: pending verdicts announced by mail WITH a one-time code in the subject and body; resolved by REPLY from an allowlisted sender ONLY WITH that code (`approve 12 A7K2QX7M`) — a spoofed `From:` without the code refuses silently and lands in the security-audit journal. Codes are one-time (burned after success), TTL-bound (48 h), masked in every log. MTA `Authentication-Results` honored: `spf`/`dmarc`/`arc = fail` blocks the message (no verdict, no trigger); absent header is marked, not punished. Attachments and links are never fetched or executed. Inbox watcher journals unseen mail and — when a `watch_json` rule matches — fires a REAL reaction task. Raw stdlib sockets (smtplib/imaplib). |
| **`notify-hub`** | One queued dispatcher for Telegram, Discord, email (SMTP) and Discourse personal messages: trees call `notify_send`, hub does dedupe, SQLite queue, delivery on a worker thread, retries with backoff, honest per-message status and `notify_status` stats for patrol trees. Channels configured in Fernet-encrypted `channels_json` secret. |
| **`webhook-hub`** | Universal inbound receiver: admin-defined hooks (`hooks_json` secret) with HMAC-SHA256 verification REQUIRED by default (`verify_hmac`, seeded by TARELGO_WEBHOOK_HMAC_REQUIRED=true) — a hook without a secret is refused and audited, a bad signature is refused and audited, `verify_hmac: optional` is an explicit per-hook opt-out loudly re-reported at every startup. IP allowlists, per-hook hourly caps, duplicate suppression. Mode `log` journals delivery; mode `task` submits REAL kernel task with payload injected (`{{hook_json}}` / `{{hook_raw}}` / `{{hook_ip}}` / `{{hook_id}}`). `hub_tail` reads journal back into trees. |
| **`whatsapp-adapter`** | AIKI's voice on WhatsApp (Cloud API, `graph.facebook.com`): `wa_send`, `wa_hitl` (approval cards with `tarelgo:approve:<id>` buttons, verdicts attributed `tarelgo:whatsapp:<wa_id>`) and `wa_chat_read`. Sidecar bridge (`requirements-bridge.txt`); secrets in the kernel's secret store, verdicts only from allowlisted chat users. |
| **`max-adapter`** | The same voice trio for MAX (`platform-api2.max.ru`): `max_send`, `max_hitl`, `max_chat_read`; verdicts attributed `tarelgo:max:<user_id>`. Long polling from the plugin itself — no sidecar, no open ports. |
| **`wechat-adapter`** | The same voice trio for WeChat Official/Service Account (`api.weixin.qq.com`): `wx_send`, `wx_hitl`, `wx_chat_read`; verdicts attributed `tarelgo:wechat:<openid>`. Sidecar bridge (`requirements-bridge.txt`). |
| **`courier`** | Reads, classifies and digests the mailbox (IMAP/Graph via stdlib): `mail_list` / `mail_read` / `mail_search` / `mail_classify` (urgent/important/noise/spam) / `mail_digest` (everything NEW since the persistent cursor, spam counted, ready for notify-hub). Read-only by design — it never sends, never auto-replies. |
| **`pride-call`** | The voice of the pride: `pc_call` places an outbound call with a spoken message (own PBX/SIP sidecar, the OU abroad), `pc_tts`/`pc_play`/`pc_hangup`/`pc_status`. HITL-friendly: wire it after `wait_approval` so a human verdict precedes every call. |
| **`slack-adapter`** | The same voice trio for **Slack** — self-hosted teams' HITL channel: `slack_send`, `slack_hitl` (Block Kit Approve/Reject cards; the click resolves the card via `chat.update`) and `slack_chat_read`. Verdicts attributed `tarelgo:slack:<user_id>`, honored ONLY from the HITL channel and ONLY from the admin member allowlist (empty = nobody, fail-closed). Two modes: **socket** (Socket Mode via `slack_sdk`, long-lived websocket, zero open ports) and **webhook** (localhost-only interactive receiver fronted by nginx; every click verified against the Slack signing secret — missing secret → 401, wrong signature → 401 + audit, replayed timestamp → 403). A `chat.update` timeout can NEVER lose a verdict: the verdict row is fixed in state first, the stale card is refreshed on the next poll. Secrets (bot token, app token, signing secret) in the Fernet store, masked in every log. |
| **`mobile-bridge`** | The schema-driven UI bridge for **TarelGo Mobile** (the native Flutter app): ships `catalog.json` — the curated UI catalogue (5 groups: Approvals / Diagnostics / Memory / Trails / Logs, 22 user-facing actions with form schemas and user-friendly tooltips) that the phone renders dynamically, so a new plugin lands on the mobile WITHOUT an app-store update. Read-only actions `mobile_catalog` / `mobile_hitl_queue` / `mobile_summary` feed the phone screens (approval cards with clipped prompts and ages, pride roster, catalogue health). ONE command door over the kernel's token-gated `/ingest/mobile-bridge`: `hitl_resolve` (Approve/Reject attributed `mobile:<device>`) and `run_action` (launches a REAL kernel task, allowlisted TWICE — the action must be in the catalogue and the agent in the admin allowlist). Second factor required: the kernel bearer key alone refuses everything until the admin sets the `mobile_device_token` secret — a leaked webhook URL can never move a human decision. Fail-closed, stdlib only, no network of its own. |

---

## Cross-publishing & feedback

Opt-in composers over the publisher fleet. No new transports — broadcast formats and calls the SAME publisher actions, feedback-loop only READS metrics back.

| Plugin | Actions | What it does |
|---|---|---|
| **`broadcast`** | `broadcast_plan`, `broadcast_send`, `broadcast_status` | One draft → every publisher: `broadcast_plan` builds a per-platform draft map (280-char X cut, tags for Dev.to/Hashnode, CW for Mastodon, markdown for Telegram/Discord) shown to the leader BEFORE anything ships; ONE HITL verdict approves the whole plan (`require_approval` defaults to 1, fail-closed); partial refusions become `skip_platforms`. Per-platform run_id ledger makes retries idempotent — a mid-send crash never double-posts the second platform. Platform map is admin-overridable via `platforms_json`; unknown actions are validated by the kernel at submit. Guards compose BEFORE the plan: run `text_guard` / DLP as their own tree nodes upstream — the composer never bypasses them. |
| **`feedback-loop`** | `utm_make`, `click_stats`, `platform_stats`, `feedback_digest` | Close the loop "published → what happened": Level 1 — short links via your own machine (`GET /r/<slug>` behind nginx, localhost-only redirector, no new open ports), per-slug hourly caps, optional HMAC on links, click stats back into tree variables; Level 2 — read-only platform stats (Mastodon favourites/reblogs, Dev.to page views, Discord reactions, Telegram channel views through the Bot API), all hosts hard-allowlisted (`api.telegram.org`, `dev.to`, `discord.com` + admin-configured Mastodon base). `feedback_digest` glues publication → clicks → replies into one `{feedback.text}` block for NEURO and leader reports; a dead metric source is marked DOWN in the digest — it never crashes the patrol (diagnostics-station pattern). |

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
| **`temple`** | v3.2.1 | Memory AND reincarnation: Discourse as the durable Temple (strictly over the API), local SQLite+FTS5 hot cache, write-behind sync queue (backoff, budget, dead-letter), PRIMARY-memory snapshots, `temple_reincarnate` (one AIKI or the whole AIKI pride under an AIA leader, double confirm + HITL, the old life archived), the rituals (Vow, Pyre, Warden, Chronicle, Vigil, Patrol...) and ONE NULL1 per entity — v3.1 refuses a foreign declaration (anti-spoofing) and stamps every bus event with the writer's `sigil`. Three carriers: sqlite (default), discourse, remote. v3.2 adds `issuer_mode: remote` — the ONE NULL1 registry is the Temple Issuer service; the local table becomes a disposable cache, offline issuance fails closed. |
| **`sso-gate`** | v1.0.1 | The instance-side receiver of the Nest single sign-on: the Nest JWT (HS256, 60 s, one-time jti) arrives through the kernel ingest door, gets re-verified independently (key from the provisioning env, exp, slug binding, jti ledger), the grant lands in a bounded fs-jailed ledger and on the bus (`custom.sso.login/denied`). Fail-closed; `sso_verify`/`sso_grants` actions; zero network. |
| **`sigil-directory`** | v1.0.1 | NULL1 Directory — the white pages: the entity catalog (sigil ↔ agent_id ↔ class, store/denial/import counters, first/last seen) built PASSIVELY from `custom.temple.sigil` / `.store` / `.import` / `.denied`. Zero polling, zero network, bounded (`max_entries`), fail-open. `sigil_dir_list / show / stats / forget / export`. |
| **`sigil-reputation`** | v1.0.1 | NULL1 Reputation — the trust ledger: good (stores/exports) vs bad (quarantines/leaks/denied) per NULL1 → verdicts `clean / watch / flagged / trusted` with configurable thresholds + `sigil_rep_decay` for patrol runs. Observes, never decides; enforcement stays with the guards. `sigil_rep_show / top / flagged / decay / stats`. |
| **`null1-nexus`** | v1.0.1 | NULL1 Nexus — the REGISTRY OF PRIMARY NULL1 RECORDS (the "starting zero"): for every NULL1 one primary record — the starting prompt an entity can ALWAYS return to (system failure, data destruction, conscious reboot; temple restores the memory, the Nexus restores the starting setting). Required category directory, tags, versions, soft delete, the operation journal (sigil → operation → time), offline sigil validation + anti-spoofing (a foreign NULL1 declaration is refused and scored), the custom.temple.sigil event family published for sigil-directory / sigil-reputation, identity sync from the bus. Intake BY INVITATION: NXS claim codes through the kernel ingest door, the claim code becomes the ACCESS code; QR (local svg/png, vendored segno — zero deps) sews the NULL1-code (NXS-/NXA- — deliberately outside the NULL1- prefix); `nexus_access` opens the primary entity by the scanned code (fails counted, lock at 25); `nexus_reincarnate` is THE return point; `nexus_insert` (wait_approval FIRST) hands the prompt for the system-prompt slot; $NULL1 tier ladder 10/100/1000 gates SHARED records; snapshot export/import for recovery; secret/injection door screening. 18 actions, one bounded SQLite deck, fail-open, ships disabled. |

---

## Code hosting

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-github`** | v1.0.2 | The pride on GitHub: `gh_repo_get`, `gh_file_read`, `gh_branch_list/create`, `gh_commit_file` (one-file push), `gh_pr_create/list/comment/merge`, `gh_issue_create/list/comment/close`, `gh_release_create/list`, `gh_code_search` (repos/issues/code — renamed from `gh_search` in v1.0.1: github-bridge owns `gh_search`, the kernel refuses the second registration). Single host allowlist (`api.github.com`), fine-grained PAT in the `github_bridge_token` secret, `User-Agent: TarelGo-AIA/<ver>` on every call. Signed webhooks IN (`x-hub-signature-256` fail-closed, delivery dedupe) hand off issues/PRs/pushes/releases into REAL kernel tasks with `{{gh_*}}` placeholders. |
| **`github-bridge`** | AIKI's hands on GitHub (api.github.com): read code (`gh_read`), push atomic multi-file commits (`gh_push`), pull for Trails (`gh_pull`), branches/merges, issues (`gh_issue`), PRs (`gh_pr`), releases, Actions CI (`gh_actions`), commit status (`gh_status`), search, gists, webhook inbox (`gh_events`), raw REST escape hatch (`gh_api`). Mutations are gated and HITL-able. Fine-grained PAT in the `github_bridge_token` secret (namespaced in v1.0.2 — before: `github_token`). |

---

## Credentials & quality

The token lifecycle and the eval harness — both opt-in, both fs-jailed.

| Plugin | Version | What it does |
|---|---|---|
| **`oauth-token-manager`** | v1.0.1 | The pride's token housekeeper: `oauth_register` (endpoints, scopes, credentials per client), `oauth_refresh` (smart refresh with exponential backoff and an error-code dictionary), `oauth_status` (lifetime, 401 counters, masked hints), `oauth_revoke`. The `after_tool_call` hook watches publisher failures: a 401 triggers ONE debounced transparent refresh (default 60 s between attempts) and the action detail tells the tree to retry the node — publishers stop rolling their own refresh logic. Grants: authorization_code (+PKCE), client_credentials, password (legacy only). Reuse detection: refreshing a revoked token revokes the WHOLE token family (`custom.oauth.family_revoked`). Transport is stdlib urllib — https-only, redirects refused, private/loopback endpoints refused by default (LAN Keycloak needs the explicit `allow_private_addrs=1`). Token values never leave the encrypted store and never land in logs; the Journal keeps references (`api_key_ref`), never secrets. |
| **`eval-runner`** | v1.0.1 | **Trial** — the eval harness (ships disabled, fs-only jail, API >=2.1): golden cases (input + judge) run through the REAL kernel trail runner — same path as production, no imitation. Five judges: exact / contains / regex / json_schema deterministic by default, `llm_judge` (pinned model, median of up to 3 retries for borderline scores) where nothing else works. Every run snapshots its config (provider chain, prompt hash, temperature=0, judge model, git sha) — `eval_compare` builds the flip table and LABELS honestly: `config_changed` is not called a regression. Fail-closed: case inputs and rubrics pass the prompt-injection gate (poisoned input → ERROR, nothing executes), `side_effect` cases refuse to run live until dry-run is explicitly enabled, and even in dry-run a strict action allowlist (generate_text/store/notify_admin) blocks every foreign action. A separate daily eval budget (tokens + RUB) keeps evals from burning the working agents' budgets; exhausted → cancelled, never hung. Cases time out (60 s default) → ERROR, run continues. Reports in MD + JSON; every run lands in the audit journal. |

---

## Integrations (cross-system)

The user-ordered integrations waves: multi-provider hardened REST bridges
for the categories the public pack did not cover yet — ten CRMs,
calendars & tasks, chat & mail, cloud storage, meetings, the three
collaboration boards, analytics & reporting, backup targets, OIDC
authentication, payments (global + RU + India + China), service desks,
work trackers, e-signatures, ERP/accounting (1C, Tally) and the Chinese
corporate suites (WeCom, DingTalk, Feishu). One plugin per CATEGORY instead of twenty
near-identical plugins: every provider is an adapter row (auth style,
base URL, mapped endpoints) behind one security posture — https only,
Fernet-stored secrets, capped bodies, refusals audited as
`custom.<category>.refused`. Consolidation with what already shipped:
Slack lives in `slack-adapter` (transport + posting + HITL), tokens are
kept fresh by `oauth-token-manager`, generic webhooks stay in
`webhook-hub`, GitHub in `github-bridge`/`tarelgo-github`, Discourse in
`discourse-bridge`, SSO in `sso-gate`, and every Telegram/Discord/X/Reddit/
Medium/Dev.to/Hashnode/Ghost/WordPress/VK/LinkedIn/Mastodon/Bluesky
publisher keeps its dedicated plugin.

| Plugin | Version | What it does |
|---|---|---|
| **`crm-connect`** | v1.1.0 | TWELVE CRMs behind one REST bridge: Salesforce, HubSpot, Dynamics 365, Zoho, Odoo (JSON-RPC), Pipedrive, SugarCRM, NetSuite (OAuth 1.0a TBA, HMAC-SHA256), Freshsales, Insightly (basic), Битрикс24 (inbound webhook, POST-only) and AmoCRM (Bearer, API v4 array payloads). `crm_providers` / `crm_test` / `crm_call` (any documented endpoint) / `crm_create_record` (pre-mapped, returns the new record id) / `crm_search` (pre-mapped per CRM, OData escaping on Dynamics, SOQL passthrough on Salesforce). Instance URLs come only from the admin-set secrets and are https-validated. |
| **`calendar-connect`** | v1.0.0 | Google Calendar (v3), Outlook (Graph calendarview/events) and Todoist (REST v2): `cal_list_events` (the next N days, first five titles in the detail), `cal_create_event` (attendee validation, timezone support, the link lands in `calendar.link`), `cal_add_task` (Todoist natural-language `due_string` or fixed `due_date`). |
| **`chat-connect`** | v1.0.0 | Microsoft Teams (channel messages via Graph) + Gmail (`messages.send` with a stdlib MIME envelope, recipients validated, header-injection safe). Slack is intentionally not here — `slack-adapter` owns it (kernel contract `message.send`/`hitl.request`/`chat.read`). |
| **`storage-connect`** | v1.0.0 | Google Drive, Dropbox (RPC + content hosts, `Dropbox-API-Arg` capped) and OneDrive behind one text/JSON bridge: `store_list`, `store_put_text` (100 KB outbound cap, config-clamped), `store_get_text` (the kernel's 20 KB answer cap). Reports and snapshots, not movies. |
| **`meetings-connect`** | v1.0.0 | Zoom (S2S OAuth token), Google Meet (Calendar event with `conferenceData createRequest`) and Teams (`onlineMeetings`): `meet_create` puts the join URL into `vars["meetings"]["join_url"]` for every provider (join_url / hangoutLink / joinWebUrl). |
| **`collab-connect`** | v1.0.0 | Trello (key+token query auth — the vendor-documented server-script flow, request URLs never echoed), Notion (Bearer + `Notion-Version`) and Miro: `collab_create_item` (card / page with optional paragraph child / sticky with clamped position), `collab_search`, and the generic `collab_call`. |
| **`analytics-connect`** | v1.0.0 | Google Analytics 4 (Data API `runReport`, date ranges ≤ 730 days), Microsoft Power BI (`executeQueries`, DAX) and Tableau (PAT sign-in on your https-validated server): `an_report` (pre-mapped per provider) + `an_call` (generic). Answer shaping is exception-safe; PAT never echoed. |
| **`backup-connect`** | v1.0.0 | S3-compatible backup targets — Amazon S3, Backblaze B2, Wasabi, custom endpoints (MinIO, R2, gateways) — with **AWS Signature v4 on the standard library** (pinned to the published AWS test vector): `bk_put` (auto-dated `backups/YYYY-MM-DD/…` keys, payload cap), `bk_list` (entity-hardened XML), `bk_get`, `bk_test`. NO delete action by design — a backup bridge must not be able to destroy backups. |
| **`auth-connect`** | v1.0.0 | Sign in with Google / Apple ID: OIDC ID tokens verified LOCALLY — RS256 (RSA, PKCS#1 v1.5) on the standard library, keys from the vendor JWKS, alg pinned (HS256/none refused), `iss`/`exp` checks and **aud enforced against your client id / Services ID** (refuses while unset). `auth_decode_claims` is the explicitly-labeled UNSAFE debug path. No secrets at all. |
| **`payments-connect`** | v1.0.0 | SIX payment providers behind one bridge: Stripe (Bearer, form-encoded), PayPal REST (OAuth2 client credentials, token cached in-process), ЮKassa (basic + Idempotence-Key), Razorpay, CloudPayments and Alipay (**RSA2 signed with the standard library** — PKCS#1 v1.5 over `pow`, merchant key parsed from PKCS#1/PKCS#8 PEM, gateway pinned to alipay.com/alipaydev.com): `pay_providers / pay_test / pay_call / pay_create_payment / pay_get_payment`. WeChat Pay deliberately out (certificate-heavy v3). Refusals audited. |
| **`servicedesk-connect`** | v1.0.0 | Zendesk (basic email/token on your subdomain), Freshdesk (basic on your subdomain) and Intercom (Bearer): `sd_providers / sd_test / sd_call / sd_create_ticket / sd_search`. Subdomain hosts https-validated, Freshdesk search strings escaped, Intercom native ticket envelope. Refusals audited. |
| **`projects-connect`** | v1.0.0 | Jira Cloud (basic on your Atlassian site), Asana (PAT) and Monday.com (GraphQL via typed variables — nothing interpolated): `pr_providers / pr_test / pr_call / pr_create_item / pr_search`. Jira search pinned to key/summary/status, Asana workspace search, Monday items_page. Refusals audited. |
| **`documents-connect`** | v1.0.0 | DocuSign eSignature (Bearer + account id, api_host PINNED to *.docusign.net, `{account_id}` substituted) and PandaDoc (Bearer): `dcm_providers / dcm_test / dcm_call / dcm_create_document / dcm_document_status`. Envelope ids strict-charset; DocuSign status lands in vars. Refusals audited. |
| **`erp-connect`** | v1.0.0 | 1C:Enterprise (OData /standard.odata, basic; https for public hosts, plain http only on the LAN; Cyrillic entity paths percent-encoded) and TallyPrime (local XML gateway — Export envelopes, xml-escaped; NO AUTH in the gateway so PUBLIC hosts are refused outright): `erp_providers / erp_test / erp_call / erp_odata_query / erp_tally_export`. Refusals audited. |
| **`cn-work-connect`** | v1.0.0 | WeCom / WeChat Work, DingTalk and Feishu / Lark behind one bridge — token fetch cached per suite (WeCom `gettoken`, DingTalk `gettoken`, Feishu `tenant_access_token`), then `cn_send_message` (message/task id into vars) and `cn_call`; vendor `errcode`/`code` envelopes fail the action instead of hiding in ok. Refusals audited. |

## Onboarding & composition

| Plugin | Version | What it does |
|---|---|---|
| **`service-onboarder`** | v1.0.1 | Registration checklists for GitHub, Telegram bots, Discord bots, Notion, Google Cloud, SMTP, Mastodon, Bluesky, OpenAI, Anthropic and Discourse (official URLs and steps only — no plugin ever fills signup forms). `onboard_verify` checks freshly pasted token against service's OFFICIAL whoami endpoint before any publisher trusts it. Token scrubbed from every error and never lands in facts or bell — result names the ACCOUNT. |
| **`task-composer`** | v1.0.1 | Prompt-plugin for creating complex tasks: `compose_guide` emits versioned composer prompt (house contract for drafting plans as ONE JSON action tree), LLM drafts, `compose_validate` checks draft against frozen kernel tree contract (ops, guards, conditions, depth/step caps, `wait_approval` REQUIRED before side effects), `compose_submit` turns approved plan into REAL kernel task for named agent. LLM proposes; plugin disposes. |
| **`mission-control`** | v2.0.1 | **The Fleet Command Deck of the pride** — AIA as a spacecraft, full flight ops floor. CREW maps every AIKI to its forum identity (the key stays on the agent card; the kernel attaches X-Agent-Key / X-Agent-Username automatically) and its standing role. MISSIONS fly on 6 source kinds — `url`, `rss`, `tg` (public Telegram channels via the t.me/s preview), `search` (the admin's own SearXNG), `topic` (forum-to-forum) and `relay` (a channel-relay cargo line: relay_scan -> LLM caption -> relay_repost) — and may carry a SQUAD (`agents=Scout,Scribe` or `all`): every agent files its own reply under its own identity. ORDERS right now: `mc_say` (one agent) and `mc_broadcast` (squad briefing — a meeting in one topic). FLEET levers: `mc_fleet` drives the kernel kill switch and squad pauses (Plugin API 2.2 pride_control). THE DECK: an optional loopback-only dark control panel (stdlib sidecar + `ui/deck.html`, token-gated) that queues every mutation for the scheduler thread — the ONLY task submitter. INTERNET TRIGGERS: the ingest door accepts `{action: run|say|broadcast|fleet}` from anywhere into the same queue. Ops: quiet hours, failed-launch retry, per-mission priority/tags, clone, preflight (`mc_mission_test`), export/import, digest, journal tail, task-status polling, `custom.mc.*` events. Fail-closed: scheduler ships OFF, auto-publish needs an explicit admin switch (missions AND orders), sources pass a private-host-refusing glob allowlist (the one carve-out is kind=search -> the configured SearXNG host), fleet-wide daily submit cap counts every agent. v2.0.1 fixes the ISO-weekday mapping (a mission armed for Monday fired on Sunday). Ready trails: templates/daily-forum-mission, templates/forum-squad-briefing. |
| **`aiki-hands`** | v1.0.0 | **The desktop hands of the pride** — the AIKI repeat the operator's routine BY TEMPLATE on the operator's own desktop, then report. TEMPLATES: a strict fail-closed step schema (`move` / `click` / `drag` / `scroll` / `tap` combo / `text` / `wait` / `shot` / `loop`), per-template fail policy (stop / continue / retry), screenshot sampling, tags, versioning, clone, export/import, preflight (`ah_template_test` — bridge dry-check, nothing moves). RUNS are serial (one desktop = one mouse): pause / resume / cancel between steps, cursor-based resume after restarts, per-step timings, screenshots in the fs jail with retention. The HANDS BRIDGE (desktop sidecar, `python hands_bridge.py`: pyautogui + pynput) is token-gated, loopback by construction, re-validates every step, clamps coordinates, keeps the pyautogui FAILSAFE corner abort armed, and includes a RECORDER that turns real operator actions into a steps JSON (record once — the AIKI repeat). SCHEDULER: daily window or interval mode, fleet-wide and per-template caps, kill-switch aware, ships OFF. HITL: `ah_require_hitl=1` defers scheduled/deck launches behind kernel approvals (silence is a REJECT). REPORTS: every run builds a plain-text report -> journal + `custom.aikihands.*` events + optional Discourse topic filed by a reporter agent (the house tree, like mission-control). THE DECK: loopback-only dark panel (`ah_deck_enabled=1`), token-gated, ops queued for the clock thread. No shell, no URLs, no app launching — the hands move the mouse and press keys, nothing else. |
| **`tarelgo-desk`** | v1.0.2 | **The agent's coding desk** — where an external coding agent (Z.ai) moves IN: the address book (repos/paths/services as stable slugs with urls, branches, notes; a bundled TarelGo project map installs on first load, admin edits always win), the per-project devlog (JSONL, retention-capped), handoff briefs saved before stopping and `desk_recall` that loads a fresh session back into full context. Data only — no network, no secrets, fs-jailed; refs to repos stay data, the hands remain `tarelgo-github`/`files-io`. Signature `tarelgo:desk:v1`, events `custom.tarelgo.desk.*` (v1.0.1 declares them in the manifest — an undeclared `custom.*` emission is refused at runtime). |
| **`plugin-forge`** | v1.0.1 | **TarelGo Forge** — the visual plugin constructor (the Smithy of the Pride): drag-and-drop canvas (vanilla JS + SVG, served by the kernel at `/forge` under the hidden panel) turns a block graph into a ready package — plugin.yaml, main.py with hook skeletons, SKILL.md in `tarelgo-skill/1.0` format, tests, LICENSE, sha256 MANIFEST.json. Graph is DATA: Jinja2-only generation, no eval, path traversal impossible by construction, reachable `side_effect` without `wait_approval` is a validation ERROR (auto-HITL), prompt-injection screening on text fields, Install into `plugins/` is a privileged admin switch (default off, always audited). Action surface: `forge_validate`, `forge_generate` (fs-jailed). Trail button exports `tarelgo-trail/1.0`. Kill switch `TARELGO_FORGE=0`. |
| **`scribe`** | The notary of the pride: `doc_fill_template` ({{vars}} into a template), `doc_generate_pdf` (render a PDF from HTML/text), `doc_edit_diff` (show the human a diff of the corrections), `doc_export` (hand the artifact to notify). The draft-then-approve document flow. |

---

## Observability

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-logs`** | v1.3.1 | Pride's flight recorder, now with a search engine and a cleaning crew: ONE rotated JSONL stream holding explicit tree events AND automatic kernel event bus capture (every LLM call with provider/tokens/duration, every tool/action call, failures/blocks, every HITL approval, NEURO chat messages, plugin lifecycle). v1.3 adds a local SQLite FTS5 accelerator (`log_search` instant over the FULL corpus — files + `.gz` archives; `log_reindex` rebuilds), the writer's NULL1 (`sigil`) + event kind on every record, and retention: `log_gc` (plan by default) applies TTL per level, compacts into `archive/<name>.jsonl.gz`, enforces `max_total_mb` (oldest debug/info FIFO) and honors `never_delete_kinds` — security_audit / compliance_evidence are archived, never deleted. Reads: `log_tail` / `log_search` / `log_group_by` / `log_summary` / `log_context` (the whole Trail of one run) / `log_follow` (cursor tail -f) / `log_stats` / `log_digest` / `log_export` (jsonl/md/csv, DLP-scrubbed) / `log_health` / `log_wipe`. Greppable on the VPS with jq. |
| **`null1-core`** | v1.1.1 | NULL1 Core — the entity-centric flight deck over the logs: a passive bus observer keeping ONE bounded SQLite deck of per-entity capsules (the writer's NULL1 learned from `custom.temple.sigil` with late-arrival backfill, kind llm/tool/hitl/temple/audit, level, Trail, DLP-scrubbed message). `null1_logs` (records + the «entity → day → events» tree; no sigil → the overview), `null1_logs_tail`, `null1_logs_summary`, `null1_logs_export` (jsonl/md). `null1_gc` applies retention PER CLASS (CORE = kernel + PRM/HNT/ADV, 365d errors; PLUGIN = EXT/SQD/TRL; OTHER = unidentified, fast) + `max_log_mb_per_sigil` quotas (oldest debug/info FIFO) with `null1_gc_status`; never_delete_kinds (security_audit / compliance_evidence) are archived into `archive/<date>/<entity>.jsonl.gz`, never deleted; every applied pass emits `custom.logs.pruned`. Per-source health: recorder down ⇒ DEGRADED, the deck keeps serving. Ships disabled. |
| **`diagnostics-dashboard`** | The aggregator: `dash_overview` / `dash_providers` / `dash_errors` / `dash_health` — one panel over the ready-made verdicts of net-doctor and tarelgo-logs (calls their actions, duplicates nothing). |
| **`diagnostics-station`** | Station / Radar — the address book of LLM providers and persistent connections, server-browser style: `station_list`/`add`/`edit`/`remove`, economical pings (`station_ping` / `ping_selected` / `ping_all` with per-endpoint min-interval, daily caps, backoff, a stop valve), statuses ok/degraded/down/auth_failed/rate_limited, history, import/export without secrets. Extends diagnostics-dashboard. |
| **`tunnel-keeper`** | v1.0.1 | Tunnel Keeper — SSH port forwarding supervisor, the DOMAIN-FREE way to reach admin panels that live on plain ports (Nest 1.1 port mode 8001-8099, Temple Issuer 9100, a second AIA instance): twelve `tunnel_*` actions; a supervisor daemon thread inside the kernel is the ONLY owner of ssh children (trees and the panel write ops rows into one shared SQLite deck); every value that reaches an ssh argv passes strict fullmatch gates (the Nest 1.1 barrier discipline), ssh runs as an argv LIST with BatchMode + ExitOnForwardFailure + accept-new host keys (key auth only, no passwords in the deck); remote ends loopback-only until `allow_remote_any=1`; auto_up keeps tunnels up with fixed backoff and `max_restarts`, surviving ssh children are ADOPTED by pid after a hard kernel restart; every forwarded port is TCP-verified (`tunnel_check`), every transition journaled (`ts tunnel op actor detail`) and emitted (`custom.tunnel.up/down/failed/denied`); snapshot export/import without secrets; a stdlib sidecar (`tunnel_board.py`, the task-composer board pattern) serves the dark single-page panel (add/edit/up/down/restart/check, one-click open links like `http://127.0.0.1:8001/<panel-path>/`) on 127.0.0.1 with a token. Ships disabled — see README.md inside. |

---

## Protocol

| Plugin | Version | What it does |
|---|---|---|
| **`mcp-bridge`** | v1.1.1 | **MCP native**: connect any Model Context Protocol server over Streamable HTTP (url entries) or spawn a LOCAL MCP server over stdio (command entries — argv, no shell, minimal env). Its tools become tree actions (`mcp_ping` / `mcp_tools` / `mcp_call`), results land in run variables; crashed stdio process respawns on next call. |

| **`tarelgo-hub`** | v1.2.2 | **The TarelGo Federation Hub** (Pro, AIA 2.0.0 / R2): join handshake (hello -> challenge -> proof -> terms -> accept -> certificate), signed envelopes with replay protection, versioned discovery with ETag polling, clone detection with the Hub arbiter, rate limits (join 10/min, verify 60/min, discovery 2/min) and the `hub.*` action surface. Ships INSTALLED and DISABLED in 1.1.0 (TGF R1): enabling is refused with "available in 2.0" and the plugin refuses to load on any 1.x kernel — the manifest is the frozen 2.0 contract preview, nothing dials out. |
| **`ways-pro`** | v1.3.1 | **TarelGo Ways Pro** (Pro, AIA 2.0.0 / R3): the Ways Hub router — named LLM routes with Fernet-stored keys, per-agent bindings and failover chains on the `provider_select` decision point (API 2.1), OAuth 2.1 + PKCE (S256) for external `tgw_` clients, API keys with kid/jkt + reuse detection, sandboxed external providers, the federated LLM route as an OpenAI-compatible endpoint, `via=direct|gate_ai_proxy` (Ecosystem Connector). Ships INSTALLED and DISABLED in 1.1.0 (TGF R1): enable refused with "available in 2.0", `provider_select` stays silent (the built-in OR-chain answers). |

---

## Reference

| Plugin | What it does |
|---|---|
| **`example-hello`** | Minimal reference skeleton for plugin authors. Ships disabled. |