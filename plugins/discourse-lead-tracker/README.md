# discourse-lead-tracker (lead.capture → `discourse_leads`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The `lead.capture` contract adapter over YOUR OWN forum: reads one
Discourse topic through the documented JSON API, counts posts per
author, and records NEW participants as **lead rows** in the contract's
shape — `{source: "discourse:topic/<id>", contact: "@username", intent:
"forum_engagement", payload: {...}}` — journaled in the fs jail and
summarized as a digest.

The tracker **reads only**: no posting, no liking. Lead recording must
never be able to talk back to the forum — the swarm already has its own
disciplined plane (v0.8.0).

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (loopback default `http://127.0.0.1:8800`; remote forum = https AND `allowed_hosts`) | the key travels only to the forum you named |
| `secrets` | `api_key` | a read-only Discourse API key, Fernet-encrypted at rest |
| `fs` | yes | the jail keeps `leads.db` (seen-store) and `leads.jsonl` (the ledger) |
| `approvals` / `ingest` / `tasks` / `pride` | no | a tracker tracks |

## Setup

1. Discourse admin → **API keys** → create a key for a read-only user
   (scope: *read only*). Paste into the `api_key` secret.
2. `discourse_url` — keep the loopback default when Discourse lives in
   the house container (host bridge `127.0.0.1:8800`); a remote forum
   needs https + the host in `allowed_hosts`.
3. `min_posts` — 1 = every participant is a lead; 2–3 = only people
   who came back to discuss. Drive-bys are noise.

## Actions

**`discourse_leads`**

| Param | Required | Meaning |
|---|---|---|
| `topic_id` | yes | numeric topic id (the tail of `/t/.../<id>`) |
| `min_posts` | no | override the config for this call |
| `digest_var` | no | run-variable name (default `leads` → `{leads.count}`, `{leads.text}`, `{leads.items}`) |

One participant surfaces in exactly ONE digest (seen-store per
topic+username — and only authors actually recorded as leads are marked
seen, so lowering `min_posts` later still finds the drive-bys). The lead
row lands in `leads.jsonl` either way.

**`leads_tail`** — the last N journal rows into `{leads.rows}`: the O3
funnel wave (comment-lead-extractor, lead-router) reads this ledger.

## Tree recipe (new-lead ping to the phone)

```json
[
 {"act": "discourse_leads", "params": {"topic_id": 42, "min_posts": 2}},
 {"act": "notify_send", "params": {"channel": "telegram",
         "title": "New leads", "text": "{leads.text}"}}
]
```

> **Tip:** pair it with the swarm — after `discourse_read_topic` and a
> `discourse_post_reply`, run `discourse_leads` on the same topic. The
> swarm talks; the tracker remembers who showed up.
