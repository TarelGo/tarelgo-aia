# Changelog — aiki-hands

## 1.0.0 (2026-12-27)

Initial release — the desktop hands of the pride.

- **Templates**: strict step schema (move | click | drag | scroll | tap |
  text | wait | shot | loop), fail-closed validation, per-template fail
  policy (stop | continue | retry), screenshot sampling (shot_every),
  tags, notes, versioning, clone, export/import, preflight
  (ah_template_test with a bridge dry-check).
- **Runner**: serial FIFO runs (one desktop = one mouse), pause / resume /
  cancel between steps, cursor-based resume after restarts (the mouse
  never jumps unattended), per-step results with timings, screenshots in
  the fs jail with size cap + retention.
- **Scheduler**: daily window (ISO days + HH:MM) or interval mode,
  fleet-wide and per-template daily caps, fleet kill-switch aware,
  fail-closed (idle until ah_scheduler_enabled=1).
- **Bridge**: hands_bridge.py — stdlib HTTP sidecar with pyautogui,
  token-gated (constant-time), loopback by construction, step
  re-validation, coordinate clamping, server-side pacing, FAILSAFE corner
  abort, /api/screen probe, and the pynput RECORDER that turns real
  operator actions into a steps JSON.
- **Reports**: plain-text run report (outcome, per-step table, failures) ->
  journal + event bus + optional Discourse topic via a reporter agent
  kernel task (generate_text -> text_guard -> discourse_post_reply).
- **HITL**: ah_require_hitl=1 defers scheduled/deck launches behind kernel
  approvals (web-eye pattern; silence before the TTL is a REJECT).
- **Deck**: loopback-only dark control panel (ah_deck.py + ui/deck.html) —
  token-gated, ops queued into deck_requests and drained by the clock
  thread (the ONLY run creator besides explicit chat orders).
- **Observability**: ah_status one-glance state, ah_log_tail journal tail,
  6 event types on the bus, per-run step table.
- 16 actions, 19 config keys with tooltips, 1 secret, 6 events. Ships
  disabled.
