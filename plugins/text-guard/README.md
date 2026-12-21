# text-guard (free, Plugin API >= 1.2)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The pride's immune system: a **local, dependency-free content filter** that
screens a text before it is published or proposed. Zero network calls, zero
third-party dependencies — pure regex work inside the kernel's plugin
worker, bounded by the usual hard timeout.

Use it as the step right before any publish/HITL node, so a looping or
hallucinating agent can never push garbage to your forum:

```json
{"op": "THEN", "items": [
  {"act": "generate_text", "params": {"prompt": "..."}},
  {"act": "text_guard", "params": {"mode": "block"}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42"}}
]}
```

Dirty text fails the run loudly (the fail detail names every violation) —
or route it to a human instead:

```json
{"op": "XOR", "items": [
  {"act": "wait_approval", "params": {"prompt": "Review flagged draft",
           "via": "telegram"}},
  {"act": "notify_admin", "params": {"message": "Draft blocked: {guard.reasons}"}}
]}
```

## Modes

- `mode: block` (default) — dirty text -> `(False, "BLOCKED: …")`, the run
  stops or falls into its fallback branches. Clean text passes.
- `mode: flag` — always passes, but the detail reads `FLAGGED: …`; pair it
  with `require_approval: true` on the publisher ("propose, don't publish").

## What it checks

| Rule | Config field | Notes |
|---|---|---|
| Banned words/phrases | `banned_words` | comma-separated, whole-word, case-insensitive, any language (Cyrillic included) |
| Banned link domains | `banned_domains` | subdomains included (`evil.com` bans `sub.evil.com`) |
| Custom regexes | `banned_patterns` | `re.search`, case-insensitive |
| Links disallowed | `allow_links` | `0` blocks any text containing links |
| Shouting | `max_caps_ratio` | share of UPPERCASE among letters (needs 40+ letters); e.g. `0.6` blocks 60%+ |
| Length cap | `max_length` | characters; `0` = off |

Long lists live in a bulk file instead of the one-line config fields:
`data/plugins/text-guard/rules.json` — the same keys, JSON lists:

```json
{"banned_words": ["free money", "casino"], "banned_domains": ["spam.example"]}
```

Per-call params (`banned_words`, `banned_domains`, `rules_json`,
`allow_links`, `max_caps_ratio`, `max_length`, `mode`, `var_name`,
`text`) extend/override the configured rules — one tree can be stricter
than the global policy.

## The verdict

`{guard.*}` (override with `var_name`) carries the full verdict for later
nodes:

```json
{"verdict": "dirty", "reasons": ["banned word: 'casino'",
  "link to banned domain: spam.example"],
 "masked_text": "win *** at [link removed] today",
 "hits": {...}, "chars": 34}
```

`{guard.masked_text}` is the text with banned words replaced by `***` and
banned links replaced by `[link removed]` — a safe copy to forward to a
human reviewer or into a draft file (`files_write`).

## Permissions

`network: []`, `secrets: []`, `fs: true` (read/write of its own
`rules.json` inside the kernel-jailed plugin data dir). Nothing leaves the
server: no moderation API, no telemetry.

## Install

1. Ships bundled with TarelGo AIA (`plugins/text-guard/`), or copy the
   folder into your `plugins/` directory and press **Rescan**.
2. Admin panel -> Plugins -> fill the rule fields (hover for the `tip:`) -> **Enable**.
3. Add `text_guard` before your publish/HITL steps.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
