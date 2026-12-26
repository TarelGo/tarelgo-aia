# 🐙 Spec: github-bridge (P1)

**Goal:** give AIKI hands on GitHub — connect the repositories the token can reach, read code, push and pull atomically, manage issues/PR/releases, drive CI through Actions, react to webhooks — all through the official REST API `api.github.com`. This is not a messenger transport (the WhatsApp/WeChat/MAX adapters give AIKI its voice) — this is an action plugin: "AIA thinks. NEURO reasons. **AIKI acts.**"

**Stack and dependencies:** zero external dependencies — all HTTP through `ctx.http` (host allowlist: `api.github.com` only), all JSON — the standard library. The kernel's ingest door for webhooks (`on_ingest`, Plugin API ≥1.4), a plugin background thread for executing deferred HITL operations, `fs` for inbox/deferred/cursors, event bus `custom.tarelgo.github.*` (AIA v0.6.0+).

**Authorization:** `GITHUB_TOKEN` — a fine-grained PAT (Contents: RW; Actions/Issues/PR — RW to taste; Repository access — only the needed repos) — only in the secrets store. Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`. No token — every operation refuses (fail-closed).

**Actions (dot-free names — the AIA validator allows `[a-z][a-z0-9_]`):**

- `gh_repo` — get / list (user or org) / create / branches; **delete — always HITL + `params.confirm="DELETE"`**, no bypass.
- `gh_read` — a file (contents API, base64 decoded, cut off at `gh_file_max_chars` with a `[TRUNCATED]` mark and a blob-sha hint), a folder listing, a recursive tree (`?recursive=1`, a `truncated` flag on top).
- `gh_write` / `gh_delete` — one file via the contents API; the sha of an existing file is picked up by the plugin itself; protected paths refuse before HTTP.
- `gh_push` — an **atomic multi-file commit** via the Git Data API: blobs (`utf-8|base64`) → tree with `base_tree` → commit with a parent → PATCH ref `force:false` (fast-forward only; "the branch has moved" is an honest error). The limit is 20 files; `create_branch=true` creates a branch off the default one.
- `gh_pull` — "pulls": mode=fetch — commits newer than the repo's persistent cursor (`cursors.json` survives restarts, mode=sync — `POST /merge-upstream` for forks.
- `gh_branch` / `gh_merge` / `gh_commits` — list/get/create/delete branches; merge without a PR (`POST /merges`, 409 = conflicts); list/get/compare commits (+files with +5/-1).
- `gh_issue` / `gh_label` — create/list/get(+comments)/comment/edit/close/reopen/assign; repo and issue labels (add/set/remove).
- `gh_pr` — create/list/get/files/comment/review (APPROVE|REQUEST_CHANGES|COMMENT)/merge (`merge|squash|rebase`)/close/ready.
- `gh_release` — create/list/latest/get/delete; binary asset uploads — on the roadmap (ctx.http does not haul binary bodies).
- `gh_actions` — workflows / **dispatch** (204 = success) / runs / run / jobs / rerun / cancel / artifacts (names+sizes; downloading — roadmap).
- `gh_status` — the combined status + check-runs of a ref: "state=failure; build=failure, lint=success" — the CI verdict for the Trail.
- `gh_search` — code/issues/repos/users; code search ~10 req/min (GitHub).
- `gh_gists` — create/list/get/delete — a quick "hand it into the task" artifact.
- `gh_events` — the webhook inbox (repo/type/since_seq filters) or `GET /repos/.../events` (op=feed) or clear.
- `gh_api` — raw REST: the prefix allowlist `repos/ user/ orgs/ search/ gists/ git/`, refusing `..` and foreign prefixes; GET always, mutations — only with `gh_allow_raw_mutations=true`.

**HITL (execute-on-approve):** `params.hitl=true` or config `gh_hitl_mutations=true` on push/write/delete/merge/pr_merge/release/branch_delete/api — the operation is validated (protected paths are cut off BEFORE deferral), saved into `deferred.json`, a kernel approval is created with a summary card; the `tarelgo-github-hitl` thread polls `ctx.approval_result` and executes the saved operation on "approve" / drops it on reject/expired (audit `deferred.executed|rejected`). Silence until the TTL = REJECT (the kernel's fail-safe).

**Incoming webhooks:** a webhook is configured in the repo to the kernel's ingest door `https://<host>/ingest/github-bridge?key=...` (GitHub requires a 2xx within 10 s — the ingest answers immediately). The plugin: a constant-time check of `X-Hub-Signature-256` (HMAC-SHA256 over the **raw body** with `GITHUB_WEBHOOK_SECRET`; the kernel must pass `event["raw"]`, otherwise the delivery is rejected — there is an honest `gh_webhook_require_signature=false` switch for local experiments); deduplication by `X-GitHub-Delivery`; an event summary (push "dev pushed 3 commit(s) to main: fix…", workflow_run "CI [completed/failure]", PR/issue/release); an inbox (fs-backed, deque 100) + emit `custom.tarelgo.github.webhook.<event>` — a push or a failed CI starts a Trail through the event bus, and `gh_events` hands the feed to AIKI.

