# notify-hub — TarelGo Notify Hub

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

One queued dispatcher for every notification channel the pride uses.
Trees call **one** action — `notify_send` — and the hub handles dedupe,
queueing (SQLite in the kernel-jailed data dir), delivery on a worker
thread, retries with backoff and honest per-message status.

## Actions

| Action | Params | Result |
|---|---|---|
| `notify_send` | `channel?` (id or type), `title`, `text`, `tag?`, `dedupe?` | queues the message; `{notify.queued/channel/type}` |
| `notify_status` | — | `{notify.stats}` (pending / failed / sent_today / channels / recent) + `{notify.text}` |

## Channels (`channels_json` secret, Fernet-encrypted)

```json
{
  "telegram":  [{"id": "main", "token": "123:ABC", "chat_id": "111",
                 "api_base": "https://api.telegram.org"}],
  "discord":   [{"id": "mods", "webhook_url": "https://discord.com/api/webhooks/..."}],
  "smtp":      [{"id": "mail", "host": "smtp.example.com", "port": 587,
                 "user": "bot@example.com", "password": "***",
                 "to": "admin@example.com", "mode": "starttls"}],
  "discourse": [{"id": "pm", "base_url": "http://127.0.0.1:8800",
                 "api_key": "***", "username": "system",
                 "target_usernames": "architect"}]
}
```

- every section is optional, ids are yours; `channel` selects by id or by
  type name (`"smtp"` = first smtp entry); empty = `default_channel`
  config, else the first channel;
- `mode`: `starttls` (default), `ssl` (SMTP_SSL), `plain` (localhost relays
  only — loud warning every send);
- `api_base` supports self-hosted Telegram Bot API servers.

## Config keys

`default_channel`, `max_retry` (3), `retry_backoff_s` (10, grows with the
attempt number), `keep_days` (7 — delivered messages are pruned),
`queue_max` (500 — beyond it `notify_send` refuses loudly so a looping
tree cannot fill the disk).

## Guarantees

- **Dedupe**: the same (channel | title | text | dedupe) within 24 h is
  skipped with `ok: true` and *"Skipped duplicate"*.
- **Retries**: a failed delivery is rescheduled with backoff; after
  `max_retry` rounds it is parked `failed` with the error in the queue DB
  and the event bell.
- **Delivery is async**: `notify_send` returns as soon as the message is
  queued — a slow SMTP relay never stalls a patrol run.

## Permissions

| Permission | Why |
|---|---|
| `fs: true` | the queue (`notify.db`, WAL) lives in `data/plugins/notify-hub/` |
| `secrets: [channels_json]` | channel credentials, Fernet at rest |
| network: none declared | channel targets are runtime-configured; the plugin opens its own httpx/SMTP connections (the net-doctor trust model — read the manifest before enabling) |

## Worked examples

Nightly patrol with a Discourse digest (compose with the kernel):

```json
{"op": "THEN", "items": [
  {"act": "log_digest", "params": {"hours": 24, "title": "TarelGo AIA — daily report"}},
  {"act": "notify_send", "params": {"channel": "main",
          "title": "Nightly report", "text": "{logs.digest.text}", "tag": "patrol"}}
]}
```

net-doctor alert on failure:

```json
{"op": "THEN", "items": [
  {"act": "net_report", "params": {}},
  {"act": "notify_send", "params": {"title": "Net doctor",
          "text": "{report.text}", "tag": "net", "dedupe": "net-daily"}}
]}
```

`dedupe` replaces the auto-hash for the 24 h window — one alert per day
even when the text changes.

## Relationship to the Pro pack

`smtp-mailer` (Pro) stays the rich per-tree mail action (HTML, cc/bcc,
attachments, IMAP inbox trigger); `webhook-out` (Pro) stays the signed
outbound automation bridge. The hub is the *dispatch* layer: queued,
retried, uniform — not a replacement for either.
