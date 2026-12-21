# utm-link-builder

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo UTM Builder** — one deterministic link builder for every
campaign tree. Tags a URL with `utm_source` / `utm_medium` /
`utm_campaign` (+ optional `utm_term` / `utm_content`), cleans up UTM
parameters that are already there (a tree that runs twice never doubles
a tag), and stores the tagged link into a run variable so the very next
node — `generate_text`, any publisher, `notify_send` — can embed it.

Pure computation: no network, no secrets, no fs. The safest plugin in
the pack; also the reference for the "one folder, one skill" rule
(see `docs/SKILL_CONTRACTS.md`).

| | |
|---|---|
| Actions | `utm_build` |
| Network | none — zero outbound calls by design |
| Secrets | none |
| Config | `default_source`, `default_medium`, `lowercase_params` (each with a tooltip on the Plugins page) |
| Hit on the event bell | load/unload only |

## Tree node

```json
{"act": "utm_build",
 "params": {"url": "https://your-domain.example/launch",
            "source": "forum", "medium": "referral",
            "campaign": "launch-2026-03", "content": "intro-thread",
            "var": "utm"}}
```

Result: `ok=true`, the tagged URL in the detail, and run variables
`{utm.link}`, `{utm.source}`, `{utm.campaign}`, `{utm.id}` (a short
deterministic stamp for debugging).

## Tips

- The **campaign** parameter is the only required tag — an untagged
  campaign is the classic "we had 400 clicks but from where?" mystery.
- `content` is where you distinguish two links inside ONE post
  (`header-button` vs `footer-link`).
- Values are lowercased by default (`lowercase_params`) because
  analytics tools treat `Newsletter` and `newsletter` as two sources.
- Pair it with the publishers: put `utm_build` right after
  `generate_text`, then reference `{utm.link}` inside the post body.
