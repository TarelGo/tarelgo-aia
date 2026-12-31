# Bundled Plugins — full catalog (80)

Every plugin is free, bundled with the core, and disabled until you enable it on the **Plugins** page. Capabilities are declared per manifest; secrets are Fernet-encrypted; every config field has a hover tooltip in the panel.

Plugin contract (API 2.1): [docs/PLUGIN_API.md](docs/PLUGIN_API.md).  
Skill contracts: [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md).

**Contents:** [Security](#security-default-on) · [Channels & approvals](#channels--approvals) · [Cross-publishing & feedback](#cross-publishing--feedback) · [Publishers](#publishers) · [Connectors & browser automation](#connectors--browser-automation) · [Commenters](#commenters) · [Listeners & research](#listeners--research) · [Forum bridge](#forum-bridge) · [Code hosting](#code-hosting) · [Credentials & quality](#credentials--quality) · [Onboarding & composition](#onboarding--composition) · [Observability](#observability) · [Protocol](#protocol) · [Reference](#reference)

---

## Security (default ON)

All fail-closed. A crashed guard blocks instead of letting data through.

| Plugin | Version | What it does |
|---|---|---|
| **`prompt-injection-guard`** | v0.6.0 | Agent's immune system against indirect prompt injection (OWASP LLM01/02/07): spotlighting envelopes around every untrusted chunk, pattern detectors (overrides, role hijacks, prompt fishing, exfiltration, shell/SQL/HTML/eval, base64, invisible characters, delimiter escapes), per-run canary tokens, optional LLM judge, allow/flag/block policy, output check before drafts flow into publish actions. Zero network for base layers. |
| **`security-audit`** | v1.1.0 | Flight recorder: subscribes to kernel event bus, keeps append-only JSONL journal of every security-relevant decision — blocked/failed calls, HITL approval trail, plugin failures, `custom.*` findings from other security plugins (incl. the fail-closed wave: email verdict refusals, webhook HMAC refusals, audit rotations, low-disk warnings). Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB) into the fs-jailed archive/ — never deleted by default. `scope` switch from `security` to `all`. |
| **`dlp-redaction`** | v0.6.1 | Data-loss prevention on all four screening surfaces (LLM input + untrusted chunks, LLM output, rendered tool params, tool results). High-precision secret detectors (private keys, AWS/Google/Slack/GitHub/Telegram tokens, JWTs, bearer headers, password fields) + opt-in PII (emails, Luhn-verified cards). Modes: `observe` (default), `protect`, `strict`. |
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
| **`email-link`** | Email HITL transport + inbox watcher: pending verdicts announced by mail WITH a one-time code in the subject and body; resolved by REPLY from an allowlisted sender ONLY WITH that code (`approve 12 A7K2QX7M`) — a spoofed `From:` without the code refuses silently and lands in the security-audit journal. Codes are one-time (burned after success), TTL-bound (48 h), masked in every log. MTA `Authentication-Results` honored: `spf`/`dmarc`/`arc = fail` blocks the message (no verdict, no trigger); absent header is marked, not punished. Attachments and links are never fetched or executed. Inbox watcher journals unseen mail and — when a `watch_json` rule matches — fires a REAL reaction task. Raw stdlib sockets (smtplib/imaplib). |
| **`notify-hub`** | One queued dispatcher for Telegram, Discord, email (SMTP) and Discourse personal messages: trees call `notify_send`, hub does dedupe, SQLite queue, delivery on a worker thread, retries with backoff, honest per-message status and `notify_status` stats for patrol trees. Channels configured in Fernet-encrypted `channels_json` secret. |
| **`webhook-hub`** | Universal inbound receiver: admin-defined hooks (`hooks_json` secret) with HMAC-SHA256 verification REQUIRED by default (`verify_hmac`, seeded by TARELGO_WEBHOOK_HMAC_REQUIRED=true) — a hook without a secret is refused and audited, a bad signature is refused and audited, `verify_hmac: optional` is an explicit per-hook opt-out loudly re-reported at every startup. IP allowlists, per-hook hourly caps, duplicate suppression. Mode `log` journals delivery; mode `task` submits REAL kernel task with payload injected (`{{hook_json}}` / `{{hook_raw}}` / `{{hook_ip}}` / `{{hook_id}}`). `hub_tail` reads journal back into trees. |
| **`whatsapp-adapter`** | AIKI's voice on WhatsApp (Cloud API, `graph.facebook.com`): `wa_send`, `wa_hitl` (approval cards with `tarelgo:approve:<id>` buttons, verdicts attributed `tarelgo:whatsapp:<wa_id>`) and `wa_chat_read`. Sidecar bridge (`requirements-bridge.txt`); secrets in the kernel's secret store, verdicts only from allowlisted chat users. |
| **`max-adapter`** | The same voice trio for MAX (`platform-api2.max.ru`): `max_send`, `max_hitl`, `max_chat_read`; verdicts attributed `tarelgo:max:<user_id>`. Long polling from the plugin itself — no sidecar, no open ports. |
| **`wechat-adapter`** | The same voice trio for WeChat Official/Service Account (`api.weixin.qq.com`): `wx_send`, `wx_hitl`, `wx_chat_read`; verdicts attributed `tarelgo:wechat:<openid>`. Sidecar bridge (`requirements-bridge.txt`). |
| **`slack-adapter`** | The same voice trio for **Slack** — self-hosted teams' HITL channel: `slack_send`, `slack_hitl` (Block Kit Approve/Reject cards; the click resolves the card via `chat.update`) and `slack_chat_read`. Verdicts attributed `tarelgo:slack:<user_id>`, honored ONLY from the HITL channel and ONLY from the admin member allowlist (empty = nobody, fail-closed). Two modes: **socket** (Socket Mode via `slack_sdk`, long-lived websocket, zero open ports) and **webhook** (localhost-only interactive receiver fronted by nginx; every click verified against the Slack signing secret — missing secret → 401, wrong signature → 401 + audit, replayed timestamp → 403). A `chat.update` timeout can NEVER lose a verdict: the verdict row is fixed in state first, the stale card is refreshed on the next poll. Secrets (bot token, app token, signing secret) in the Fernet store, masked in every log. |

