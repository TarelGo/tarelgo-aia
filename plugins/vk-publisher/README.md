# vk-publisher

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

**TarelGo VK Publisher** — content publishing on VKontakte via the
classic `wall.post`: group and user walls, posting as the group,
attachments, and `publish_date` for scheduled posts (the seed of a
future content-calendar runner).

| | |
|---|---|
| Actions | `vk_post` |
| Network | hard-coded `api.vk.com` — the plugin refuses any other host by construction |
| Secrets | `access_token` (Fernet-encrypted at rest, scrubbed from every error; scopes: `wall`, plus `photos` for attachments) |
| Config | `default_owner_id`, `api_version`, `default_from_group` — every key with a tooltip on the Plugins page |

## Setup

1. Create a standalone app or use an existing one; get a user token with
   the `wall` scope (implicit flow or VK ID), paste it into the
   `access_token` secret.
2. Put the target into `default_owner_id`: a **group** is a NEGATIVE id
   (`-12345678`), a user is positive. The token's user must have posting
   rights on that wall.
3. Rescan → Enable.

## Tree node

```json
{"act": "vk_post",
 "params": {"title": "Дайджест недели",
            "message": "{text}\n\n{utm.link}",
            "from_group": true}}
```

`{text}` is replaced by the run's draft (`llm_output`). Returns the
public `vk.com/wall<owner>_<id>` link.

## Tips

- **No drafts on VK's wall API** — the plugin refuses a `status: draft`
  param loudly. The house alternative: a `wait_approval` node before
  `vk_post`, or `publish_date` to schedule instead of draft.
- `publish_date` takes a **unix timestamp in the future** — a scheduled
  post appears on the wall automatically at that moment.
- `attachments` is a comma list of VK attachment ids
  (`photo<owner>_<id>`, `video<owner>_<id>`); upload them beforehand
  (photos.upload is a later pack).
- `from_group: true` shows the GROUP as the author (not the token's
  user) when posting to a group wall.
- The API version is pinned in the config (`5.199`): bump it only after
  reading VK's changelog, response fields do change between versions.
