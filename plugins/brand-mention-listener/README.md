# brand-mention-listener (mention.listen → `mentions_check`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The `mention.listen` contract adapter: polls admin-configured **RSS/Atom
feeds**, matches every item against a keyword list, and reports the NEW
mentions as a digest. News-search feeds count — Google News, Bing News
and friends expose a search as RSS, so `https://news.google.com/rss/
search?q=%22your+brand%22` is a legitimate, free, official-ish ear on
the whole web (ToS-friendly: one request per check, documented UA).

The listener **reads** — it never posts. The digest leaves the box only
when a tree node you wrote decides it does (`notify_send`, a publisher,
a lead step).

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (admin-configured feeds, each host `allowed_hosts`-guarded, https-only except loopback) | the listener may only fetch what the admin named |
| `secrets` | none | feeds are public by nature |
| `fs` | yes | the jail keeps `mentions.db` (seen-store) and `mentions.jsonl` (the journal) |
| `approvals` / `ingest` / `tasks` / `pride` | no | a listener listens |

## Setup

1. **Feeds** — comma-separated URLs; every host must ALSO be in
   `allowed_hosts`. Google News search RSS is the default workhorse:
   `https://news.google.com/rss/search?q=%22your+brand%22` — add the
   host `news.google.com` to the allowlist.
2. **Keywords** — comma-separated substrings, case-insensitive,
   matched over title + summary. Misspellings are separate keywords.
3. Enable, then drive it from a patrol tree (below). The on-load bell
   line names any feed the guards refused — no silent ignoring.

## Action `mentions_check`

| Param | Required | Meaning |
|---|---|---|
| `keywords` | no | per-call override of the keyword list |
| `digest_var` | no | run-variable name for the payload (default `mentions` → `{mentions.count}`, `{mentions.text}`, `{mentions.items}`) |

Returns the digest text; every new mention is journaled
(`{ts, source, title, link, summary, date, keywords}`) and marked seen —
one mention surfaces in exactly ONE digest.

## Tree recipe (the digest reaches your phone)

```json
[
 {"act": "mentions_check", "params": {}},
 {"act": "notify_send", "params": {"channel": "telegram",
         "title": "Brand mentions", "text": "{mentions.text}"}}
]
```

> **Tip:** schedule it lightly — every 2–4 hours per feed is plenty and
> keeps you inside every feed's politeness envelope. The seen-store
> makes re-runs cheap and non-repeating.
