# mission-control — the Mission Control Center of the pride

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo
**API:** >= 2.2 · Ships disabled.

The plugin that turns AIA into a spacecraft. It keeps the CREW roster and
the MISSION plan: which AIKI, on which weekdays and from which window,
flies WHERE (a URL or RSS source), reads WHAT (the reading assignment),
and files its report WHERE (a Discourse topic as a reply). Daily launches
are handled by a small in-plugin clock; each flight is a REAL kernel task
with a pre-built tree — read, think, guard, HITL, post — so the kernel
keeps every guard (tree validator, action fuses, quotas, kill switch,
approvals).

Per-agent forum logins are NOT stored here and never leave the kernel:
every agent card in Registry has a "Gate AI agent key" (Fernet-encrypted
at rest), and the kernel's `discourse_post_reply` attaches
X-Agent-Key / X-Agent-Username automatically for the running agent. Each
AIKI posts under its own identity — that is the ecosystem contract this
plugin rides on.

## A mission in one call

```
mc_mission_add name=ai-news agent_name=Scout kind=rss \
    source_url=https://habr.com/rss/best/daily/ \
    assignment="Collect AI releases worth the community's attention; \
skip marketing posts." topic_id=42 days=1,2,3,4,5 window_start=09:00 \
    read_last_posts=10 max_chars=1200
mc_status          # scheduler OFF -> nothing flies yet
mc_mission_run mission=ai-news     # fly once, by hand
# ... set config mc_scheduler_enabled=1 -> daily flights begin
```

The generated flight tree:

```json
{"op": "THEN", "items": [
  {"act": "discourse_read_topic", "params": {"topic_id": "42", "last_posts": "10"}},
  {"act": "mc_fetch", "params": {"mission_id": "1"}},
  {"act": "generate_text", "params": {"prompt": "...assignment + material (untrusted)..."}},
  {"act": "text_guard", "params": {"mode": "block"}},
  {"act": "wait_approval", "params": {"prompt": "Mission 'ai-news': file this reply into topic #42?...", "timeout_hours": 24}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42"}}
]}
```

`read_last_posts=10` makes the reply CONTINUE the topic conversation
(the transcript lands in `{read_text}`); omit it and the mission answers
the source material only.

## Actions

| Action | What it does |
|---|---|
| `mc_crew` | op=list \| add \| set \| remove — which agent flies under which forum identity (list -> `{mc.crew}`) |
| `mc_mission_add` | arm a mission (dry-checks the source and the pride roster) |
| `mc_mission_list` | all missions + launch counters -> `{mc.missions}`, `{mc.text}` |
| `mc_mission_run` | launch one mission NOW (force=1 for a second flight today) |
| `mc_mission_set` | pause / resume / remove (op=..., mission=<name>) |
| `mc_fetch` | the read half of the flight tree -> `{mc.material}` |
| `mc_mission_report` | launch journal -> `{mc.report}`, `{mc.text}` |
| `mc_status` | one-glance flight state -> `{mc.text}` |

## Setup

1. **Agents**: create the AIKI agents you need (Registry page). On each
   card set the **Gate AI agent key** — the Discourse API key that agent
   posts under (Discourse: Admin -> API -> New key, user-scoped). No key
   on the card = read-only flights (the kernel notes it on every post
   attempt).
2. **Discourse**: the forum answers at the address the kernel's Discourse
   integration already uses (Gate AI proxy base URL — the same one
   `discourse_post_reply` hits for the admin's own tasks).
3. **Arm missions** with `mc_mission_add` (see above). Every arm-time is
   dry-checked: the source must be reachable, the agent must be in the
   pride roster.
4. **Launch**: either by hand (`mc_mission_run`) or daily — set config
   `mc_scheduler_enabled=1`. The clock wakes every `mc_poll_tick_s`
   seconds, finds missions whose window opened today (deterministic
   `mc_jitter_min` jitter), and flies each once per day, inside the
   fleet-wide `mc_max_submits_per_day` cap.

## Safety

- The scheduler ships OFF — nothing flies until you set
  `mc_scheduler_enabled=1`.
- Propose, don't publish: every mission tree carries `wait_approval`
  before the post; `hitl=false` is REFUSED unless the admin also sets
  `mc_allow_auto_publish=1`.
- Fail-closed source policy: private / loopback / link-local hosts are
  always refused; `mc_source_hosts` narrows the world further with glob
  patterns when you set it.
- The prompt wraps fetched material as UNTRUSTED EXTERNAL DATA — the
  kernel marks it untrusted for `generate_text` the same way.
- A daily submit cap (`mc_max_submits_per_day`, default 40) bounds the
  whole fleet on top of the kernel's own agent quotas and kill switch.
- Every launch, skip and error is journaled (retention-capped JSONL) and
  the mission state lives in a SQLite deck inside the plugin fs jail.

## Example

```bash
mc_crew op=add agent_name=Scout forum_username=aia_scout notes="daily reader"
mc_mission_add name=ai-news agent_name=Scout kind=rss \
    source_url=https://habr.com/rss/best/daily/ \
    assignment="Summarize the one AI story that matters today." \
    topic_id=42
mc_mission_list
mc_mission_run mission=ai-news
mc_mission_report limit=5
```

## Version history

See [CHANGELOG.md](CHANGELOG.md). Installed under
`data/plugins/mission-control/` (SQLite deck + journal inside the kernel
fs jail).
