# email-link — the email HITL transport + inbox watcher

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

The transport trio is complete: Telegram (telegram-link), Discord
(discord-approval) and **email** — the channel every business already has.
Two jobs, nothing more: pending verdicts announced by mail and resolved by
reply, plus a watcher that turns incoming mail into REAL reaction tasks.

> **The verdict is bound to a one-time code. An email without the code
> does not approve the action.** A forged `From:` header is trivial to
> write — a bare `approve 12` from an allowlisted-looking address is
> silently refused and recorded in the security audit.

## Actions

| Action | Params | Result |
|---|---|---|
| `email_approvals` | — | pending HITL verdicts -> `{email.approvals}` + `{email.text}` (codes shown masked only) |
| `email_tail` | `n?` | recent watched-mail journal rows -> `{email.events}` + `{email.text}` |

Tree actions are read-only by design: the *sending* half belongs to the
transport (approval requests + verdict confirmations). Arbitrary mail from
trees is Pro `smtp-mailer` (`email_send`, HTML, cc/bcc, attachments); queued
notifications are notify-hub's `smtp` channel.

## How the HITL loop works (v1.1: code-bound verdicts)

1. A tree pauses in `wait_approval`.
2. The plugin generates a **one-time code** — 8 cryptographically random
   glyphs from `secrets` (no ambiguous I/L/O/0/1), stored in the fs-jailed
   state file with a TTL (`code_ttl_hours`, default 48 h).
3. The poller mails the approval request to `announce_to` — **one mail per
   approval**, the code in the subject AND the body:

   ```
   Subject: [TarelGo] Approve 12 - code: A7K2QX7M
   ```

4. You answer **from an allowed sender** and **with the code** in the
   subject or body: `approve 12 A7K2QX7M` / `reject 12 A7K2QX7M`
   (`ok` / `yes` / `no` work as verbs — the code is still required).
5. The verdict is applied through `ctx.approval_resolve()` attributed
   `email:<sender>` only when the code matches, is not expired and was not
   used before; a confirmation mail is sent back and the code is burned.
6. Silence never approves — unanswered approvals expire as REJECT, exactly
   like every other transport.

### What happens to wrong replies (all of it lands in security-audit)

| Reply | Result |
|---|---|
| `approve 12` without any code | **silent refusal** + audit `custom.email.verdict_rejected_no_code` |
| wrong code | silent refusal + audit `custom.email.verdict_rejected_bad_code` (reason `mismatch`) |
| correct code but expired | silent refusal + audit (reason `expired`); a fresh code is issued while the approval is pending |
| replayed mail with the same code | silent refusal + audit (reason `already_used`) — the code was burned after the first success |

Every refusal is journaled (with the masked code hint `A7******`) and
emitted to the event bus; the `security-audit` plugin records it in its
append-only journal. No confirmation mail is ever sent for a refused
verdict — the attacker gets nothing, the admin gets the audit row.

Codes never appear in logs: the journal, the event payloads and
`email_approvals` output carry only the masked hint.

### Email authentication — the MTA's word, not ours

The plugin **reads** the `Authentication-Results` header your mail server
already wrote and never re-runs SPF/DMARC/ARC itself:

- `spf=fail`, `dmarc=fail` or `arc=fail` anywhere in the header -> the
  message is **blocked completely**: no verdict, no watch trigger, audit
  event `custom.email.auth_fail`. A spoofed invoice must not be able to
  fire reaction trees either.
- Header absent (some relays do not add it) -> the message is **not
  blocked**, but the journal row carries the `email_auth_headers_absent`
  mark so the gap stays visible.
- Attachments and links are never fetched, opened or followed — only
  plain text and headers are parsed.

### One mailbox, two roles

The code is mailed to `announce_to`; the reply must come from
`allowed_senders`. If those are different mailboxes, the approver needs
the code — make `announce_to` the approver's mailbox, or forward the
request deliberately. Treat the code mail like a password: whoever holds
the code and can mail an allowlisted address can resolve the verdict,
once, within the TTL.

## Inbox watcher (`watch_json` secret, Fernet-encrypted)

```json
{"rules": [
  {"name": "invoices", "from_contains": "billing@",
   "trigger": {"agent_id": 3, "task_name": "Invoice arrived",
               "tree": {"act": "log_event",
                        "params": {"message": "invoice: {{mail_subject}}"}}}},
  {"name": "vip-alert", "from_contains": "ceo@example.com",
   "subject_contains": "urgent", "trigger": {"agent_id": 2}}
]}
```

