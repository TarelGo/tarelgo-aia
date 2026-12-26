# aiki-hands — the desktop hands of the pride for TarelGo AIA
**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
The AIKI already speak (adapters), already browse (web-eye), already fly missions
(mission-control). **aiki-hands closes the last gap: your own desktop.** Give a
template — mouse moves, clicks, drags, scrolls, key combos, typed text, waits,
screenshots, loops — and the agent repeats it step by step, then REPORTS: a
plain-text run report in the journal, on the event bus, and (optionally) filed
into a Discourse topic by a reporter agent. Record your own routine once with
the built-in recorder and let the AIKI repeat it forever. Thin kernel, thick
plugins — the kernel stays untouched.

| Action | What it does |
| --- | --- |
| `ah_template_add` | save a template: strict steps schema + schedule + fail policy |
| `ah_template_set` | edit / pause / resume / remove / clone (edit bumps the version) |
| `ah_template_list` / `ah_template_get` | inventory with run counters / full detail |
| `ah_template_test` | preflight: local validation + bridge dry-check, nothing moves |
| `ah_template_export` / `ah_template_import` | backup / restore (imports land paused) |
| `ah_run` | run a template NOW (manual trigger — no HITL gate) |
| `ah_runs` / `ah_run_status` | run inventory / one run with per-step results |
| `ah_run_control` | pause / resume / cancel a live run (lands between steps) |
| `ah_report` | the formatted report of a run or of the last runs of a template |
| `ah_bridge` | bridge probe: status / live ping / fetch a screenshot |
| `ah_deck` | the loopback-only dark control panel (status / token / open / start / stop) |
| `ah_status` | one-glance fleet state: scheduler, caps, queue, bridge, kill switch |
| `ah_log_tail` | tail of the hands journal with an event filter |

## Step types (strict schema — unknown fields are refused)

| Type | Fields | What the AIKI does |
| --- | --- | --- |
| `move` | `x, y, duration_ms?, relative?` | move the mouse (absolute or delta) |
| `click` | `x?, y?, button?, clicks?, duration_ms?` | left/right/middle, single/double/triple |
| `drag` | `x1, y1, x2, y2, button?, duration_ms?` | press-move-release |
| `scroll` | `dx, dy` | wheel (-30..30 clicks) |
| `tap` | `keys: "ctrl+s"` | key combo, 1..3 tokens |
| `text` | `text, interval_ms?` | type text (non-ASCII rides the clipboard) |
| `wait` | `ms` | sleep 10..300000 |
| `shot` | `label?` | screenshot into the fs jail |
| `loop` | `repeat, steps` | repeat a block 2..20 times (no nesting) |

Caps: 200 top-level steps per template, 600 expanded steps per run (a loop
that explodes is refused before the first move), text <= 500 chars, coords
int-bounded and clamped to the real screen at execution time.

## The bridge (one small sidecar on the desktop)

The kernel cannot move YOUR mouse — a separate desktop-side sidecar does the
touching. On the machine whose input should be driven (your PC, or the kernel
host when it has a desktop):

```bash
cd plugins/aiki-hands
pip install -r requirements-bridge.txt   # pyautogui, pillow, pyperclip, pynput
python hands_bridge.py                   # binds 127.0.0.1:8797, prints the token once
```

Store that token as the plugin secret `ah_bridge_token` (Plugins page ->
aiki-hands -> secrets). The bridge is token-gated ALWAYS, re-validates every
step (defense in depth), clamps coordinates, caps bodies (1 MB), paces steps
(150 ms server-side gap), and keeps the pyautogui **FAILSAFE** armed: slam the
mouse into a screen corner and the step aborts — the panic abort. Bridge on a
separate PC? Bind it there, expose it only through an SSH tunnel / VPN and set
`ah_bridge_allow_remote=1` (fail-closed by default: loopback only).

The recorder (pynput global listeners): `POST /api/record {"op":"start"}` — do
your routine — `{"op":"stop"}` returns a steps JSON (mouse moves throttled,
clicks, scrolls, key taps, typed text batched). Feed it into
`ah_template_add` with small manual cleanup — record once, the AIKI repeat.

## Safety model

- **Serial by construction** — one desktop, one mouse: runs execute one at a
  time (FIFO), so two templates can never fight over the cursor.
- **Kill-switch aware** — the fleet kill switch pauses launches AND freezes
  live runs between steps (the hands respect the pride).
