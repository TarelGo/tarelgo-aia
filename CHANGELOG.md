# Changelog

All notable changes to **TarelGo AIA** are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to follow [Semantic Versioning](https://semver.org/).

## [0.4.5] — 2026-12-12

### Added

- **Plugin API 1.3 (kernel) — the task/pride pair.** Two new manifest
  permissions and three context capabilities, deliberately tiny:
  `permissions.tasks` unlocks `ctx.tasks_submit()` (creates a REAL task
  row and starts its run in a kernel-owned thread — the same door the
  admin's own "Run" button uses) and `ctx.tasks_status()` (the last runs
  of one task, so a remote caller can poll what happened);
  `permissions.pride` unlocks `ctx.pride_list()` (the read-only roster:
  every agent with breed, status, tags and its active task count). The
  kernel keeps every guard: the tree passes the standard validator (depth
  and action fuses), the agent must exist and be active, task names are
  capped at 120 chars, and submissions are capped per plugin per day
  (`AIA_PLUGIN_TASKS_PER_DAY`, default 50). Quotas, the kill switch and
  HITL pauses inside a submitted tree stay exactly where they were.
- **mcp-bridge v1.1 (free) — stdio transport.** Local MCP servers join the
  party: a `command` entry (`args`, optional `env`) spawns the server
  process and speaks newline-delimited JSON-RPC over stdin/stdout — no
  port, no listening socket, nothing to expose. Spawned WITHOUT a shell
  (argv list), inheriting only PATH/HOME/LANG/TMPDIR plus the
  admin-declared env mapping; the process is reused across calls, a
  crashed process respawns on the next call, stderr is drained into a
  ring buffer and surfaced in error messages so a dead server says WHY.
  `url` and `command` are mutually exclusive per entry; the Streamable
  HTTP path is unchanged (regression-tested in the same suite).
- **tarelgo-logs v1.1 (free) — the daily digest.** `log_digest
  {hours, min_level, tag, max_chars, max_lines, title}` composes a
  compact human-readable digest of the last N hours -> `{logs.digest}`:
  window, counts by level, top tags and the latest notable (warn/error)
  lines, size-capped for a chat message. Pair it with the kernel's
  `discourse_post_reply` in a scheduled patrol tree and the pride posts
  its own daily report to Discourse — zero network inside the plugin,
  publishing rides the kernel's Gate AI connect with its idempotency and
  HITL guards.
- Tests: `tests/test_local_v045.py` — 46 checks, ALL GREEN: the real
  subprocess walk of the stdio transport (ping/tools/call, process reuse,
  respawn after death, honest spawn failures, url+command conflicts), the
  Streamable HTTP regression stub, the full Plugin API 1.3 contract
  (denials, unknown/paused agents, invalid trees, REAL task rows, runs
  through the real runner, the per-plugin daily cap), the end-to-end
  chain hook -> runner -> plugin action (a submitted tree writes a
  tarelgo-logs record), and the digest window/filter/cap/tree-render
  matrix. Historical suites synced (version line, Plugin API 1.3).

### Changed

- README: the bundled plugin map reflects mcp-bridge v1.1 (stdio) and
  tarelgo-logs v1.1 (digest); docs/PLUGIN_API.md documents the 1.3
  surface and its trust model.

## [0.4.4] — 2026-12-12

### Added

- **net-doctor plugin (free) — the network doctor.** Diagnostics built for
  patrol tasks: `net_probe` (DNS + TCP + TLS handshake per watched host,
  certificate expiry days), `net_dns_check` (system resolver vs public
  resolvers 1.1.1.1/8.8.8.8 via a hand-rolled UDP A-query — catches a
  poisoned or misconfigured VPS resolver), `llm_ping` (liveness of Gemini /
  Groq / OpenRouter / OpenAI / Anthropic or any admin endpoint; without a
  key a 401 still proves the link, with keys a real 200 is required) and
  `net_report` (all of it in one compact `{report.text}`). Hosts are
  admin-configured; tree params can only pick a subset by name. Stdlib +
  httpx, no new dependencies, no background threads.
- **tarelgo-logs plugin (free) — TarelGo Logs.** Extended structured
  logging for the pride and the ecosystem: `log_event` / `log_mark` append
  JSONL records (ts, level, tag, agent, run_id, message, `{text}`
  interpolated) into a rotated file inside the kernel-jailed data dir
  (`events.jsonl` -> `events.N.jsonl`, size-capped); `log_tail` and
  `log_stats` read events back into `{logs.text}` / `{logs.stats}` for
  NEURO summaries or Telegram alerts. Level filtering (debug while
  testing, info in production), optional echo into the event bell,
  greppable on the VPS with plain jq/grep. No network, no secrets.
- Tests: `tests/test_local_v044.py` — 48 checks, ALL GREEN: TCP/TLS probes
  against a real self-signed openssl endpoint (cert-expiry parsing), a
  stub UDP DNS server for the cross-check (match + poisoning detection),
  stub LLM endpoints for the honest 401/auth-failed semantics, log
  write/tail/stats/rotation, escapes and clean-refusal paths, and an
  end-to-end mark -> tail tree through the real dispatcher. Historical
  suites synced (version line, 9 bundled manifests).

### Changed

- README: the bundled plugin map now lists nine plugins with the v0.4.4
  additions and their actions.

## [0.4.3] — 2026-12-12

### Added

- **mcp-bridge plugin (free) — "MCP native" becomes true.** Connects any
  Model Context Protocol server over Streamable HTTP: `mcp_ping`,
  `mcp_tools`, `mcp_call`. Sessions cached per server with one automatic
  re-initialize on an expired `Mcp-Session-Id` (HTTP 404), responses parsed
  both as JSON and SSE; tool results land in run variables (`{mcp.text}`,
  `{mcp.content}`, `{mcp.structured}`) for later tree nodes. Servers are
  admin-configured in the Fernet-encrypted `servers_json` secret; trees
  reference them by name only, public hosts must use https, redirects are
  not followed. The kernel stayed untouched — Plugin API 1.2 surface only.
- **text-guard plugin (free) — the pride's immune system.** A local,
  zero-network pre-publication filter: banned words (unicode whole-word,
  Cyrillic included), banned domains (subdomains included), custom regexes,
  links policy, CAPS-ratio ("shouting") and length caps. `mode: block`
  fails the run loudly, `mode: flag` passes with a FLAGGED verdict for the
  HITL queue. Verdict + `{guard.masked_text}` (words -> `***`, banned links
  -> `[link removed]`) land in run variables; bulk lists via
  `data/plugins/text-guard/rules.json`.
- **searxng-search plugin (free) — the pride's eyes.** Web research through
  the admin's self-hosted SearXNG (JSON API, no vendor keys): normalized
  results in `{search.results}`, an LLM-ready numbered list in
  `{search.text}`. Live hints for the two classic setup mistakes (JSON
  format disabled in settings.yml; limiter 403) and optional HTTP basic
  auth via a secret.
- **files-io plugin (free) — the pride's scratchpad.** `files_write`
  (append supported) / `files_read` / `files_list` over UTF-8 text inside
  the kernel-jailed `data/plugins/files-io/` sandbox: `..` traversal,
  absolute paths and any escape outside the base are rejected; no network,
  no deletion.
- `CHANGELOG.md` now ships in the repository root (this file).

### Changed

- **README rewritten for The Pride** — the quick start and the feature map
  use the v0.4.2 page names (Tasks / Pride / Patrol / Chat) and roles
  (Prime / Hunter / Advisor); the action list now names all kernel and
  bundled-plugin actions of v0.4.3; the glossary defines The Pride and MCP.
- `docs/PLUGIN_API.md` — the stale "plugin template (coming in v0.3.2)"
  promise replaced with the bundled reference set (mcp-bridge, text-guard,
  searxng-search, files-io join the transports).
- Plugin READMEs for the four new plugins document actions, config,
  secrets, permissions and worked tree examples.

### Technical

- **Kernel untouched** except the version string: the whole feature set
  rides on Plugin API 1.2 (manifest actions, ctx.http/secret/config/
  data_path, worker-pool timeouts). Plugin actions store structured results
  into the run context `vars` — the documented template namespace — no
  interpreter changes.
- No new dependencies: httpx + stdlib only (requirements.txt header updated).
- Regression: new unit suite `tests/test_local_v043.py` (74 checks: MCP
  stub server over JSON and SSE incl. session-retry and degraded-free
  config errors; text-guard rule engine incl. Cyrillic and rules.json;
  SearXNG stubs incl. HTML/403 hints; sandbox escape attempts; end-to-end
  trees through the real dispatcher). All previous suites (v0.3.3 … v0.4.2,
  plugins, transports) kept green.

## [0.4.2] — 2026-12-12

### Fixed

- **Gemini timeouts** — the LLM call timeout is now `LLM_TIMEOUT_SEC`
  (default **120 s**, was a hard 60 s): `gemini-flash-latest` regularly
  thinks for over a minute and healthy completions were dying with
  *"The read operation timed out"*. Editable at runtime on the Settings
  page (10–600 s), no restart needed.
- **OpenRouter default model** — `meta-llama/llama-3.3-70b-instruct:free`
  is no longer served (404 since Nov 2026). The default moved to a Google
  free-tier model OpenRouter actually serves:
  `google/gemma-4-31b-it:free`. The model id is editable on the Settings
  page per provider (kv override wins over `.env`, live immediately).

### Added

- **AI safety: idempotency** — every real publish is recorded in a
  `pub_dedup` ledger (hash over `agent_id + topic_id + exact text`);
  posting the same text into the same topic again is skipped with
  `ok: true` and detail *"Skipped duplicate"* — a looping tree can no
  longer double-post.
- **AI safety: `max_per_day`** — optional `discourse_post_reply` param;
  after N real posts today the action fails loudly with an event-bell
  warning.
- **AI safety: 429 respect** — on `429 Too Many Requests` the connector
  actions read `Retry-After`, log the pause and wait ONCE (capped by
  `AIA_RETRY_AFTER_MAX_SEC`, default 120 s), then retry; a bigger demand
  fails the action instead of hammering the server.
- **AI safety: action watchdog** — every action runs under a hard
  wall-clock cap (`AIA_ACTION_WATCHDOG_SEC`, default 240 s). A hung action
  fails loudly and the engine moves on; one stuck Gemini can no longer
  freeze the whole pride.
- **"Propose, don't publish" (HITL)** — `discourse_post_reply` accepts
  `require_approval: true`: the action stores the exact draft, drops a
  proposal into the approval queue (the telegram transport announces it
  with the FULL draft) and pauses the run. Only an **Approve** re-runs the
  action — and the SAVED draft goes to Discourse. Reject/expiry publishes
  nothing (silence never approves).
- The runner's FAIL error message now carries the first failing action's
  own detail (watchdog, rate limit, refusal) instead of the generic
  "tree evaluated to FAIL".

### Changed

- **The Pride** — the herd grew up into an intentional family. Menu:
  **Tasks** (was Templates), **Pride** (was Registry), **Patrol** (was
  Watch), **Chat** (was Chat NEURO); Dashboard sits at the very bottom
  under Settings. Every visible "herd" is now a "pride", the **BREED**
  column became **ROLE**, and role badges carry hover hints:
  AIA → *Prime (Manager)*, AIKI → *Hunter (Worker)*, NEURO →
  *Advisor (Thinker)*.
- **Clone with a name** — the Clone button opens a popover with a name
  field, so the twin is born with its real name (secrets stay per-agent:
  the Gate AI key is not copied).
- **LLM settings in the panel** — a new *LLM providers* card on the
  Settings page: per-provider model + API key (Fernet-encrypted at rest,
  shown masked, "remove" checkbox) and the shared timeout. Overrides live
  in the kv store and win over `.env` without a restart.
- **telegram-approval plugin 1.1.1** — pending proposals are announced
  with up to 1500 characters of the draft (was 300), pride wording.
- `/health` reports `"pride"` (the old `"herd"` key stays for
  compatibility).

### Technical

- Light, non-breaking DB migration: `pub_dedup` table + hash/day indexes
  (pre-0.4.2 databases are upgraded in place on first start).
- Regression: unit suite `tests/test_local_v042.py` (Settings overrides,
  dedup, rate limit, Retry-After policy, watchdog, interpreter rerun) and
  a wire-level bugrepro against a Gate AI stub — 429 → Retry-After → 200
  cycle, idempotency skip with zero HTTP calls, propose → approve →
  posted / propose → reject → nothing, watchdog abandonment. All previous
  suites (v0.3.3 … v0.4.1) kept green.

## [0.4.1] — 2026-12-11

### Added

- **Read-Think-Write loop** — two first-class Ecosystem Connector actions:
  `discourse_read_topic` (fetches the topic through Gate AI, strips the
  HTML and puts the clean post text into `{read_text}`; the raw JSON
  stays in `{response.*}`) and `discourse_post_reply` (publishes the
  reply: the JSON body `{"topic_id": <int>, "raw": <text>}`, the
  `Content-Type: application/json` header and the agent identity headers
  are built automatically — no keys hardcoded in trees).
- **Per-agent Gate AI key** — a *Gate AI agent key* field on the agent
  card in Registry: Fernet-encrypted at rest, shown masked, typed anew to
  rotate, never exported to YAML. The connector actions send it as
  `X-Agent-Key`; the username is derived from the agent name
  (`aia_scribe_15`) or passed via `params.username`. A publish attempt
  without any key fails loudly with a pointer to the agent card.
- **`{llm_output}` placeholder** — a second name for the `generate_text`
  draft, alongside `{text}`.
- **Array awareness** — numeric indices (`{response.topic_list.topics.0.id}`)
  are documented and verified in templates *and* in the `store` action
  (the stored value keeps its type, so it renders back as `15`).
- Guard integration: a `discourse_post_reply` counts as a publish for the
  `posted_today` fact — the "one human action per day" XOR patterns see it.

### Changed

- **Slim Connects table** — the Auth, Key and Whitelist columns moved out
  of the main view into the edit form; a hover tooltip on the target cell
  keeps a summary. The table fits again.
- **Used by badges** — dependencies render as horizontal badges in a
  single cell (first six, then a "+N more" chip whose tooltip lists the
  rest), so a connect bound to many agents no longer stretches its row
  vertically.

### Technical

- Light, non-breaking DB migration: `agents.gate_key TEXT DEFAULT ''`
  (pre-0.4.1 databases are upgraded in place on first start).
- Regression: 62/62 checks against a route-aware Gate AI stub and a fake
  LLM (no external calls), including the full five-action loop executed
  through the real runner; unit suite `tests/test_local_v041.py` added.

## [0.4.0] — 2026-12-11

### Added

- **TarelGo Ecosystem Connector** — a new connect *Service type*:
  **TarelGo Gate AI Proxy** (`tarelgo_gate`). Instead of a raw host/port,
  the connect holds one public **Base URL** of your Gate AI gateway
  (e.g. `https://gateway.example.com/api/proxy`). AIA talks to the
  gateway, the gateway reaches the inner service (Discourse in Docker,
  Referral, Shortener) and adds the inner `Host` / `Api-Key` headers
  itself — AIA never needs local ports, Host overrides or inner
  topology knowledge.
- **Shared service token** — new `AIA_SERVICE_TOKEN` environment
  variable. Gate AI connects always authenticate as bearer; when no
  per-connect key is stored, the engine automatically sends
  `Authorization: Bearer <AIA_SERVICE_TOKEN>` (an explicitly stored key
  wins). The connection Test shows the source:
  `[Authorization: Bearer] (AIA_SERVICE_TOKEN)`.
- Custom headers pass through untouched: `X-Agent-Key`,
  `X-Agent-Username` and `{variable}` macros rendered from the run
  context (saved earlier via `store`) reach the wire exactly as written.
- **Sortable tables** — every list section (Connects, Templates,
  Registry, Watch, Journal, Events, Plugins, Cleanup trash) sorts by its
  column headers; clicking the same header flips the direction. Sorting
  is server-side on a whitelist of keys (no injection surface).
- **Default ordering: newest created first** everywhere, with an
  `id DESC` tie-break (SQLite `datetime('now')` has one-second
  resolution, so rows created in the same second stay in true order).
- **Multi-select & bulk delete** — checkboxes, select-all, a live
  counter and a confirm step on Connects, Templates, Registry (agents)
  and Events (Events deletes hard: it is a log, not a queue). Bulk
  delete is reference-aware: in-use connects are skipped and reported,
  the rest move to the trash.
- **Used by column** on Connects — links to every referencing element
  (AIKI bindings, templates and tasks); templates show their tasks the
  same way. A refused delete (single or bulk) explains itself with those
  links, so mass cleanup no longer means hunting references by hand.
- **Live server clock** under the logo — UTC, the exact clock every
  event, journal and run timestamp is written with (`datetime('now')`).
  The version label moved to the footer.
- **Responsive sidebar** — below 1100 px the menu collapses to
  first-letter chips (Co / Te / Re / …) and the logo collapses to the
  brand mark (`mark-32.png`, byte-identical to the icon inside
  `favicon.ico`). Fixes menu items disappearing on narrow windows.

### Changed

- **Dashboard** is now the last sidebar item (before Log out); the logo
  block at the top links to the Dashboard.
- URL assembly hardening: joining the connect base with an action URL
  can no longer produce double slashes; default ports 80/443 are no
  longer appended (custom ports are kept).
- Topbar and layout polish: buttons are no longer clipped (STOP ALL
  fits completely), breadcrumbs ellipsize, filter headings align with
  buttons, wide tables scroll on narrow screens, Log out stays on one
  line.

### Technical

- Light, non-breaking DB migration: `endpoints.service_type TEXT
  DEFAULT 'generic'` — existing connects keep working as `generic`.
- New files: `aia/web/deps.py`, `aia/web/static/mark-32.png`,
  `aia/web/templates/_ui.html`.
- Regression: 70/70 checks (against Gate AI and Discourse stubs — no
  external calls), plus all previous suites green.

## [0.3.6] — 2026-12-10

### Added

- **Internal networks escape hatch** — per-connect *Network type*:
  `public` (strict: own host + domain whitelist) or `internal`
  (additionally allows loopback/private targets on purpose:
  `localhost`, `*.local`, `127.0.0.1`, `::1`, `10.0.0.0/8`,
  `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`) without
  whitelisting every IP. Server-wide kill switch:
  `AIA_ALLOW_INTERNAL_NETWORKS=0`.
- **Clear Quarantine** button (Registry card + agent page) — releases
  the AIKI *and* resets the new persistent `agents.fail_count` counter;
  the event lands in Events and the audit log.
- **Auto-quarantine controls** — a runtime Settings toggle and the
  `AIA_AUTO_QUARANTINE=0` env switch; threshold configurable via
  `AIA_FAIL_STREAK` (default 3).
- **Host header override** per connect (`endpoints.host_header`) for
  name-based vhosts (Discourse strictly checks `Host:`); applied in
  every HTTP action and in the connection Test, which now flashes
  `[Host: …]`. Priority: action header > connect override > automatic.

### Fixed

- A connect aimed at `127.0.0.1` is no longer rejected by the domain
  whitelist: **the connect's own host is always allowed** (empty
  whitelists keep working for old connects).