---

## Cross-publishing & feedback

Opt-in composers over the publisher fleet. No new transports — broadcast formats and calls the SAME publisher actions, feedback-loop only READS metrics back.

| Plugin | Actions | What it does |
|---|---|---|
| **`broadcast`** | `broadcast_plan`, `broadcast_send`, `broadcast_status` | One draft → every publisher: `broadcast_plan` builds a per-platform draft map (280-char X cut, tags for Dev.to/Hashnode, CW for Mastodon, markdown for Telegram/Discord) shown to the leader BEFORE anything ships; ONE HITL verdict approves the whole plan (`require_approval` defaults to 1, fail-closed); partial refusions become `skip_platforms`. Per-platform run_id ledger makes retries idempotent — a mid-send crash never double-posts the second platform. Platform map is admin-overridable via `platforms_json`; unknown actions are validated by the kernel at submit. Guards compose BEFORE the plan: run `text_guard` / DLP as their own tree nodes upstream — the composer never bypasses them. |
| **`feedback-loop`** | `utm_make`, `click_stats`, `platform_stats`, `feedback_digest` | Close the loop "published → what happened": Level 1 — short links via your own machine (`GET /r/<slug>` behind nginx, localhost-only redirector, no new open ports), per-slug hourly caps, optional HMAC on links, click stats back into tree variables; Level 2 — read-only platform stats (Mastodon favourites/reblogs, Dev.to page views, Discord reactions, Telegram channel views through the Bot API), all hosts hard-allowlisted (`api.telegram.org`, `dev.to`, `discord.com` + admin-configured Mastodon base). `feedback_digest` glues publication → clicks → replies into one `{feedback.text}` block for NEURO and leader reports; a dead metric source is marked DOWN in the digest — it never crashes the patrol (diagnostics-station pattern). |

---

## Publishers

All under the `content.publish` / `message.send` skill contracts. Draft-first where the platform supports drafts.

