# Changelog — mission-control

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