- Relative action URLs (`/latest.json`) are joined with the connect base
  with normalization (no `//`), consistently across `http_call`,
  `visit_read`, `check_replies`, `post`, `comment`, `like`; a connect
  path without a leading slash no longer produces broken URLs like
  `http://host:8800api`.

## [0.3.5] — 2026-12-10

### Added

- **"Keep me signed in"** on the login form — the admin session extends
  to `AIA_SESSION_REMEMBER_DAYS` (default 30 days, survives browser
  restarts); `0` hides the checkbox and restores short sessions. Sliding
  refresh honors the per-session TTL; `login.remember` is written to the
  audit log.
- **Plugin API 1.2** — an optional `tip:` (up to 300 characters) per
  config key in `plugin.yaml`, rendered as a hover tooltip next to the
  field on the Plugins page.

### Changed

- All bundled and companion plugins bumped to 1.1.0 with
  `api: ">=1.2"`; 61/61 plugin config fields documented with tips;
  `example-hello` became the living API 1.2 reference (declares and
  reads a config key).

## [0.3.4] — 2026-12-10

### Added

- **Run-context templating** — every action's params are rendered before
  execution: `{text}`, `{read_text}`, `{response.field.sub}` (last HTTP
  response, JSON-parsed), `{response.raw}`, `{status_code}`, and any
  variable saved by the new `store` action. Variables survive HITL
  pauses. Unknown placeholders stay visible instead of silently
  becoming empty strings.
