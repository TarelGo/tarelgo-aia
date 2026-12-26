# feedback-loop

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo AIA analytics** — closes the loop «published → what came back».
The pack already publishes; until now nothing measured the response. Free
plugin, ships disabled.

## Two levels, one plugin

### Level 1 — trackable short links (own redirector, no new open ports)

| Action | What it does |
|---|---|
| `utm_make` | Tags a URL with `utm_source/medium/campaign` (exactly once — re-tagging is clean, never doubled) and registers a **short link** `{public_base_url}/r/<slug>`. Stores `{feedback.link}`, `{feedback.slug}`, `{feedback.campaign}`. |
| `click_stats` | Aggregates the click journal (total, per slug, per day, per hour window) into `{feedback.clicks_text}` / `{feedback.clicks}`. |

The redirector is a tiny HTTP server bound to **127.0.0.1** (default port
`8792`, path prefix `/r/`) — nothing is exposed directly; your nginx fronts
it:

```nginx
location /r/ {
    proxy_pass http://127.0.0.1:8792;
    proxy_set_header X-Forwarded-For $remote_addr;
}
```

`GET /r/<slug>` answers:

| Case | Answer |
|---|---|
| known slug, valid (optional) HMAC | `302` → target, click journaled |
| unknown slug / bad shape | `404` + `custom.feedback.slug_refused` |
| wrong or missing `?h=` when `link_hmac_secret` is set | `403` + `custom.feedback.bad_link_hmac` |
| over the hourly per-slug cap (`per_slug_hour_cap`, default 600) | `429` + refused (bots and loops stop here, the journal stays small) |

Privacy by design: the journal stores a **masked ip** (first two octets for
IPv4, first three hextets for IPv6) — enough for dedupe, useless for
profiling. No user agents, no fingerprints.

### Level 2 — platform stats (official APIs, read-only)

`platform_stats` pulls what each platform's **official API** actually gives,
from `sources_json` + config only (a tree param can never add a source —
same trust model as `mcp-bridge` / `net-doctor`):

| Source | API | Metrics |
|---|---|---|
| Mastodon | `GET {mastodon_base_url}/api/v1/statuses/{id}` (Bearer `mastodon_token`) | favourites, reblogs, replies |
| Dev.to | `GET dev.to/api/articles/{id}` (`devto_api_key`) | page views, reactions, comments |
| Discord | `GET discord.com/api/v10/channels/{cid}/messages/{mid}` (`discord_bot_token`) | reactions per emoji + total |
| Telegram | Bot API `getChat` (`telegram_bot_token`) | channel member count |

**Per-source health, the diagnostics-station pattern:** a source without its
token is `not_configured` (skipped, named in the digest); a failing source is
`error` + `custom.feedback.source_failed` — **the digest degrades, Patrol
never falls**. Honest limitation, stated everywhere: Telegram per-post view
counts are NOT exposed by the Bot API — the digest marks this instead of
pretending.

## feedback_digest — one report for NEURO and the Chief

Glues everything into a markdown report stored in **`{feedback.text}`**
(alias `{feedback.digest_md}`, structured `{feedback.digest_json}`):

```markdown
## Feedback digest (2026-12-21 07:00)
window: since 2026-12-20 07:00

### Publications
- broadcast:bcast-ab12cd34 telegram: task '...' (1705 chars)
- mastodon:12345: favourites=12, reblogs=3, replies=1

### Short-link clicks
- /r/r9af21c0: 34

### Source health
- mastodon: ok
- devto: ERROR (HTTP 401)
```

The window starts at the previous digest (state file) or `digest_hours` back.
Scheduled digestion is a three-node Patrol tree:

```json
{"act": "feedback_digest",  "params": {"refs": "{broadcast.refs}"}}
{"act": "telegram_send",    "params": {"message": "{feedback.text}"}}
```

(`notify_send` with the email/SMTP channel works the same way.)

## Docking with broadcast / publishers

`broadcast_status` stores per-platform task refs in `{broadcast.refs}`
(`platform:detail` strings). Pass them as the digest `refs` — they become
the report's «Publications» sections, and any matching platform stats row is
attached automatically. Refs are DATA; the plugin never calls publishers
itself (composition in trees).

`utm_make` and `utm-link-builder` are friends, not rivals: `utm_build` tags
a link without a redirector; `utm_make` adds a trackable short link on top.
Use `utm_make` whenever you want the click counted.

## Permissions

| Permission | Why |
|---|---|
| `network` | `api.telegram.org`, `dev.to`, `discord.com` (fixed, hard-coded hosts through `ctx.http`) — the Mastodon instance is admin-configured and called over stdlib with https enforced and redirects refused. |
| `secrets` | `mastodon_token`, `devto_api_key`, `discord_bot_token`, `telegram_bot_token`, `link_hmac_secret` — Fernet at rest, scrubbed from every error. |
| `fs` | Private jail: `slugs.jsonl`, `clicks.jsonl`, `stats.jsonl`, `digests.jsonl`, `quota.db`. |

Events: `custom.feedback.bad_link_hmac`, `custom.feedback.slug_refused`,
`custom.feedback.source_failed`.

## Honest limitations

- Telegram views per post are not measurable through the Bot API — the
  digest says so instead of showing zeros.
- The redirector counts clicks, not unique humans; the masked ip and the
  hourly cap keep bots visible but the metric is raw clicks.
- Discord reactions need a bot present in the channel with Read Message
  History; Dev.to needs an article id/slug that exists.
- The redirector answers on one path prefix only — keep nginx and
  `redirect_path` aligned.

## License

MIT — see `LICENSE` in this folder.
