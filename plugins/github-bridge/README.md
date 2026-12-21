# github-bridge — AIKI's hands on GitHub (REST API) for TarelGo AIA

**Version:** 1.0.3 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
Not a messenger transport — the adapters give AIKI a *voice*; this one gives
AIKI *hands*: connected repositories, code reading, atomic pushes, PRs,
issues, CI and webhooks — all through the official REST API `api.github.com`.
Thin kernel, thick plugins — the kernel stays untouched.

| Surface | Action | What it does |
| --- | --- | --- |
| repos | `gh_repo` | get / list (user or org) / create / branches; delete — HITL only |
| code | `gh_read` | file (decoded + clipped to the limit), directory listing, recursive tree |
| code | `gh_write` | create/update one file (contents API; the sha is resolved automatically) |
| code | `gh_delete` | delete one file (sha resolved automatically), refuses protected paths |
| code | `gh_push` | **atomic multi-file commit**: blobs → tree → commit → fast-forward ref |
| sync | `gh_pull` | "pulls": new commits since the last cursor; for forks — `merge-upstream` |
| git | `gh_branch` / `gh_merge` / `gh_commits` | branches (list/get/create/delete), PR-less merge, list/get/compare commits |
| work | `gh_issue` / `gh_label` | create/list/get/comment/edit/close/reopen/assign; repo and issue labels |
| work | `gh_pr` | create/list/get/files/comment/review/**merge** (merge|squash|rebase)/close/ready |
| ship | `gh_release` | create/list/latest/get/delete; binary asset uploads — on the roadmap |
| CI | `gh_actions` | workflows / **dispatch** / runs / run / jobs / rerun / cancel / artifacts |
| CI | `gh_status` | combined status + check-runs of a ref — the CI verdict for Trails |
| find | `gh_search` | code / issues / repos / users |
| share | `gh_gists` | create/list/get/delete — a quick artifact to hand into a task |
| feed | `gh_events` | webhook inbox (or `GET /events` via the API) — what happened since the last check |
| raw | `gh_api` | raw REST: any method, prefix allowlist; mutations off by default |

## How AIKI works with it

The typical "hand off into a task, into a Trail" loop:

```
gh_search (find the place) → gh_read (read it) → gh_branch op=create
→ gh_push (atomic commit) → gh_pr op=create → gh_status / gh_actions
(wait CI) → gh_pr op=merge (hitl=true → approval card) → gh_pull (the next
run sees the new commits via the cursor)
```

Inbound events: the repo webhook points at the kernel ingest door
(`https://<host>/ingest/github-bridge?key=...`). The plugin verifies
`X-Hub-Signature-256` (fail-closed), stores the delivery in the inbox, fires
`custom.tarelgo.github.webhook.push|pull_request|issues|workflow_run|...` on the
event bus — a push or a failed CI run can start a Trail, and `gh_events`
hands everything accumulated to AIKI in one call (`since_seq` for incrementality).

## HITL: dangerous ops ask a human

`params.hitl=true` (or config `gh_hitl_mutations=true`) on `gh_push`,
`gh_write`, `gh_delete`, `gh_merge`, `gh_pr op=merge`, `gh_release
create/delete`, `gh_branch op=delete`, `gh_api` (mutations) — the op
**does not run immediately**: a kernel approval is created, the op is stored in
`deferred.json`, and the background thread `tarelgo-github-hitl` executes it
automatically once the verdict becomes "approve" (silence before the TTL = REJECT,
kernel fail-safe). `gh_repo op=delete` is the only one without a bypass: always
HITL + `params.confirm="DELETE"`.

## Permissions

| Permission | Value | Why |
| --- | --- | --- |
| network | `api.github.com` | the whole REST surface (ctx.http, host allowlist) |
| secrets | `github_bridge_token` | fine-grained PAT (Contents/RW + Issues/PR/Actions as needed); header `Authorization: Bearer` |
| secrets | `github_webhook_secret` | HMAC-SHA256 verification of `X-Hub-Signature-256` (fail-closed) |
| fs | true | audit JSONL + inbox/deferred/cursors + default-branch cache |
| approvals | true | deferred HITL ops: `approval_request` + `approval_result` |
| ingest | true | accepts webhook deliveries on `/ingest/github-bridge` |

## Setup

1. Copy the folder into `AIA_PLUGINS_DIR`, press **Rescan**, then **Enable**.
2. Create a fine-grained PAT (Settings → Developer settings → Fine-grained
   tokens): Repository access — only the repos you need; Contents: Read and
   write; for CI — Actions: Read and write; for Issues/PR — RW as well.
   Put it into the `github_bridge_token` secret.
3. Config: `gh_default_repo` (so Trails can omit `params.repo`),
   `gh_protected_paths` (default `.github/**` — AIKI does not edit
   CI), `gh_protected_branches` (recommended for the release branch),
   `gh_hitl_mutations` (default false — HITL on request).
4. Webhook (optional): in the repo → Settings → Webhooks → Add:
   URL = the kernel ingest door, secret = `github_webhook_secret`,
   events `push`, `pull_request`, `issues`, `workflow_run`, `release`,
   `ping`. GitHub requires a 2xx within 10 s; the ingest door answers
   instantly, processing happens after.

## Limits enforced by the bridge

- `per_page` ≤ 100 (GitHub cap), files > ~20 KB do not come through the contents API —
  `gh_read` returns `[TRUNCATED]` + a blob-sha hint (fetch it via
  `gh_api`); answer strings are clipped to readable limits;
- `gh_push` — at most 20 files per atomic commit, fast-forward only
  (`force: false`) — a "the branch moved underneath" conflict comes back as an honest error;
- code search ~10 req/min (GitHub), core 5000 req/h with a token;
  HTTP 429/5xx and 403 rate limits — exponential backoff (1s/2s/4s/8s);
- fail-closed: no `github_bridge_token` — every op refuses; writes into
  `gh_protected_paths` and pushes into `gh_protected_branches` refuse before HTTP;
- raw `gh_api` GET — always; POST/PUT/PATCH/DELETE — only with
  `gh_allow_raw_mutations=true` and always audited.

## Security

- secrets only in the kernel secrets store, never in logs or configs;
- a webhook without a valid `X-Hub-Signature-256` (constant-time) is rejected;
  repeated deliveries are deduplicated by `X-GitHub-Delivery`;
- audit JSONL `data/plugins/github-bridge/audit.jsonl`:
  `push.ok`, `write.ok`, `delete.ok`, `issue.created`, `pr.created`,
  `ci.dispatch`, `deferred.*`, `webhook.*`, `op.failed`;
- events `custom.tarelgo.github.*` (AIA v0.6.0+);
- the token is fine-grained and scoped to the repos you need: a compromise stays contained.

## Testing

```bash
python -m pytest tests/ -q
```

Offline against a fake kernel context: fail-closed without a token, Bearer headers,
protected paths/branches, raw mutations off by default, base64 decode,
file clipping, the push sequence (blob→tree→commit→ref),
create_branch, the gh_pull cursor, dispatch 204, webhook HMAC (ping/push/CI),
delivery dedupe, deferred HITL (pending → execute/reject),
gh_events since_seq.

## Quick start

1. Copy the folder into `plugins/`, **Rescan** → **Enable**.
2. The `github_bridge_token` secret (fine-grained PAT). Optionally
   `github_webhook_secret` + a webhook on the repo.
3. Config: `gh_default_repo=owner/name`.
4. In Trails: `{"act": "gh_read", "params": {"path": "README.md"}}`,
   `{"act": "gh_push", "params": {"branch": "aiki/fix", "create_branch": true,
   "message": "tarelgo: fix", "files": [{"path": "src/x.py", "content": "..."}]}}`,
   `{"act": "gh_pr", "params": {"op": "merge", "number": 12, "hitl": true}}` —
   the merge goes to a human for approval and executes itself after the verdict.
5. `gh_events` — an incremental webhook feed for the night watch.

## Roadmap

- release asset upload (needs binary transport in ctx.http);
- checks API: creating check-runs on behalf of AIKI;
- GraphQL (projects, discussions) — partially covered by `gh_api`.
