# Bundled Plugins — full catalog (61)

Every plugin is free, bundled with the core, and disabled until you enable it on the **Plugins** page. Capabilities are declared per manifest; secrets are Fernet-encrypted; every config field has a hover tooltip in the panel.

Plugin contract (API 2.1): [docs/PLUGIN_API.md](docs/PLUGIN_API.md).  
Skill contracts: [docs/SKILL_CONTRACTS.md](docs/SKILL_CONTRACTS.md).

**Contents:** [Security](#security-default-on) · [Channels & approvals](#channels--approvals) · [Publishers](#publishers) · [Commenters](#commenters) · [Listeners & research](#listeners--research) · [Forum bridge](#forum-bridge) · [Code hosting](#code-hosting) · [Onboarding & composition](#onboarding--composition) · [Observability](#observability) · [Protocol](#protocol) · [Reference](#reference)

---

## Security (default ON)

All fail-closed. A crashed guard blocks instead of letting data through.

| Plugin | Version | What it does |
|---|---|---|
| [**`prompt-injection-guard`**](plugins/prompt-injection-guard/README.md) | v0.6.0 | Agent's immune system against indirect prompt injection (OWASP LLM01/02/07): spotlighting envelopes around every untrusted chunk, pattern detectors (overrides, role hijacks, prompt fishing, exfiltration, shell/SQL/HTML/eval, base64, invisible characters, delimiter escapes), per-run canary tokens, optional LLM judge, allow/flag/block policy, output check before drafts flow into publish actions. Zero network for base layers. |
| [**`security-audit`**](plugins/security-audit/README.md) | v1.1.0 | Flight recorder: subscribes to kernel event bus, keeps append-only JSONL journal of every security-relevant decision — blocked/failed calls, HITL approval trail, plugin failures, `custom.*` findings from other security plugins (incl. the fail-closed wave's refusals: email verdicts without a code, webhook HMAC rejections, audit rotations, low-disk warnings). Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB) into the fs-jailed `archive/` — never deleted by default. `scope` switch from `security` to `all`. |
| [**`dlp-redaction`**](plugins/dlp-redaction/README.md) | v0.6.1 | Data-loss prevention on all four screening surfaces (LLM input + untrusted chunks, LLM output, rendered tool params, tool results). High-precision secret detectors (private keys, AWS/Google/Slack/GitHub/Telegram tokens, JWTs, bearer headers, password fields) + opt-in PII (emails, Luhn-verified cards). Modes: `observe` (default), `protect`, `strict`. |
| [**`resource-limiter`**](plugins/resource-limiter/README.md) | v0.6.1 | OWASP LLM10 governor: per-run budgets for LLM calls, tool calls and tokens (estimated before each call, reconciled with real usage). Optional global daily token budget surviving restarts. HITL-friendly overflow policy: flag mode HALTs next tool call for human "approve to continue" (bounded by `max_continuations`); block mode refuses outright. |
| [**`tool-call-policy-enforcer`**](plugins/tool-call-policy-enforcer/README.md) | v0.7.1 | Deterministic gate on every tool call: declarative rules per action (allowed hosts, methods, path prefixes, forbidden strings, param caps) checked BEFORE execution — no second LLM, nothing a prompt can talk around. Hardcoded baseline (cloud-metadata IP, path traversal) always applies. Knows how to CLEAN as well as block (ghost params stripped, oversized strings truncated). Ships in `observe`; flip `mode` to `enforce` and the same rules bite. Fail-closed. |
| [**`behavioral-anomaly-detector`**](plugins/behavioral-anomaly-detector/README.md) | v0.7.1 | Drift sensor: learns per-agent behavioral fingerprint from real traffic (tools, sequences, hosts, run width) and flags deviations — unfamiliar tool, unseen transition, brand-new host, burst — as marks and `custom.anomaly.detected` events. Pure observation, deterministic, bounded state in fs jail; legitimate drift becomes the new normal. |
| [**`security-regression-runner`**](plugins/security-regression-runner/README.md) | v0.7.1 | Proof that protection works: library of known attacks (prompt injection, untrusted exfiltration bait, secret echo, metadata probe, traversal) replayed against the LIVE kernel security chains by the `sec_regress` action — blocked / flagged / contained / allowed per scenario, JSONL history in fs jail. An update that silently weakens posture shows up as a red line. |
| [**`memory-guard`**](plugins/memory-guard/README.md) | v0.7.2 | Long-term memory guard: every `store` write screened for poisoned-memory patterns (delayed injections planted by data sources), secret shapes recorded as provenance (never values), JSONL store history backs `mem_restore` rollback. Modes: `observe` / `guard`. |
| [**`plugin-supply-chain-guard`**](plugins/plugin-supply-chain-guard/README.md) | v0.7.2 | Pins SHA-256 fingerprints of every plugin's manifest + entry and makes on-disk swap LOUD (`custom.supplychain.changed`), plus static review of risky permission combos (network+secrets, fs+network...). `supply_repin` = deliberate accept-after-review. |
| [**`multimodal-preprocessor`**](plugins/multimodal-preprocessor/README.md) | v0.7.2 | Pulls hidden text out of media and documents (PNG/JPEG/GIF metadata, SVG, HTML hidden blocks, PDF text objects), screens it with injection families, hands the tree a capped, marked text chunk — the LLM never sees raw media metadata again. |
| [**`compliance-evidence-chain`**](plugins/compliance-evidence-chain/README.md) | v1.1.0 | Tamper-evident twin journal: every tool and LLM call in append-only HASH-CHAINED JSONL with OWASP Agentic labels (self-assessed). Rotated by size (TARELGO_AUDIT_MAX_MB, default 100 MB): the outgrown journal moves into the fs-jailed `archive/` and the chain continues across the rotation through an explicit `audit.rotation` marker. `evidence_verify` walks archives first and names the exact line where the chain breaks; `evidence_bundle` exports an offline-verifiable slice; `evidence_size` feeds the weekly patrol. Archives never deleted by default. |
| [**`session-isolation-guard`**](plugins/session-isolation-guard/README.md) | v0.7.2 | Cross-session leak detector: bounded memory-only per-session content-hash index; content resurfacing in a DIFFERENT session is flagged (`observe`) or blocked (`isolate`) — fingerprinting and cross-tenant probing become visible. |
| [**`text-guard`**](plugins/text-guard/README.md) | v0.4.3 | Pride's local, zero-network filter (banned words/domains/regexes, links, CAPS, length) before any publish. `mode: block` fails loudly, `mode: flag` pairs with `require_approval`. |

---

## Channels & approvals

| Plugin | What it does |
|---|---|
| [**`telegram-approval`**](plugins/telegram-approval/README.md) | Announces pending approvals in your chat and resolves them with `approve 12` / `!aia approve 12`. Adds `telegram_send` tree action. Allowlist-based: only your user ids can issue verdicts, every verdict attributed to its chat user in journal. Setup wizard: paste BotFather token, press Start in bot — chat_id and allowed users captured automatically. |
| [**`telegram-link`**](plugins/telegram-link/README.md) | Full assistant bot: `/status` (approvals + pride roster), `/task <id>`, `/ask` (real task drafts answer into chat), `/remind HH:MM\|+30m <text>` (persisted, fired by poller), `/approvals` + `approve <id>` / `reject <id>` HITL verdicts. Long polling, no open ports. One token, one poller: enable EITHER telegram-link OR telegram-approval per bot token. |
| [**`discord-approval`**](plugins/discord-approval/README.md) | Same as telegram-approval for Discord. Adds `discord_send`. |
| [**`email-link`**](plugins/email-link/README.md) | Email HITL transport + inbox watcher: pending verdicts announced by mail, resolved by REPLY from an allowlisted sender — and the verdict is bound to a ONE-TIME CODE (v1.1.0) that is delivered only inside the request mail: a forged `From:` replying `approve 12` without the code is a silent refusal that still lands in security-audit; MTA `Authentication-Results` (spf/dmarc/arc = fail) block outright. Every verdict attributed `email:<sender>`. Inbox watcher journals unseen mail and — when a `watch_json` rule matches — fires a REAL reaction task with `{{mail_from}} / {{mail_subject}} / {{mail_snippet}}` injected. Attachments and links are never fetched or executed. Raw stdlib sockets (smtplib/imaplib). |
| [**`notify-hub`**](plugins/notify-hub/README.md) | One queued dispatcher for Telegram, Discord, email (SMTP) and Discourse personal messages: trees call `notify_send`, hub does dedupe, SQLite queue, delivery on a worker thread, retries with backoff, honest per-message status and `notify_status` stats for patrol trees. Channels configured in Fernet-encrypted `channels_json` secret. |
| [**`webhook-hub`**](plugins/webhook-hub/README.md) | Universal inbound receiver: admin-defined hooks (`hooks_json` secret) with HMAC verification REQUIRED by default (v1.1.0 — a hook without a secret is refused, a bad signature is refused, every refusal audited; `optional` is an explicit per-hook decision that warns loudly at every startup), IP allowlists, per-hook hourly caps and duplicate suppression. Mode `log` journals delivery; mode `task` submits REAL kernel task with payload injected (`{{hook_json}}` / `{{hook_raw}}` / `{{hook_ip}}` / `{{hook_id}}`). `hub_tail` reads journal back into trees. |
| [**`whatsapp-adapter`**](plugins/whatsapp-adapter/README.md) | AIKI's voice on WhatsApp (Cloud API, `graph.facebook.com`): `wa_send`, `wa_hitl` (approval cards with `tarelgo:approve:<id>` buttons, verdicts attributed `tarelgo:whatsapp:<wa_id>`) and `wa_chat_read`. Sidecar bridge (`requirements-bridge.txt`); secrets in the kernel's secret store, verdicts only from allowlisted chat users. |
| [**`max-adapter`**](plugins/max-adapter/README.md) | The same voice trio for MAX (`platform-api2.max.ru`): `max_send`, `max_hitl`, `max_chat_read`; verdicts attributed `tarelgo:max:<user_id>`. Long polling from the plugin itself — no sidecar, no open ports. |
| [**`wechat-adapter`**](plugins/wechat-adapter/README.md) | The same voice trio for WeChat Official/Service Account (`api.weixin.qq.com`): `wx_send`, `wx_hitl`, `wx_chat_read`; verdicts attributed `tarelgo:wechat:<openid>`. Sidecar bridge (`requirements-bridge.txt`). |

---

## Publishers

All under the `content.publish` / `message.send` skill contracts. Draft-first where the platform supports drafts.

| Plugin | Action | Platform |
|---|---|---|
| [**`wordpress-publisher`**](plugins/wordpress-publisher/README.md) | `wordpress_post` | Posts/pages via REST + Application Passwords, categories/tags by NAME, draft-first |
| [**`ghost-publisher`**](plugins/ghost-publisher/README.md) | `ghost_post` | Posts via Admin API, five-minute stdlib JWT, tags by name |
| [**`medium-publisher`**](plugins/medium-publisher/README.md) | `medium_post` | Articles via Medium API, author id cached, 5-tag cap |
| [**`devto-publisher`**](plugins/devto-publisher/README.md) | `devto_post` | Articles via Forem API, 4-tag cap, canonical URLs |
| [**`hashnode-publisher`**](plugins/hashnode-publisher/README.md) | `hashnode_post` | Articles via GraphQL `publishPost`, tags by slug |
| [**`telegram-publisher`**](plugins/telegram-publisher/README.md) | `tg_post` | Formatted channel posts via Bot API (CONTENT traffic; ops stays with notify-hub) |
| [**`discord-publisher`**](plugins/discord-publisher/README.md) | `discord_post` | Channel posts via incoming webhook, `?wait=true` message ids |
| [**`mastodon-publisher`**](plugins/mastodon-publisher/README.md) | `mastodon_post` | Statuses with visibility/CW/language, Idempotency-Key dedupe |
| [**`bluesky-publisher`**](plugins/bluesky-publisher/README.md) | `bluesky_post` | ATProto posts with revocable app password, reply threading |
| [**`vk-publisher`**](plugins/vk-publisher/README.md) | `vk_post` | Wall posts (group or user), attachments, scheduled `publish_date` |
| [**`x-publisher`**](plugins/x-publisher/README.md) | `x_post` | Tweets via X API v2, OAuth 2.0 user context, in-memory refresh, rotating refresh token in fs jail, loud 403/429 tier refusals |
| [**`reddit-publisher`**](plugins/reddit-publisher/README.md) | `reddit_post` | Script-app OAuth (password grant), `self`/`link` submissions on fixed `oauth.reddit.com`, permalink returned |
| [**`linkedin-publisher`**](plugins/linkedin-publisher/README.md) | `linkedin_post` | Versioned Posts API (`POST /rest/posts`, pinned `LinkedIn-Version`, MAIN_FEED payload), `x-restli-id` → feed URL |
| [**`utm-link-builder`**](plugins/utm-link-builder/README.md) | `utm_build` | Deterministic UTM tagging, no network at all |

---

## Commenters

Under `social.comment`. Listeners READ — they never post.

| Plugin | Action | What it does |
|---|---|---|
| [**`x-commenter`**](plugins/x-commenter/README.md) | `x_comment` | Replies with `reply.in_reply_to_tweet_id` — same token pair as x-publisher |
| [**`reddit-commenter`**](plugins/reddit-commenter/README.md) | `reddit_comment` | `/api/comment` with `thing_id` (`t3_` post / `t1_` comment) targeting |
| [**`telegram-comments`**](plugins/telegram-comments/README.md) | `tg_comment` | Replies in a channel's **linked discussion group** (`reply_to_message_id`); deleted target fails loudly — no fake top-level posts |
| [**`discord-comments`**](plugins/discord-comments/README.md) | `discord_comment` | Bot-token replies with `message_reference` — an identity, not an anonymous webhook |

---

## Listeners & research

Under `mention.listen` / `lead.capture`.

| Plugin | Action | What it does |
|---|---|---|
| [**`brand-mention-listener`**](plugins/brand-mention-listener/README.md) | `mentions_check` | Keyword ears over configured feeds (news-search RSS counts — Google News search is a feed); seen-store dedupe, JSONL journal, digest into `{mentions.text}` |
| [**`hashtag-tracker`**](plugins/hashtag-tracker/README.md) | `hashtag_check` | Mastodon hashtag timelines + Bluesky's public `searchPosts` — official, free, no tokens; digest into `{tags.text}` |
| [**`discourse-lead-tracker`**](plugins/discourse-lead-tracker/README.md) | `discourse_leads` | Your forum swarm's harvest: topic authors counted, NEW participants journaled as lead rows `{source, contact, intent, payload}`; `leads_tail` replays ledger |
| [**`rss-reader`**](plugins/rss-reader/README.md) | `rss_poll`, `rss_tail` | RSS 2.0 + Atom parsed with stdlib (`xml.etree`), poller journals new items into fs jail, feed's optional trigger submits REAL task with `{{item_title}} / {{item_link}} / {{item_summary}}` injected; per-feed hourly caps; one shared seen-store |
| [**`page-watch`**](plugins/page-watch/README.md) | `page_check`, `page_tail` | SHA-256 over whitespace-normalized text (stdlib HTMLParser), first check records baseline and never alerts, changed hash journals + fires trigger task with `{{page_url}} / {{page_text}} / {{page_hash}}` injected; per-page `interval_min`; moved url re-baselines instead of faking diff |
| [**`searxng-search`**](plugins/searxng-search/README.md) | `searxng_search` | Web research through your own self-hosted SearXNG (no API keys), normalized results + LLM-ready `{search.text}` for generate_text prompts |
| [**`net-doctor`**](plugins/net-doctor/README.md) | `net_probe`, `net_dns_check`, `llm_ping`, `net_report`, `disk_check` | DNS + TCP + TLS probes (certificate expiry days), system-vs-public resolver cross-check, LLM API liveness (keyless 401 still proves link), disk free-space check (v1.0.1 — warns below 10% / 500 MB free, the journals are archived so the disk is their ceiling); `net_report` is a whole patrol task |
| [**`files-io`**](plugins/files-io/README.md) | `files_read`, `files_write`, `files_list` | Read/write/list UTF-8 files inside kernel-jailed `data/plugins/files-io/` sandbox |

---

## Forum bridge

| Plugin | What it does |
|---|---|
| [**`discourse-bridge`**](plugins/discourse-bridge/README.md) | Maximum Discourse: verified webhooks IN (X-Discourse-Event-Signature, dedupe by event id, category/keyword watch filters, optional reaction task with `{{topic_id}} / {{topic_title}} / {{topic_url}} / {{post_raw}} / {{username}}` injected) and reads OUT (`discourse_latest`, `discourse_search`, `discourse_topic`, `discourse_digest` -> `{discourse.*}`). Write side stays where it belongs: kernel's `discourse_post_reply` (idempotency, HITL propose-mode, 429 respect). |
| [**`temple`**](plugins/temple/README.md) | **The Temple of memory & reincarnation** (v2.0.0): the pride's long-term memory over ONE dumb four-op carrier contract (put / scan / forget / ping) with the backend of the user's choice — **sqlite** (default, FTS5 file, zero deps), **discourse** (the v1.x legacy carrier, behavior preserved) or **remote** (any endpoint you trust, Bearer, fail-closed). Ranking (0.65·text-match + 0.35·recency) lives in the plugin — the same data recalls in the same order on every carrier. The rituals: **Reincarnation** (`temple_snapshot` freezes an agent's PRIMARY memory into the Vow-protected vault, TGID-stamped; `temple_reincarnate` resets the agent — and `all_aiki:true` every AIKI under an AIA leader — with double confirm + HITL, the old life archived, never destroyed), **Forgetting**, **Pyre** (secure erase), **Sleep** (`temple_consolidate`), **Warden** (`temple_verify`, checksum quarantine), **Confession**, **Chronicle**, **Invocation** (`temple_recall`), **Offering** (`temple_gift`), **Lineage**, **Repentance** (`temple_amend`), **Vigil**, **Wanderer** (TTL), **Patrol**. The full v1.x privacy surface preserved: DLP, injection screening, private/agent_category/shared modes, HITL-gated export/import/shared writes. Standalone-memory-server ready (`TEMPLE_REMOTE_API.md`, `examples/temple_remote_ref.py`, `temple_client.py`). Ships disabled. |

---

## Code hosting

| Plugin | Version | What it does |
|---|---|---|
| [**`tarelgo-github`**](plugins/tarelgo-github/README.md) | v1.0.0 | The pride on GitHub: `gh_repo_get`, `gh_file_read`, `gh_branch_list/create`, `gh_commit_file` (one-file push), `gh_pr_create/list/comment/merge`, `gh_issue_create/list/comment/close`, `gh_release_create/list`, `gh_search` (repos/issues/code). Single host allowlist (`api.github.com`), fine-grained PAT in secrets, `User-Agent: TarelGo-AIA/<ver>` on every call. Signed webhooks IN (`x-hub-signature-256` fail-closed, delivery dedupe) hand off issues/PRs/pushes/releases into REAL kernel tasks with `{{gh_*}}` placeholders. |

---

## Onboarding & composition

| Plugin | Version | What it does |
|---|---|---|
| [**`service-onboarder`**](plugins/service-onboarder/README.md) | v1.0 | Registration checklists for GitHub, Telegram bots, Discord bots, Notion, Google Cloud, SMTP, Mastodon, Bluesky, OpenAI, Anthropic and Discourse (official URLs and steps only — no plugin ever fills signup forms). `onboard_verify` checks freshly pasted token against service's OFFICIAL whoami endpoint before any publisher trusts it. Token scrubbed from every error and never lands in facts or bell — result names the ACCOUNT. |
| [**`task-composer`**](plugins/task-composer/README.md) | v1.0 | Prompt-plugin for creating complex tasks: `compose_guide` emits versioned composer prompt (house contract for drafting plans as ONE JSON action tree), LLM drafts, `compose_validate` checks draft against frozen kernel tree contract (ops, guards, conditions, depth/step caps, `wait_approval` REQUIRED before side effects), `compose_submit` turns approved plan into REAL kernel task for named agent. LLM proposes; plugin disposes. |
| [**`tarelgo-desk`**](plugins/tarelgo-desk/README.md) | v1.0.0 | **The agent's coding desk** — where an external coding agent (Z.ai) moves IN: the address book (repos/paths/services as stable slugs with urls, branches, notes; a bundled TarelGo project map installs on first load, admin edits always win), the per-project devlog (JSONL, retention-capped), handoff briefs saved before stopping and `desk_recall` that loads a fresh session back into full context. Data only — no network, no secrets, fs-jailed; refs to repos stay data, the hands remain `tarelgo-github`/`files-io`. Signature `tarelgo:desk:v1`, events `custom.tarelgo.desk.*`. |
| [**`plugin-forge`**](plugins/plugin-forge/README.md) | v1.0.0 | **TarelGo Forge** — the visual plugin constructor (the Smithy of the Pride): drag-and-drop canvas (vanilla JS + SVG, served by the kernel at `/forge` under the hidden panel) turns a block graph into a ready package — plugin.yaml, main.py with hook skeletons, SKILL.md in `tarelgo-skill/1.0` format, tests, LICENSE, sha256 MANIFEST.json. Graph is DATA: Jinja2-only generation, no eval, path traversal impossible by construction, reachable `side_effect` without `wait_approval` is a validation ERROR (auto-HITL), prompt-injection screening on text fields, Install into `plugins/` is a privileged admin switch (default off, always audited). Action surface: `forge_validate`, `forge_generate` (fs-jailed). Trail button exports `tarelgo-trail/1.0`. Kill switch `TARELGO_FORGE=0`. |

---

## Observability

| Plugin | Version | What it does |
|---|---|---|
| [**`tarelgo-logs`**](plugins/tarelgo-logs/README.md) | v1.2.1 | Pride's flight recorder: ONE rotated JSONL stream holding explicit tree events AND automatic kernel event bus capture (every LLM call with provider/tokens/duration, every tool/action call, failures/blocks, every HITL approval, NEURO chat messages, plugin lifecycle). Rotations since v1.2.1 are ARCHIVED, not deleted. Trees write milestones with `log_event` / `log_mark` and read the MIXED stream back with `log_tail` / `log_search` (substring + filters + context — "the whole story of run 42") / `log_stats` / `log_digest` (daily self-report) / `log_export` (snapshot outside rotation) / `log_health` (one-glance self-check) / `log_wipe` (archive, then clean). Greppable on the VPS with jq. |
| [**`diagnostics-station`**](plugins/diagnostics-station/README.md) | v1.0.0 | Station / Radar — the address book of LLM providers and persistent connections, server-browser style: a sortable, filterable table of endpoints (free / paid / self-hosted / ru / cn / global), color-coded statuses (ok / degraded / down / auth_failed / rate_limited), smart economical pings (per-endpoint interval + daily cap + parallelism cap + backoff + stop-crane), ping history and JSONL export. Extends `net-doctor` (`llm_ping`) and `tarelgo-logs` without touching diagnostics-dashboard. Secrets stay as `api_key_ref` links — values never enter the book. |

---

## Protocol

| Plugin | Version | What it does |
|---|---|---|
| [**`mcp-bridge`**](plugins/mcp-bridge/README.md) | v1.1 | **MCP native**: connect any Model Context Protocol server over Streamable HTTP (url entries) or spawn a LOCAL MCP server over stdio (command entries — argv, no shell, minimal env). Its tools become tree actions (`mcp_ping` / `mcp_tools` / `mcp_call`), results land in run variables; crashed stdio process respawns on next call. |

| [**`tarelgo-hub`**](plugins/tarelgo-hub/README.md) | v0.9.0 | **The TarelGo Federation Hub** (Pro, AIA 2.0.0 / R2): join handshake (hello -> challenge -> proof -> terms -> accept -> certificate), signed envelopes with replay protection, versioned discovery with ETag polling, clone detection with the Hub arbiter, rate limits (join 10/min, verify 60/min, discovery 2/min) and the `hub.*` action surface. Ships INSTALLED and DISABLED (TGF): since 1.2.0 the federation core IS the kernel, so the plugin loads and enables like any other (`FEDERATION_CORE_PLUGINS` gate removed) — still default-off, nothing dials out until you flip it on. |
| [**`ways-pro`**](plugins/ways-pro/README.md) | v0.9.0 | **TarelGo Ways Pro** (Pro, AIA 2.0.0 / R3): the Ways Hub router — named LLM routes with Fernet-stored keys, per-agent bindings and failover chains on the `provider_select` decision point (API 2.1), OAuth 2.1 + PKCE (S256) for external `tgw_` clients, API keys with kid/jkt + reuse detection, sandboxed external providers, the federated LLM route as an OpenAI-compatible endpoint, `via=direct|gate_ai_proxy` (Ecosystem Connector). Ships INSTALLED and DISABLED (TGF): since 1.2.0 it enables like any other plugin (`FEDERATION_CORE_PLUGINS` gate removed) — still default-off; until enabled `provider_select` stays silent (the built-in OR-chain answers). |

---

## Reference

| Plugin | What it does |
|---|---|
| [**`example-hello`**](plugins/example-hello/README.md) | Minimal reference skeleton for plugin authors. Ships disabled. |