| Plugin | Action | Platform |
|---|---|---|
| **`wordpress-publisher`** | `wordpress_post` | Posts/pages via REST + Application Passwords, categories/tags by NAME, draft-first |
| **`ghost-publisher`** | `ghost_post` | Posts via Admin API, five-minute stdlib JWT, tags by name |
| **`medium-publisher`** | `medium_post` | Articles via Medium API, author id cached, 5-tag cap |
| **`devto-publisher`** | `devto_post` | Articles via Forem API, 4-tag cap, canonical URLs |
| **`hashnode-publisher`** | `hashnode_post` | Articles via GraphQL `publishPost`, tags by slug |
| **`telegram-publisher`** | `tg_post` | Formatted channel posts via Bot API (CONTENT traffic; ops stays with notify-hub) |
| **`discord-publisher`** | `discord_post` | Channel posts via incoming webhook, `?wait=true` message ids |
| **`mastodon-publisher`** | `mastodon_post` | Statuses with visibility/CW/language, Idempotency-Key dedupe |
| **`bluesky-publisher`** | `bluesky_post` | ATProto posts with revocable app password, reply threading |
| **`vk-publisher`** | `vk_post` | Wall posts (group or user), attachments, scheduled `publish_date` |
| **`x-publisher`** | `x_post` | Tweets via X API v2, OAuth 2.0 user context, in-memory refresh, rotating refresh token in fs jail, loud 403/429 tier refusals |
| **`reddit-publisher`** | `reddit_post` | Script-app OAuth (password grant), `self`/`link` submissions on fixed `oauth.reddit.com`, permalink returned |
| **`linkedin-publisher`** | `linkedin_post` | Versioned Posts API (`POST /rest/posts`, pinned `LinkedIn-Version`, MAIN_FEED payload), `x-restli-id` → feed URL |
| **`utm-link-builder`** | `utm_build` | Deterministic UTM tagging, no network at all |

---

## Connectors & browser automation (connector wave)

The connector wave (v1.3.3 → v1.5.0): Facebook content operations with a per-account transport switch, the browser-profile manager that gives the dolphin transport (and any other scenario) isolated CDP-capable profiles, the fleet watchdog and the anti-burst posting queue that keep the whole family safe and human-paced.

