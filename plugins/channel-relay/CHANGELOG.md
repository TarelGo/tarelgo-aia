# Changelog — channel-relay

## [1.0.0] — 2026-12-27
First release.

- Three source kinds: `telegram_public` (t.me/s preview scrape — no bot
  membership needed), `telegram_bot` (channel_post updates through the Bot
  API; real media file_ids), `max_channel` (MAX Bot API chat history).
- Two target kinds: `telegram` (sendMessage / copyMessage with caption /
  multipart sendVideo+sendPhoto) and `max` (POST /messages text, two-step
  media upload: POST /uploads?type=... -> multipart "data" -> attachment
  token, with the attachment.not.ready retry).
- Captions: per-entry template ({channel} {text} {url} {title}) for the
  automatic background conveyor, or an LLM caption passed from a tree
  (relay_scan -> generate_text -> relay_repost with caption={llm_output}).
- Dedup: every relayed post is marked seen by (channel, post id); failed
  deliveries retry on the next cycle. A post never relays twice.
- Caps: per-source max_posts_per_day, fleet-wide relay_max_posts_per_day,
  media download cap relay_media_cap_mb (hard 45 MB), media host
  allowlist (Telegram CDN suffixes only).
- Background conveyor: relay_poll_enabled master switch (fail-closed,
  ships 0), per-source interval_min, media dir with 12 h retention.
- Journal: JSONL, retention-capped (last 500 lines), one row per relayed
  or failed post.