- **Caps everywhere** — fleet-wide daily cap, per-template daily cap, step
  caps, screenshot size cap, screenshot file retention, deck queue cap.
- **Fail-closed config** — scheduler idle until `ah_scheduler_enabled=1`;
  bridge loopback-only until explicitly allowed; token always required.
- **HITL** — `ah_require_hitl=1` puts scheduled and deck-triggered launches
  behind kernel approvals; silence before the TTL is a REJECT. Manual
  `ah_run` stays immediate — it is already an explicit admin order.
- **No shell, no URLs, no app launching** — this bridge moves the mouse and
  presses keys; nothing else. Anything beyond needs a different threat model.
- **Attribution** — every run is journaled (who triggered it, every step,
  timings, screenshots) and every journal string names the template or run.

## Reporting ("потом отчитывалась")

Every finished run builds a plain-text report: outcome, per-step results with
timings, failures with reasons, screenshots taken. It lands in (1) the run
row (`ah_run_status`, `ah_report`), (2) the journal + `custom.aikihands.run`
on the event bus, (3) optionally a Discourse topic: set the template's
`report_topic_id` + `report_agent` (or the `ah_report_agent` default) and the
plugin submits the house tree — `generate_text` -> `text_guard` ->
`discourse_post_reply` — as a kernel task for that agent, exactly like
mission-control files mission reports.

## Quick start

```text
1. Start the bridge on the desktop, store the token as ah_bridge_token.
2. ah_bridge            -> confirm UP, screen size, failsafe ON.
3. ah_template_add name=hello-steps steps='[
     {"type":"move","x":100,"y":100},{"type":"click"},
     {"type":"text","text":"aiki was here"},
     {"type":"shot","label":"proof"}]'
4. ah_template_test template=hello-steps    (dry check, nothing moves)
5. ah_run template=hello-steps              (watch it happen)
6. ah_run_status run=1                      (per-step timings + report)
7. Add schedule_mode=daily days=1,2,3,4,5 window_start=09:00 and set
   ah_scheduler_enabled=1 — the AIKI repeat it every workday and file the
   report into your topic.
8. ah_deck_enabled=1 -> ah_deck op=open -> buttons instead of commands.
```

## Config keys (19)

`ah_bridge_url`, `ah_bridge_timeout_sec`, `ah_bridge_allow_remote`,
`ah_scheduler_enabled`, `ah_poll_tick_s`, `ah_default_days`,
`ah_default_window`, `ah_max_steps_per_template`, `ah_max_steps_per_run`,
`ah_max_runs_per_day`, `ah_step_pause_ms`, `ah_require_hitl`,
`ah_hitl_ttl_hours`, `ah_hitl_poll_interval`, `ah_report_agent`,
`ah_max_screenshot_kb`, `ah_max_shot_files`, `ah_deck_enabled`,
`ah_deck_port` — every key carries a tooltip in the manifest. Secret:
`ah_bridge_token`. Ships disabled (`default_on: false`).

## Files

```
plugins/aiki-hands/
├── plugin.yaml            manifest (16 actions, 6 events, 19 config keys)
├── plugin.py              the brain: templates, runner, scheduler, reports, HITL
├── ah_deck.py             loopback-only sidecar panel (mission-control deck pattern)
├── ui/deck.html           the dark SPA
├── hands_bridge.py        the desktop sidecar: pyautogui + pynput recorder
├── requirements-bridge.txt
├── examples/*.json        three ready importable templates (1920x1080 reference)
├── tests/                 offline suite (no kernel, no bridge needed)
├── LICENSE (MIT)
├── README.md
└── CHANGELOG.md
```

Example import (the examples/ blobs are export-shaped):

```text
ah_template_import json='{"kind":"aiki-hands-templates","templates":[ ... ]}'
```

## Contract

- **Plugin API 2.2** (`api: ">=2.2"`), stdlib-only plugin; the bridge is the
  only place with third-party deps (pyautogui / pillow / pyperclip / pynput).
- **Manifest-driven**, no monkey-patching, no `sys.path` tricks.
- **Attributable effects**: every journal line names the run/template/actor;
  typed text never appears in logs or reports (lengths only, web-eye rule).
- **MIT**, README in international English.

Run the bridge once, store the token, and the pride stops being
screen-bound: the AIKI repeat your routine — and then they report.
