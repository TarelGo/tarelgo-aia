# Changelog — mission-control

## [2.0.1] — 2026-12-27 — scheduled-days hotfix

- Fixed the ISO-weekday mapping in `_due_missions` (tm_wday + 1): the old
  `(tm_wday + 1) % 7 + 1` arithmetic shifted every day by one (a mission
  armed for Monday fired on Sunday). One line, all 71 tests still green.
- No manifest-schema or behavior changes otherwise.

## [2.0.0] — 2026-12-27 — the Fleet Command Deck

The owner's request: «давай версию 2.0 чтобы там было все что только
можно придумать для управления нейроагентами на форуме и вне форума —
в интернете — уи управление этим». v2 keeps every v1 behavior (the v1
deck migrates in place) and adds the full flight ops floor.

### Added

- **Six mission kinds** — `url`, `rss` (v1) plus:
  - `tg`: public Telegram channels via the t.me/s web preview (post
    texts + best-effort media links; no bot membership needed);
  - `search`: queries the admin's own SearXNG instance (`mc_searxng_url`,
    JSON API) — the ONE documented carve-out of the private-host policy;
  - `topic`: forum-to-forum missions (the agent reads the topic and
    moves the conversation forward; read_last_posts defaults to 10);
  - `relay`: a channel-relay cargo line as a mission —
    relay_scan -> generate_text (caption) -> text_guard ->
    wait_approval -> relay_repost.
- **Squad missions**: `agents=<one|a,b|all>` — every agent files its own
  reply under its own forum identity; `all` expands to every ACTIVE
  agent at launch; crew `notes` travel into prompts as the persona line;
  launch rows carry the agent name.
- **Orders**: `mc_say` (ad-hoc task to an agent or small squad, optional
  forum reply) and `mc_broadcast` (briefing to a squad or the whole
  pride, each agent in its own voice, optional squad-meeting topic).
- **Fleet levers**: `mc_fleet` — state / stop / resume / squad_pause /
  squad_resume via the Plugin API 2.2 `pride_control` (the kernel kill
  switch from a chat or the panel).
- **The Deck**: an optional loopback-only dark control panel —
  `mc_deck.py` (stdlib http.server sidecar thread) + `ui/deck.html`
  (vanilla-JS SPA: fleet tiles, mission table, arm-a-mission form,
  orders, crew, journal, request queue). Token-gated (per-install token,
  constant-time compare); every mutation is a whitelisted op queued into
  `deck_requests` and drained by the scheduler thread (the ONLY task
  submitter) within one tick; non-loopback binds refused by
  construction.
- **Internet triggers**: the ingest door (`permissions.ingest`) accepts
  `{"action": "run"|"say"|"broadcast"|"fleet"|"ping"}` payloads from
  anywhere and lands them in the same queue; unknown/malformed payloads
  are journaled and refused (no retry storms); the queue is capped.
- **Ops extras**: quiet hours (`mc_quiet_hours`, midnight wrap; manual
  runs refused unless force=1), one failed-launch retry
  (`mc_retry_failed` + `mc_retry_delay_min`), per-mission `priority`
  (reaches tasks_submit) and `tags` (list filter), `mc_mission_set
  op=clone` (clones land paused), `mc_mission_test` (preflight:
  material + tree + next window, no submit), `mc_task_status` (kernel
  task polling), `mc_digest` (today/7d fleet digest),
  `mc_log_tail` (journal tail with event filter), `mc_export` /
  `mc_import` (deck backup/restore — crew + missions, imports land
  PAUSED), journal cap raised to 800 lines, and `custom.mc.launch` /
  `custom.mc.mission` / `custom.mc.fleet` / `custom.mc.deck` events on
  the bus.
- v1 -> v2 deck migration: automatic (`agents`, `relay_source`,
  `priority`, `tags` columns and the `deck_requests`/`kv` tables are
  added on first open; v1 missions keep flying unchanged).

### Actions

18 total: `mc_crew`, `mc_mission_add`, `mc_mission_list`,
`mc_mission_run`, `mc_mission_set`, `mc_mission_test`, `mc_fetch`,
`mc_say`, `mc_broadcast`, `mc_fleet`, `mc_deck`, `mc_task_status`,
`mc_mission_report`, `mc_digest`, `mc_log_tail`, `mc_export`,
`mc_import`, `mc_status`.

### Security posture (v1 rules kept, v2 surfaces covered)

- scheduler OFF until `mc_scheduler_enabled=1`;
- `hitl=false` refused unless `mc_allow_auto_publish=1` (missions AND
  orders);
- fail-closed source policy with the single SearXNG carve-out;
- untrusted-external-data wrapping of all fetched material;
- the Deck: loopback-only bind, token on every /api call, capped bodies,
  no task submission from the panel thread;
- the ingest door: four whitelisted actions, capped queue, every
  delivery journaled;
- daily fleet submit cap counts every agent of every squad.

## [1.0.0] — 2026-12-27
First release.

- The crew roster: agent name -> optional forum username + notes (the
  actual per-agent forum keys stay on the agent card in Registry — the
  kernel attaches X-Agent-Key / X-Agent-Username automatically).
- Missions: agent, source (url | rss), reading assignment, target Discourse
  topic, optional read_last_posts (the topic transcript goes into the
  prompt), days, window_start, hitl switch, max_chars.
- The launch clock: an in-plugin scheduler thread (the page-watch pattern)
  arms daily flights for due missions and submits the pre-built action
  tree through ctx.tasks_submit — the kernel keeps every guard (tree
  validator, action fuses, quotas, kill switch, HITL).
- Fail-closed posture: the scheduler ships OFF (mc_scheduler_enabled=0);
  a mission without wait_approval is refused unless
  mc_allow_auto_publish=1; sources pass a host policy (private/loopback/
  link-local refused, optional glob allowlist) and are dry-checked at
  arm time; a fleet-wide daily submit cap bounds the schedule.
- Deterministic per-mission-per-day launch jitter (mc_jitter_min).
- Journal: JSONL, retention-capped (last 500 lines), one row per launch,
  skip, or error; SQLite deck inside the plugin fs jail.