**Limits and security:**

- Rate: 5000 req/h with a token (core), code search 10 req/min; 429/5xx and 403-rate-limit — exponential backoff 1/2/4/8 s; `per_page` ≤ 100; the contents API does not serve a file over ~20 KB — the bridge returns a hint with the blob-sha.
- Fail-closed: no token — everything refuses; protected paths (`.github/**` by default — AIKI does not edit CI, the classic privilege-escalation path) and protected branches — refuse before HTTP; raw mutations are off; repo delete — no bypass.
- Secrets — only in the secrets store; a fine-grained token scoped to the minimal set of repos.
- Observability: audit JSONL (`push.ok`, `write.ok`, `delete.ok`, `issue.created`, `pr.created`, `ci.dispatch`, `deferred.*`, `webhook.*`, `op.failed`: method/path/http/latency), events `custom.tarelgo.github.*`, log `[tarelgo:github-bridge]`.

**HITL flow diagram (deferred push):**

```mermaid
sequenceDiagram
    autonumber
    participant Trail as Trail (AIKI worker)
    participant Plugin as github-bridge
    participant Core as AIA kernel (approvals)
    participant Human as Supervisor
    participant GH as GitHub API

    Trail->>Plugin: gh_push(files, hitl=true)
    Plugin->>Plugin: validate protected paths/branches (before HTTP)
    Plugin->>Core: ctx.approval_request("tarelgo github push: repo, files…", TTL)
    Plugin-->>Trail: "HITL: approval #N — will execute after the verdict"
    Plugin->>Plugin: operation saved into deferred.json
    loop tarelgo-github-hitl thread (every 20 s)
        Plugin->>Core: ctx.approval_result(N)
    end
    Human->>Core: verdict (console / MAX / WhatsApp — any transport)
    Core-->>Plugin: approved
    Plugin->>GH: blobs -> tree -> commit -> PATCH ref
    Plugin->>Plugin: audit deferred.executed + event custom.tarelgo.github.deferred.executed
    Note over Plugin,Human: silence until TTL = REJECT: the operation dropped (deferred.rejected)
```

**Testing:** fully offline on a fake kernel context (50 tests): token fail-closed, Bearer headers, protected paths/branches, the push sequence, create_branch, the gh_pull cursor, the contents API sha logic, dispatch 204, webhook HMAC (ping/push/CI, deduplication, no raw → reject), deferred HITL (pending → execute/reject, restore after a restart), raw mutations off. Live calls — on a test repo after connecting a PAT: the first webhook hookup (ping), a test push to a feature branch, dispatching an empty workflow.

**Deliverables:** plugin.yaml, main.py (19 gh_* actions + ingest + the HITL flow), a README (a surfaces table + permissions + setup + security), tests `python -m pytest tests/ -q`, a Trail example `trail.github-fix` (search → read → branch → push → PR → CI → merge with HITL).