| Plugin | Version | What it does |
|---|---|---|
| **`facebook-connector`** | v1.0.0 | Facebook via **Graph API v27.0**: `fb_post` (text/link/photo-by-URL), `fb_read_feed`, `fb_read_comments`, `fb_reply`, `fb_send_message` (Messenger), `fb_metrics` (insights), `fb_accounts` (pool status, tokens never shown), `fb_events_tail`. **Per-account transport switch**: `direct` (plain HTTPS — built-in pool rule refuses/warns past `direct_accounts_limit`, default 1) or `dolphin` (the same calls proxied through the account's Dolphin Anty profile via the local bridge sidecar — IP/fingerprint consistency for pools; proxy passwords live in the Anty config, never in the plugin). **Fail-closed webhooks**: `X-Hub-Signature-256` verified against the account `app_secret` (missing secret / bad signature → refused + audited), canonical **AgentEvent** schema (unknown → `type: unknown`, never crashes), per-event task triggering (`fb_tasks_json` with placeholders), `fb_events_tail`. Rate-limit backoff on reads, loud first-hit refusal on writes (never a double-post retry) |
| **`instagram-connector`** | v1.0.0 | Instagram via the **official APIs** (Instagram Login on `graph.instagram.com` or Facebook Login on `graph.facebook.com`) with a per-account transport switch: `direct` (business/creator only — a personal account ALWAYS refuses with `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`) or `dolphin` (pools ride Dolphin Anty profiles through the local bridge sidecar). 14 actions: `ig_publish` (photo/video/reel/story/carousel through the STRICT container flow — create, poll `FINISHED`, publish: error 9007 impossible), `ig_read_profile`/`ig_read_media`/`ig_read_comments`, `ig_reply_comment`/`ig_hide_comment`/`ig_delete_comment`, `ig_send_dm` (paced 2/s), `ig_metrics`, `ig_hashtag_search` (30-unique-tags/7-days sliding window + 200/h discovery cap), `ig_refresh_token` (60-day long-lived cache), `ig_publishing_limit`, `ig_accounts`, `ig_events_tail`. Daily call budget guard, fail-closed `X-Hub-Signature-256` webhooks, canonical AgentEvent (unknown never crashes), per-event task triggering |
| **`tiktok-connector`** | v1.0.0 | TikTok via the **Content Posting API** with a per-account transport switch: `direct` (publishing/metrics for audited apps — unaudited apps are FORCED to privacy `SELF_ONLY`, loudly) or `dolphin` (likes/follows/comment replies have NO official endpoints — they run over CDP from the account's Dolphin Anty profile via the bridge, refusing in direct mode with `ACTION_REQUIRES_DOLPHIN`). 13 actions: `tt_publish_video` (PULL_FROM_URL, title ≤ 2200), `tt_publish_photo` (≤ 35 images, DIRECT_POST), `tt_publish_status` (official fail_reason surfacing incl. `spam_risk_too_many_posts` = the ~15 posts/24h ceiling), `tt_read_user`/`tt_read_videos`, `tt_like`/`tt_unlike`/`tt_follow`/`tt_unfollow`/`tt_comment` (dolphin only, honest `SELECTOR_NOT_FOUND` when TikTok redesigns), `tt_refresh_token`, `tt_accounts`, `tt_events_tail`. The 24h access token refreshes AUTOMATICALLY from the 365-day refresh token; per-class guards (init 6/min, reads 20/min, status 30/min); fail-closed `TikTok-Signature` verification with a replay window; bridge carries binary FILE_UPLOAD chunks (host-verified `open-upload.tiktokapis.com`) and answers the callback validation challenge |
| **`reels-connector`** | v1.0.0 | Focused **Instagram Reels** connector: the strict 3-step container flow (create → poll `FINISHED` → publish), quota codes from the Graph answer (subcode 2207042 → `PUBLISH_LIMIT_24H`, subcode 51 → `PUBLISH_LIMIT_50`) and the **ACTUAL** `content_publishing_limit` response (no hardcoded 100/50), hourly call guard. 14 actions: `reels_publish`, `reels_publishing_limit`, `reels_read_reels`, `reels_read_comments`, `reels_reply_comment`/`reels_hide_comment`/`reels_delete_comment`, `reels_like`/`reels_unlike`/`reels_like_comment` (the `/likes` endpoints exist ONLY on the Facebook Login path — otherwise `LIKES_REQUIRE_FACEBOOK_LOGIN`), `reels_metrics` (plays/likes/comments/saved/shares), `reels_refresh_token`, `reels_accounts`, `reels_events_tail`. Same direct/dolphin seam and fail-closed webhooks (`media`/`comments`/`mentions` — a media event counts as `reels.published` only when the payload really says REELS) |
| **`dolphin-connector`** | v1.1.0 | Dolphin Anty browser profiles over the Local API (`127.0.0.1:3001`, loopback-only allowlist): `dolphin_profiles`, `dolphin_profile_create` (fingerprint platform/proxy/timezone/locale + `extra_json` passthrough), `dolphin_start` with **automation=1** (DevTools port + ws endpoint), `dolphin_stop`, `dolphin_delete`, **`dolphin_attach` = attach_browser** (Playwright/Patchright `cdp_http`, Selenium/Puppeteer `cdp_ws`; the port ALWAYS comes from the start response — every start mints a new random one), **`dolphin_ensure_account_profile` = ensure_profile_for_account(account_id, namespace)** (idempotent 1:1 account-to-profile binding, NAMESPACED since v1.1.0 — facebook/instagram/tiktok/reels pools stay separate), `dolphin_bindings` / `dolphin_unbind` (v1.1.0), `dolphin_status`. Documented auth ladder (Bearer token → login-with-token JWT, cached), structured error codes (`DOLPHIN_UNAVAILABLE`, `AUTH_FAILED`, `PROFILE_NOT_FOUND`, `PROFILE_ALREADY_RUNNING`, `AUTOMATION_NOT_ALLOWED`, `ATTACH_FAILED`), proxy credentials whitelisted out of every output |
| **`connector-guard`** | v1.0.0 | The fleet **watchdog** (wave 3): passive refusal-storm detection on the event bus (`custom.*.refused`, webhook `rejected_*`, kernel `plugin.failed` — counted per connector in a sliding window, `guard_refusal_storm` threshold), loopback-only bridge health probes (non-loopback URLs refused at load), budgeted pool sweeps as REAL kernel tasks (`fb_accounts`/`ig_accounts`/`tt_accounts`/`reels_accounts`/`dolphin_status` via `tasks_submit`, finalized through `tasks_status`, daily budget below the kernel's task cap). Actions: `guard_overview` (per-connector health card into `{guard}`: ok/quiet/watch/storm/degraded/down + counters + sweep/bridge status), `guard_check` (force probes + optional sweeps), `guard_watch` (the Patrol tick), `guard_history`, `guard_mute` (silence a connector while fixing). Alerts through three doors: event bus (always), notify-hub as a kernel task (when `guard_alert_channel` is set), append-only audit journal (always) — with a stable-key cooldown and no secrets stored. Pure observer: `on_failure: fail-open`, no decision hooks |
| **`connector-scheduler`** | v1.0.0 | The **anti-burst posting queue** (wave 3): `sched_enqueue` stores an intent `{platform, action, params, account?, run_at? (+30m / 18:45 / absolute), priority?, group?, require_approval?}`; `sched_tick` (Patrol heartbeat, or the optional `sched_auto_tick` worker, off by default) releases due jobs through the pacing ladder — quiet hours (overnight windows), platform hourly cap, account daily cap (defers to tomorrow 00:05), per-account min gap, jitter — every deferral loud with its reason. **Every release is a REAL kernel task** (kernel-validated tree, kill switch and quotas in force, full Journal trace); kernel refusals defer, nothing double-posts. Double-post dedupe (identical pending refuses, identical completed skips), optional per-job HITL (approval requested when DUE, silence never approves), retries with backoff then honest `failed`, queue cap, SQLite WAL queue in the fs jail, `sched_queue`/`sched_cancel`/`sched_stats` close the loop. Default working set = the connectors' write actions (`fb_post`, `ig_publish`, `tt_publish_video`, `reels_publish`, ...), widenable via `sched_allow_actions` |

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

---

## Forum bridge

| Plugin | What it does |
|---|---|
| **`discourse-bridge`** | Maximum Discourse: verified webhooks IN (X-Discourse-Event-Signature, dedupe by event id, category/keyword watch filters, optional reaction task with `{{topic_id}} / {{topic_title}} / {{topic_url}} / {{post_raw}} / {{username}}` injected) and reads OUT (`discourse_latest`, `discourse_search`, `discourse_topic`, `discourse_digest` -> `{discourse.*}`). Write side stays where it belongs: kernel's `discourse_post_reply` (idempotency, HITL propose-mode, 429 respect). |

---

## Code hosting

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-github`** | v1.0.1 | The pride on GitHub: `gh_repo_get`, `gh_file_read`, `gh_branch_list/create`, `gh_commit_file` (one-file push), `gh_pr_create/list/comment/merge`, `gh_issue_create/list/comment/close`, `gh_release_create/list`, `gh_code_search` (repos/issues/code — renamed from `gh_search` in v1.0.1: `github-bridge` owns `gh_search`, duplicate action names cannot be enabled together). Single host allowlist (`api.github.com`), fine-grained PAT in secrets, `User-Agent: TarelGo-AIA/<ver>` on every call. Signed webhooks IN (`x-hub-signature-256` fail-closed, delivery dedupe) hand off issues/PRs/pushes/releases into REAL kernel tasks with `{{gh_*}}` placeholders. |

---

## Credentials & quality

The token lifecycle and the eval harness — both opt-in, both fs-jailed.

| Plugin | Version | What it does |
|---|---|---|
| **`oauth-token-manager`** | v1.0.0 | The pride's token housekeeper: `oauth_register` (endpoints, scopes, credentials per client), `oauth_refresh` (smart refresh with exponential backoff and an error-code dictionary), `oauth_status` (lifetime, 401 counters, masked hints), `oauth_revoke`. The `after_tool_call` hook watches publisher failures: a 401 triggers ONE debounced transparent refresh (default 60 s between attempts) and the action detail tells the tree to retry the node — publishers stop rolling their own refresh logic. Grants: authorization_code (+PKCE), client_credentials, password (legacy only). Reuse detection: refreshing a revoked token revokes the WHOLE token family (`custom.oauth.family_revoked`). Transport is stdlib urllib — https-only, redirects refused, private/loopback endpoints refused by default (LAN Keycloak needs the explicit `allow_private_addrs=1`). Token values never leave the encrypted store and never land in logs; the Journal keeps references (`api_key_ref`), never secrets. |
| **`eval-runner`** | v1.0.0 | **Trial** — the eval harness (ships disabled, fs-only jail, API >=2.1): golden cases (input + judge) run through the REAL kernel trail runner — same path as production, no imitation. Five judges: exact / contains / regex / json_schema deterministic by default, `llm_judge` (pinned model, median of up to 3 retries for borderline scores) where nothing else works. Every run snapshots its config (provider chain, prompt hash, temperature=0, judge model, git sha) — `eval_compare` builds the flip table and LABELS honestly: `config_changed` is not called a regression. Fail-closed: case inputs and rubrics pass the prompt-injection gate (poisoned input → ERROR, nothing executes), `side_effect` cases refuse to run live until dry-run is explicitly enabled, and even in dry-run a strict action allowlist (generate_text/store/notify_admin) blocks every foreign action. A separate daily eval budget (tokens + RUB) keeps evals from burning the working agents' budgets; exhausted → cancelled, never hung. Cases time out (60 s default) → ERROR, run continues. Reports in MD + JSON; every run lands in the audit journal. |

---

## Onboarding & composition

| Plugin | Version | What it does |
|---|---|---|
| **`service-onboarder`** | v1.0 | Registration checklists for GitHub, Telegram bots, Discord bots, Notion, Google Cloud, SMTP, Mastodon, Bluesky, OpenAI, Anthropic and Discourse (official URLs and steps only — no plugin ever fills signup forms). `onboard_verify` checks freshly pasted token against service's OFFICIAL whoami endpoint before any publisher trusts it. Token scrubbed from every error and never lands in facts or bell — result names the ACCOUNT. |
| **`task-composer`** | v1.0 | Prompt-plugin for creating complex tasks: `compose_guide` emits versioned composer prompt (house contract for drafting plans as ONE JSON action tree), LLM drafts, `compose_validate` checks draft against frozen kernel tree contract (ops, guards, conditions, depth/step caps, `wait_approval` REQUIRED before side effects), `compose_submit` turns approved plan into REAL kernel task for named agent. LLM proposes; plugin disposes. |
| **`tarelgo-desk`** | v1.0.1 | **The agent's coding desk** — where an external coding agent (Z.ai) moves IN: the address book (repos/paths/services as stable slugs with urls, branches, notes; a bundled TarelGo project map installs on first load, admin edits always win), the per-project devlog (JSONL, retention-capped), handoff briefs saved before stopping and `desk_recall` that loads a fresh session back into full context. Data only — no network, no secrets, fs-jailed; refs to repos stay data, the hands remain `tarelgo-github`/`files-io`. Signature `tarelgo:desk:v1`, events `custom.tarelgo.desk.*` (declared in the manifest since v1.0.1). |
| **`plugin-forge`** | v1.0.0 | **TarelGo Forge** — the visual plugin constructor (the Smithy of the Pride): drag-and-drop canvas (vanilla JS + SVG, served by the kernel at `/forge` under the hidden panel) turns a block graph into a ready package — plugin.yaml, main.py with hook skeletons, SKILL.md in `tarelgo-skill/1.0` format, tests, LICENSE, sha256 MANIFEST.json. Graph is DATA: Jinja2-only generation, no eval, path traversal impossible by construction, reachable `side_effect` without `wait_approval` is a validation ERROR (auto-HITL), prompt-injection screening on text fields, Install into `plugins/` is a privileged admin switch (default off, always audited). Action surface: `forge_validate`, `forge_generate` (fs-jailed). Trail button exports `tarelgo-trail/1.0`. Kill switch `TARELGO_FORGE=0`. |

---

## Observability

| Plugin | Version | What it does |
|---|---|---|
| **`tarelgo-logs`** | v1.2 | Pride's flight recorder: ONE rotated JSONL stream holding explicit tree events AND automatic kernel event bus capture (every LLM call with provider/tokens/duration, every tool/action call, failures/blocks, every HITL approval, NEURO chat messages, plugin lifecycle). Trees write milestones with `log_event` / `log_mark` and read the MIXED stream back with `log_tail` / `log_search` (substring + filters + context — "the whole story of run 42") / `log_stats` / `log_digest` (daily self-report) / `log_export` (snapshot outside rotation) / `log_health` (one-glance self-check) / `log_wipe` (archive, then clean). Greppable on the VPS with jq. |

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