- first matching rule wins; rules without `trigger` only journal + log;
- a message blocked by mail-auth fail (`spf`/`dmarc`/`arc = fail`) can
  never reach the watcher;
- placeholders in the tree: `{{mail_from}}`, `{{mail_subject}}`,
  `{{mail_snippet}}` (plain text, 4 KB cap), `{{mail_date}}`;
- triggers submit REAL kernel tasks (`permissions.tasks`) — the same guards
  as the API 1.3 hook: tree validator, active agent, per-plugin daily cap;
- every processed message lands in the fs-jailed journal `inbox.jsonl`.

## Config keys

`smtp_host` / `smtp_port` (587) / `smtp_mode` (starttls, ssl, plain — plain
warns every send) / `smtp_user` / `from_email` / `announce_to` /
`announce_enabled` (1) — the announce half (turning it off means codes are
never delivered, so email verdicts are OFF);
`imap_host` / `imap_port` (993) / `imap_mode` (ssl, starttls, plain) /
`imap_user` / `imap_folder` (INBOX) — the reply half;
`allowed_senders`, `code_ttl_hours` (48), `poll_interval_s` (120, floor 60).

Secrets: `smtp_password` (reused for IMAP unless `imap_password` is set),
`watch_json`. The one-time verdict codes live in the fs-jailed
`approval_codes.json` (0600) — never in the logs.

## Guarantees

- **Code-bound verdicts**: no code in the reply, no verdict — spoofing
  `From:` alone proves nothing anymore.
- **One-time codes**: burned after a successful verdict; replay is
  refused and audited.
- **MTA auth results honored**: `spf`/`dmarc`/`arc = fail` blocks the
  message; absent headers are marked, not punished.
- **One fresh connection per cycle**: the poller opens IMAP, reads unseen
  mail, logs out — no stale sockets, no keepalive threads (weak-VPS
  friendly). Up to 30 unseen messages per cycle; the rest wait a cycle.
- **Read once**: every fetched message is flagged `\Seen` before acting —
  a crash can never make the same mail re-trigger a verdict loop.
- **No new dependencies**: `smtplib` / `imaplib` from the stdlib; multipart
  MIME, RFC2047 subjects and HTML bodies are handled without extras.
- **Passwords and codes are scrubbed/masked** from every log line; they
  live in the Fernet-encrypted secrets namespace / the 0600 state file.

## Permissions (as declared in plugin.yaml)

| Permission | Why |
|---|---|
| `approvals: true` | HITL transport: announce + resolve verdicts |
| `tasks: true` | watch-rule triggers submit real tasks |
| `fs: true` | `inbox.jsonl` journal + `approval_codes.json` in the fs-jailed data dir |
| `secrets: [smtp_password, imap_password, watch_json]` | credentials + rules, Fernet at rest |
| events: `custom.email.*` | refusal / auth-fail findings for the security-audit journal |
| network: none declared | raw SMTP/IMAP sockets to the admin-configured hosts only (the net-doctor trust model — read the manifest before enabling) |

## Worked examples

Approval card with masked code hints (compose, don't call the plugin):

```json
{"op": "THEN", "items": [
  {"act": "email_approvals", "params": {}},
  {"act": "notify_send", "params": {"channel": "main",
          "title": "Approvals", "text": "{email.text}"}}
]}
```

Nightly inbox report to Telegram:

```json
{"op": "THEN", "items": [
  {"act": "email_tail", "params": {"n": 20}},
  {"act": "notify_send", "params": {"title": "Inbox",
          "text": "{email.text}", "tag": "mail"}}
]}
```

## Gmail / provider notes

- Gmail: an **App Password** (2FA required) goes into `smtp_password`;
  hosts `smtp.gmail.com:587` starttls, IMAP `imap.gmail.com:993`.
- Yandex / Mail.ru: enable the app password in mailbox security; hosts
  `smtp.yandex.ru` / `smtp.mail.ru`, IMAP mirrors apply.
- Self-hosted relay on the same VPS: `smtp_host=localhost`, mode `plain`,
  empty password — the plugin warns on every send, which is intended.

## Relationship to the Pro pack

`smtp-mailer` (Pro) stays the rich per-tree mail action (HTML, cc/bcc,
attachments, `email_inbox_check` facts for IF-ELSE trees). email-link is
the *transport*: HITL verdicts by reply + inbox watching with reaction
tasks. The hub's smtp channel is the queued notification path. Three email
tools, three different jobs.

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
