# tarelgo-github

**Version:** 1.0.2 · **License:** MIT · **Author:** TarelGo

The pride's GitHub integration. Trees **read and write GitHub** through
explicit, capability-scoped actions; GitHub **events** arrive through the
kernel's `/ingest/tarelgo-github` door and hand off into **real kernel
tasks** — the same guards as any other inbound webhook (bearer key, body
cap, daily cap), plus the GitHub-native HMAC signature check on top.

Every outbound call identifies the instance to GitHub:

```
User-Agent: TarelGo-AIA/<kernel-version>
Authorization: Bearer <token>
X-GitHub-Api-Version: 2022-11-28
```

Host allowlist is a single host: `api.github.com`. Nothing else is
callable — a prompt-injected tree cannot aim this plugin at an attacker's
server.

## Permissions

| Permission | Why |
|---|---|
| `network: [api.github.com]` | All GitHub REST traffic, one host, no exceptions |
| `secrets: [token, webhook_secret]` | PAT + webhook signing secret, Fernet-encrypted at rest |
| `fs` | Delivery journal + retry dedupe state in the plugin jail |
| `tasks` | Webhook handoff submits REAL kernel tasks (kernel-owned guards) |
| `ingest` | Receives signed GitHub deliveries on `/ingest/tarelgo-github` |

## Config (Plugins page)

| Key | Meaning |
|---|---|
| `default_repo` | Default `owner/name` so tree actions may omit `repo=` |
| `default_agent_id` | Numeric agent id that receives webhook handoff tasks; empty = journal only (no task, no failure storm) |
| `task_tree_json` | Optional handoff tree template; placeholders `{{gh_event}} {{gh_repo}} {{gh_title}} {{gh_url}} {{gh_sender}} {{gh_json}}` are injected into every string value. Empty = `notify_admin` with a one-line summary |

## Secrets

| Key | Meaning |
|---|---|
| `token` | GitHub token for every `gh_*` action. A **fine-grained PAT** scoped to exactly the repos you manage, with only the needed rights (Contents: read/write, Pull requests: read/write, Issues: read/write, Metadata: read) is the right choice. Never in trees, never in the bell |
| `webhook_secret` | The webhook "Secret" GitHub signs deliveries with. Unsigned or wrong-signed deliveries are refused outright (fail-closed) |

## Actions (the tree surface)

| Action | Params (repo falls back to `default_repo`) | Returns into `{gh.*}` |
|---|---|---|
| `gh_repo_get` | `repo` | `full_name`, `default_branch`, `stars`, `open_issues`, `pushed_at` |
| `gh_file_read` | `repo`, `path`, `ref` | file: `text` (20k cap), `sha`, `html_url`; dir: `entries` |
| `gh_branch_list` | `repo` | `branches` (name, sha, protected) |
| `gh_branch_create` | `repo`, `branch`, `from_ref` (default: default branch) | `branch`, `sha` |
| `gh_commit_file` | `repo`, `path`, `content` (text) or `content_b64`, `message`, `branch` | `commit_sha`, `html_url`, `created` |
| `gh_pr_create` | `repo`, `title`, `head`, `base` (default: default branch), `body` | `number`, `html_url` |
| `gh_pr_list` | `repo`, `state` (open/closed/all) | `pulls` |
| `gh_pr_comment` | `repo`, `number`, `body` | `comment_url` |
| `gh_pr_merge` | `repo`, `number`, `method` (merge/squash/rebase) | `merged`, `merge_sha` |
| `gh_issue_create` | `repo`, `title`, `body`, `labels` (comma list) | `number`, `html_url` |
| `gh_issue_list` | `repo`, `state` | `issues` (PRs filtered out) |
| `gh_issue_comment` | `repo`, `number`, `body` | `comment_url` |
| `gh_issue_close` | `repo`, `number`, `comment` (optional) | `state` |
| `gh_release_create` | `repo`, `tag`, `name`, `body`, `target` | `tag_name`, `html_url` |
| `gh_release_list` | `repo` | `releases` |
| `gh_code_search` | `kind` (repos/issues/code), `q`, `repo`, `n` | `results`, `total_count` (`repo:` qualifier added automatically for issues/code) |

Every action is one explicit side effect: nothing merges, closes or pushes
unless a tree node says so — the universal HITL pattern
(`wait_approval` right before `gh_pr_merge` / `gh_commit_file`) is the
recommended posture for anything user-visible.

## Webhook handoff

Point a repo/org webhook at:

```
POST <public-url>/ingest/tarelgo-github
Authorization: Bearer <the plugin's ingest key (Plugins page)>
Content-Type: application/json
```

and set the same **Secret** in the GitHub webhook settings. Routing:

| Delivery | Task |
|---|---|
| `issues.opened` / `issues.reopened` | `GitHub issues: issue #N: <title>` |
| `pull_request.opened` / `.reopened` | `GitHub pull_request: PR #N: <title>` |
| `push` | `GitHub push: <ref> (N commit(s))` |
| `release.published` | `GitHub release: <tag>` |
| anything else | journalled only |

Retries are deduped by the `x-github-delivery` GUID (24 h window); every
delivery lands in `data/plugins/tarelgo-github/github-events.jsonl`.

## Setup walkthrough

1. Enable the plugin on the **Plugins** page.
2. Fill the `token` secret (fine-grained PAT, minimal rights).
3. Fill the `webhook_secret` secret (any long random string) and put the
   same value into the GitHub webhook settings.
4. Set `default_repo` (optional convenience) and `default_agent_id`
   (the agent that receives handoff tasks).
5. Copy the ingest URL + bearer key from the Plugins page into the GitHub
   webhook configuration. Send a test `ping` delivery — it is journalled
   (no task class), which proves the signature chain works.
