# channel-relay — the cargo deck of the pride

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo
**API:** >= 2.2 · Ships disabled.

The channel-to-channel retranslator: it watches Telegram or MAX channels,
collects every new post (text, videos, photos) and relays them into YOUR
channel on the other network with captions. The cat-video cargo route is
one registry row:

    source: catvideos (telegram_public, @catvideos) -> target: my max channel
    source: dogfights (telegram_bot, -1001234...)  -> target: my tg channel

The background conveyor delivers automatically with template captions; for
curated posting, a three-node tree lets the LLM write the caption first:

    relay_scan -> generate_text -> relay_repost (caption="{llm_output}")

## What it can and cannot do

| Route | Media | How |
|---|---|---|
| tg bot-admin channel -> tg channel | yes, server-side | `copyMessage` with the original media, caption overridden |
| tg public channel -> tg channel | yes, within the cap | CDN url download -> multipart `sendVideo`/`sendPhoto` |
| tg (both) -> max channel | yes, within the cap | download -> `POST /uploads?type=...` (multipart `data`) -> attachment token -> `POST /messages` |
| max channel -> tg / max | text + attachment urls | MAX Bot API history; media relays by its public url |
| no media route available | text + link | caption template or text with the t.me post link |

Public Telegram channels are read through the `t.me/s/<name>` web preview
(best effort: it shows the recent window of posts, no membership needed).
Bot-admin channels give the exact post stream with media file_ids — prefer
that route when your bot can sit in the source channel.

## Setup

1. **Secrets** (Plugins page → channel-relay):
   `tg_bot_token` — one bot may serve sources and targets on Telegram;
   `max_bot_token` — a MAX bot added to the target MAX channel.
2. **Register an entry** (any action call — from a task tree, the chat
   assistant, or `curl` against your panel):

       relay_source op=add name=catvideos kind=telegram_public \
           channel=@daily_cat_clips target_kind=max target_chat=-100555 \
           caption_tpl="🐱 {text}\n{url}" mode=auto interval_min=30

   Kinds: `telegram_public` (channel = @name), `telegram_bot` (channel =
   numeric -100... chat id the bot sees), `max_channel` (numeric chat id).
3. **Turn the conveyor on**: config `relay_poll_enabled=1`. Without it
   nothing runs (fail-closed) — you can still relay by hand with
   `relay_repost source=catvideos`.

### LLM captions (the curated pipeline)

```json
{"op": "THEN", "items": [
  {"act": "relay_scan", "params": {"source": "news_source", "limit": 5}},
  {"act": "generate_text", "params": {"prompt":
      "These posts arrived from a channel. Pick the single most useful one "
      "and write a 1-2 sentence caption for my audience. Posts:\n{relay.text}"}},
  {"act": "text_guard", "params": {"mode": "block"}},
  {"act": "wait_approval", "params": {"prompt": "Relay with caption?\n{text}", "timeout_hours": 12}},
  {"act": "relay_repost", "params": {"source": "news_source", "limit": 1,
      "caption": "{text}"}}
]}
```

## Actions

| Action | What it does |
|---|---|
| `relay_source` | op=list \| add \| set \| remove — the cargo manifest |
| `relay_scan` | scan one source now, no delivery -> `{relay.posts}`, `{relay.text}` |
| `relay_repost` | deliver new posts of one source now (caption?, dry_run=1, limit?) |
| `relay_run` | one conveyor cycle over all active auto sources |
| `relay_status` | counters + recent journal -> `{relay.status}`, `{relay.text}` |

## Safety

- Ships with the conveyor OFF (`relay_poll_enabled=0`); manual and tree
  relays work without it.
- Per-source `max_posts_per_day` (default 20) and a fleet-wide
  `relay_max_posts_per_day` (default 60) bound the firehose.
- Media downloads are size-capped (`relay_media_cap_mb`, hard 45 MB) and
  host-allowlisted to Telegram CDN suffixes (`.telesco.pe`,
  `.cdn.telegram.org`) — nothing else is ever fetched.
- Dedup by (channel, post id) in the fs-jailed SQLite deck; failed posts
  are retried, successful ones never repeat.
- The media dir is transit storage with a 12 h retention sweep.
- The journal is a retention-capped JSONL inside the plugin data dir; no
  tokens or captions of secrets ever land there.
- MAX Bot API base is fixed to `platform-api2.max.ru`; the Authorization
  header carries the secret only at call time.

## Example

```bash
# 1) manifest
relay_source op=list
# 2) manual sweep of one source
relay_repost source=catvideos dry_run=1
relay_repost source=catvideos limit=3
# 3) everything automatic
relay_source set name=catvideos mode=auto interval_min=20 status=active
relay_run
relay_status
```

## Version history

See [CHANGELOG.md](CHANGELOG.md). Installed under `data/plugins/channel-relay/`
(SQLite deck + journal inside the kernel fs jail).