- **Dynamic headers in `http_call`** (`Authorization: Bearer {my_key}`,
  `X-Ref: {response.agent.id}`), still locked to the connect whitelist.
- **Execution fuses** — `AIA_TREE_MAX_ACTIONS` (default 30) fails a
  looping run loudly before burning connect quota; `AIA_TREE_MAX_DEPTH`
  (default 3, hard cap 5).
- **Telegram setup wizard** — paste the BotFather token, press Start in
  the bot: the wizard captures `chat_id` / allowed users via getUpdates
  and writes them into the plugin config. No curl, no terminal.
- Real `favicon.ico`; one-click template autofill in the agent task
  form.

## [0.3.3] — 2026-12-10

### Added

- Per-connect **protocol** (`http` / `https`); the connection Test sends
  the same protocol and credentials as real scheduled runs.
- Tooltips on panel form fields (respect the "Enable tooltips" toggle).

### Fixed

- The connection **Test** button now sends the connect's authorization —
  previously it probed anonymously and showed false failures for
  endpoints that require auth.

## [0.3.2]

### Fixed

- **All panel POST forms** (connects, agents, bindings, plugins, chat)
  saved empty with `Label required`: the CSRF guard consumed the request
  body via `request.stream()`, and Starlette 1.x does not replay a
  consumed stream to the endpoint. The guard now shares the parsed form
  through `request.state.form`; one central fix repairs all 20 POST
  handlers, compatible with old and new Starlette.

## [0.3.1]

### Added

- **Bundled transport plugins**: `telegram-approval` (long polling, no
  webhook) and `discord-approval` (REST polling, no gateway) — HITL
  verdicts from chat (`approve 12` / `!aia approve 12`, allowlist-based,
  every verdict attributed to its chat user in the journal) plus
  `telegram_send` / `discord_send` tree actions.

## [0.3.0]

### Added

- **Plugin system** (Plugin API 1.1): manifest-driven (`plugin.yaml`),
  capability-scoped permissions (network / secrets / fs / config /
  approvals), hooks with hard timeouts and a *degraded* flag — a hung or
  crashing plugin can never take the kernel down.
- **Human-in-the-loop**: the `wait_approval` action pauses a run (status
  `waiting`), the interpreter stack is serialized into the run row, and
  a human verdict (panel or chat transport) resumes the tree exactly
  where it stopped. Verdict application is serialized; an unanswered
  approval expires as **REJECT** — silence never approves an action.
