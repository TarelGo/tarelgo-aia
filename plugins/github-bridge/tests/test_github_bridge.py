"""Offline tests for github-bridge (fail-closed + ops + webhooks + HITL)."""
import base64
import hashlib
import hmac as hmac_mod
import json

import pytest

from conftest import http_json

REPO = "tarelgo/aia"


# ---------------------------------------------------------------------------
# Fail-closed: token, headers, protected paths/branches
# ---------------------------------------------------------------------------
def test_no_token_refuses_everything(gh, ctx):
    ctx._secrets.clear()
    ctx._cfg["gh_default_repo"] = REPO
    ok, msg = gh.gh_read({"path": "README.md"})
    assert not ok and "github_bridge_token" in msg
    ok, msg = gh.gh_push({"files": {"a.txt": "x"}})
    assert not ok and "github_bridge_token" in msg


def test_headers_bearer_and_api_version(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"default_branch": "main"}))
    gh.gh_read({"path": "README.md"})
    call = ctx.http_calls[-1]
    assert call["headers"]["Authorization"] == "Bearer gh_test_token"
    assert call["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert "vnd.github+json" in call["headers"]["Accept"]
    assert call["url"].startswith("https://api.github.com/repos/tarelgo/aia/contents/README.md")


def test_protected_paths_block_writes(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, msg = gh.gh_write({"path": ".github/workflows/ci.yml", "content": "hax"})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_push({"files": [{"path": ".github/workflows/ci.yml", "content": "x"}]})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_delete({"path": ".github/dependabot.yml"})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_api({"method": "GET", "path": "/repos/tarelgo/aia/contents/.github/workflows/ci.yml"})
    assert ok  # reads are never blocked, only writes


def test_protected_paths_configurable(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx._cfg["gh_protected_paths"] = "docs/*,*.lock"
    ok, msg = gh.gh_write({"path": "docs/plan.md", "content": "x"})
    assert not ok
    ok, msg = gh.gh_write({"path": "poetry.lock", "content": "x"})
    assert not ok
    ok, msg = gh.gh_write({"path": "src/main.py", "content": "x"})
    assert "protected" not in msg  # not refused by protection


def test_protected_branches_block_push_merge_delete(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx._cfg["gh_protected_branches"] = "main,release/*"
    ok, msg = gh.gh_push({"branch": "main", "files": {"a.txt": "x"}})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_merge({"base": "release/1.0", "head": "dev"})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_branch({"op": "delete", "branch": "main"})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_push({"branch": "release/2.0", "files": {"a.txt": "x"}})
    assert not ok and "protected" in msg
    ok, msg = gh.gh_push({"branch": "aiki/dev", "files": {"a.txt": "x"}})
    assert "protected" not in msg  # passes the gate, fails later on HTTP


# ---------------------------------------------------------------------------
# gh_read: file / dir / tree, clipping, blob hint
# ---------------------------------------------------------------------------
def test_read_file_decoded_and_sha(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    b64 = base64.b64encode("tarelgo rules\n".encode()).decode()
    ctx.queue(http_json(payload={"name": "README.md", "path": "README.md", "sha": "S1",
                                 "size": 13, "encoding": "base64", "content": b64}))
    ok, out = gh.gh_read({"path": "README.md"})
    assert ok and "tarelgo rules" in out and "sha=S1" in out and "TRUNCATED" not in out


def test_read_file_truncated_with_hint(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx._cfg["gh_file_max_chars"] = "500"
    big = "x" * 5000
    b64 = base64.b64encode(big.encode()).decode()
    ctx.queue(http_json(payload={"sha": "S2", "size": 5000, "encoding": "base64", "content": b64}))
    ok, out = gh.gh_read({"path": "big.py"})
    assert ok and "[TRUNCATED]" in out and "sha=S2" in out
    assert len(out) < 700  # header + 500 clipped chars, not the whole 5000


def test_read_dir_listing_and_tree(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload=[{"type": "file", "path": "src/a.py", "size": 12},
                                 {"type": "dir", "path": "src/sub", "size": 0}]))
    ok, out = gh.gh_read({"path": "src", "op": "dir"})
    assert ok and "f src/a.py (12b)" in out and "d src/sub" in out
    ctx.queue(http_json(payload={"sha": "T", "truncated": True,
                                 "tree": [{"type": "blob", "path": "a.py", "size": 3},
                                          {"type": "tree", "path": "pkg"}]}))
    ok, out = gh.gh_read({})
    assert ok and "GitHub truncated the tree" in out and "f a.py (3b)" in out and "d pkg (-)" in out


# ---------------------------------------------------------------------------
# gh_write / gh_delete: contents API, sha auto-resolve, base64 passthrough
# ---------------------------------------------------------------------------
def test_write_creates_file_with_b64(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=404, payload={"message": "Not Found"}))
    ctx.queue(http_json(status=201, payload={"commit": {"sha": "abc1234"}}))
    ok, out = gh.gh_write({"path": "docs/new.md", "content": "# hi"})
    assert ok and "created" in out and "abc1234" in out
    put = ctx.http_calls[-1]
    assert put["method"] == "PUT"
    body = json.loads(put["body"])
    assert base64.b64decode(body["content"]).decode() == "# hi"
    assert body["branch"] == "main" and "sha" not in body


def test_write_updates_file_with_sha(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"sha": "OLDSHA", "encoding": "base64", "content": ""}))
    ctx.queue(http_json(status=200, payload={"commit": {"sha": "newsha9"}}))
    ok, out = gh.gh_write({"path": "docs/old.md", "content": "v2"})
    assert ok and "updated" in out
    body = json.loads(ctx.http_calls[-1]["body"])
    assert body["sha"] == "OLDSHA"


def test_write_base64_passthrough(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    b64 = base64.b64encode(b"\x00\x01binary").decode()
    ctx.queue(http_json(status=404, payload={"message": "Not Found"}))
    ctx.queue(http_json(status=201, payload={"commit": {"sha": "s"}}))
    ok, _ = gh.gh_write({"path": "img.png", "content": b64, "encoding": "base64"})
    assert ok
    assert json.loads(ctx.http_calls[-1]["body"])["content"] == b64


def test_delete_resolves_sha_then_deletes(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"sha": "DELSHA"}))
    ctx.queue(http_json(status=200, payload={"commit": {"sha": "c9"}}))
    ok, out = gh.gh_delete({"path": "tmp/x.txt"})
    assert ok and "deleted" in out
    assert ctx.http_calls[-1]["method"] == "DELETE"
    assert json.loads(ctx.http_calls[-1]["body"])["sha"] == "DELSHA"


# ---------------------------------------------------------------------------
# gh_push: atomic multi-file commit via Git Data API
# ---------------------------------------------------------------------------
def _push_queue(ctx):
    ctx.queue(http_json(payload={"ref": "refs/heads/main", "object": {"sha": "BASE"} }))
    ctx.queue(http_json(payload={"tree": {"sha": "BASETREE"}}))
    ctx.queue(http_json(status=201, payload={"sha": "BLOB1"}))
    ctx.queue(http_json(status=201, payload={"sha": "BLOB2"}))
    ctx.queue(http_json(status=201, payload={"sha": "NEWTREE"}))
    ctx.queue(http_json(status=201, payload={"sha": "NEWCOMMIT"}))
    ctx.queue(http_json(status=200, payload={}))
    return ctx


def test_push_atomic_sequence(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    _push_queue(ctx)
    ok, out = gh.gh_push({"message": "tarelgo: two files",
                          "files": [{"path": "src/a.py", "content": "A=1"},
                                    {"path": "src/b.py", "content": "B=2"}]})
    assert ok and "pushed 2 file(s)" in out and "NEWCOMMIT"[:8] in out
    methods = [c["method"] for c in ctx.http_calls]
    assert methods == ["GET", "GET", "POST", "POST", "POST", "POST", "PATCH"]
    assert json.loads(ctx.http_calls[2]["body"]) == {"content": "A=1", "encoding": "utf-8"}
    tree = json.loads(ctx.http_calls[4]["body"])
    assert tree["base_tree"] == "BASETREE" and len(tree["tree"]) == 2
    commit = json.loads(ctx.http_calls[5]["body"])
    assert commit["parents"] == ["BASE"] and commit["tree"] == "NEWTREE"
    patch = json.loads(ctx.http_calls[6]["body"])
    assert patch == {"sha": "NEWCOMMIT", "force": False}


def test_push_dict_form_and_create_branch(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=404, payload={"message": "Not Found"}))  # aiki/fix missing
    ctx.queue(http_json(payload={"object": {"sha": "BASE"}}))            # default head
    ctx.queue(http_json(status=201, payload={}))                         # create ref
    ctx.queue(http_json(payload={"tree": {"sha": "BASETREE"}}))
    ctx.queue(http_json(status=201, payload={"sha": "B1"}))
    ctx.queue(http_json(status=201, payload={"sha": "T1"}))
    ctx.queue(http_json(status=201, payload={"sha": "C1"}))
    ctx.queue(http_json(status=200, payload={}))
    ok, out = gh.gh_push({"branch": "aiki/fix", "create_branch": True,
                          "files": {"README.md": "hello"}})
    assert ok and "pushed 1 file(s)" in out
    assert ctx.http_calls[2]["url"].endswith("/git/refs")
    assert json.loads(ctx.http_calls[2]["body"])["ref"] == "refs/heads/aiki/fix"
    assert "/git/refs/heads/aiki%2Ffix" in ctx.http_calls[-1]["url"]


def test_push_refuses_more_than_20_files(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    files = [{"path": f"f{i}.txt", "content": "x"} for i in range(21)]
    ok, msg = gh.gh_push({"files": files})
    assert not ok and "20" in msg


def test_push_no_token_fail_closed_before_http(gh, ctx):
    ctx._secrets.clear()
    ctx._cfg["gh_default_repo"] = REPO
    ok, msg = gh.gh_push({"files": {"a.txt": "x"}})
    assert not ok and "github_bridge_token" in msg
    assert ctx.http_calls == []


# ---------------------------------------------------------------------------
# gh_pull: cursor fetch + fork sync
# ---------------------------------------------------------------------------
def _commit(sha, msg):
    return {"sha": sha, "commit": {"message": msg,
            "author": {"name": "tarelgo", "date": "2026-02-01T10:00:00Z"}}}


def test_pull_fetch_cursor_moves(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload=[_commit("c" * 40, "second"), _commit("a" * 40, "first")]))
    ok, out = gh.gh_pull({})
    assert ok and "2 new commit(s)" in out and "cursor established" in out
    cursors = gh.TARELGO._load_json("cursors.json", {})
    assert cursors[f"{REPO}@main"]["sha"] == "c" * 40
    ctx.queue(http_json(payload=[_commit("d" * 40, "third"), _commit("c" * 40, "second")]))
    ok, out = gh.gh_pull({})
    assert ok and "1 new commit(s)" in out and "third" in out
    cursors = gh.TARELGO._load_json("cursors.json", {})
    assert cursors[f"{REPO}@main"]["sha"] == "d" * 40
    ctx.queue(http_json(payload=[_commit("d" * 40, "third")]))
    ok, out = gh.gh_pull({})
    assert ok and "0 new commit(s)" in out


def test_pull_sync_fork_upstream(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"merge_type": "fast-forward", "message": "ok"}))
    ok, out = gh.gh_pull({"mode": "sync"})
    assert ok and "fast-forward" in out


def test_pull_bad_mode(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, msg = gh.gh_pull({"mode": "rebase"})
    assert not ok and "mode must be" in msg


# ---------------------------------------------------------------------------
# gh_branch / gh_merge / gh_commits
# ---------------------------------------------------------------------------
def test_branch_create_and_list(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"object": {"sha": "BASE"}}))
    ctx.queue(http_json(status=201, payload={}))
    ok, out = gh.gh_branch({"op": "create", "name": "aiki/x"})
    assert ok and "created" in out
    assert json.loads(ctx.http_calls[-1]["body"]) == {"ref": "refs/heads/aiki/x", "sha": "BASE"}
    ctx.queue(http_json(payload=[{"name": "main", "commit": {"sha": "abc"}, "protected": True}]))
    ok, out = gh.gh_branch({"op": "list"})
    assert ok and "main -> abc" in out and "[protected]" in out


def test_merge_conflict_surface(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=409, payload={"message": "Merge Conflict"}))
    ok, out = gh.gh_merge({"base": "dev", "head": "aiki/x"})
    assert not ok and "conflict" in out.lower()
    ctx.queue(http_json(status=204, text=""))
    ok, out = gh.gh_merge({"base": "dev", "head": "aiki/x"})
    assert ok and "already merged" in out
    ctx.queue(http_json(status=201, payload={"sha": "MSHA", "html_url": "u"}))
    ok, out = gh.gh_merge({"base": "dev", "head": "aiki/x"})
    assert ok and "MSHA"[:8] in out


def test_commits_get_and_compare(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"sha": "S", "commit": {"message": "fix: x",
                         "author": {"name": "t", "date": "2026-02-01"}},
                         "stats": {"additions": 5, "deletions": 1},
                         "files": [{"filename": "a.py", "status": "modified",
                                    "additions": 5, "deletions": 1}]}))
    ok, out = gh.gh_commits({"op": "get", "sha": "S"})
    assert ok and "modified a.py +5/-1" in out
    ctx.queue(http_json(payload={"status": "ahead", "ahead_by": 3, "behind_by": 1,
                                 "total_commits": 3, "files": [
                                     {"filename": "b.py", "status": "added",
                                      "additions": 2, "deletions": 0}]}))
    ok, out = gh.gh_commits({"op": "compare", "base": "main", "head": "aiki/x"})
    assert ok and "ahead=3 behind=1" in out and "added b.py +2/-0" in out


# ---------------------------------------------------------------------------
# gh_issue / gh_label / gh_pr
# ---------------------------------------------------------------------------
def test_issue_create_comment_close(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=201, payload={"number": 7, "title": "t: bug", "html_url": "u"}))
    ok, out = gh.gh_issue({"op": "create", "title": "t: bug", "body": "b", "labels": ["bug"]})
    assert ok and "#7" in out
    body = json.loads(ctx.http_calls[-1]["body"])
    assert body["labels"] == ["bug"]
    ctx.queue(http_json(status=201, payload={"html_url": "c"}))
    ok, out = gh.gh_issue({"op": "comment", "number": 7, "body": "looking"})
    assert ok and "commented" in out
    ctx.queue(http_json(payload={"state": "closed"}))
    ok, out = gh.gh_issue({"op": "close", "number": 7})
    assert ok and "closed" in out
    assert json.loads(ctx.http_calls[-1]["body"]) == {"state": "closed"}


def test_issue_list_format(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload=[{"number": 3, "state": "open", "title": "boom",
                                  "user": {"login": "l"}, "labels": [{"name": "bug"}]}]))
    ok, out = gh.gh_issue({"op": "list"})
    assert ok and "#3 [open] boom" in out and "labels=bug" in out


def test_pr_create_merge_and_review(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=201, payload={"number": 12, "html_url": "u"}))
    ok, out = gh.gh_pr({"op": "create", "title": "t", "head": "aiki/x", "base": "main"})
    assert ok and "#12" in out
    body = json.loads(ctx.http_calls[-1]["body"])
    assert body["head"] == "aiki/x" and body["base"] == "main"
    ctx.queue(http_json(payload={"merged": True, "message": "Merged", "sha": "MS"}))
    ok, out = gh.gh_pr({"op": "merge", "number": 12, "merge_method": "squash"})
    assert ok and "squash" in out
    assert ctx.http_calls[-1]["method"] == "PUT"
    ctx.queue(http_json(status=201, payload={}))
    ok, out = gh.gh_pr({"op": "review", "number": 12, "event": "APPROVE", "body": "ship it"})
    assert ok and "APPROVE" in out
    ok, msg = gh.gh_pr({"op": "review", "number": 12, "event": "LGTM"})
    assert not ok and "APPROVE" in msg


def test_pr_merge_hitl_deferred_and_executed(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, out = gh.gh_pr({"op": "merge", "number": 12, "hitl": True})
    assert ok and "HITL" in out and "#42" in out
    assert ctx.http_calls == []          # nothing was sent to GitHub
    assert len(ctx.requests) == 1 and "tarelgo github pr_merge" in ctx.requests[0]["prompt"]
    assert len(gh.TARELGO.deferred) == 1
    rec = gh.TARELGO.deferred[0]
    ctx._approval_results[rec["aid"]] = "approved"
    ctx.queue(http_json(payload={"merged": True, "message": "Merged", "sha": "MS"}))
    gh._hitl_tick()
    assert ctx.http_calls and ctx.http_calls[-1]["method"] == "PUT"
    assert "/pulls/12/merge" in ctx.http_calls[-1]["url"]
    assert gh.TARELGO.deferred == []
    events = [n for n, _ in ctx.events]
    assert "custom.tarelgo.github.deferred.executed" in events


def test_pr_merge_hitl_rejected_dropped(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, out = gh.gh_push({"files": {"a.txt": "x"}, "hitl": True})
    assert ok and "HITL" in out
    rec = gh.TARELGO.deferred[0]
    ctx._approval_results[rec["aid"]] = "rejected"
    gh._hitl_tick()
    assert gh.TARELGO.deferred == [] and ctx.http_calls == []
    assert gh.TARELGO.stats["deferred_rejected"] == 1


def test_push_hitl_deferred_then_executed(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, out = gh.gh_push({"branch": "aiki/x", "message": "tarelgo: fix",
                          "files": {"a.txt": "AAA"}, "hitl": True})
    assert ok and "HITL" in out
    assert "a.txt" in ctx.requests[0]["prompt"] and "aiki/x" in ctx.requests[0]["prompt"]
    rec = gh.TARELGO.deferred[0]
    assert "hitl" not in rec["params"]  # strip before store — no re-defer loop
    ctx._approval_results[rec["aid"]] = "approved"
    ctx.queue(http_json(payload={"object": {"sha": "BASE"}}))
    ctx.queue(http_json(payload={"tree": {"sha": "BASETREE"}}))
    ctx.queue(http_json(status=201, payload={"sha": "B1"}))
    ctx.queue(http_json(status=201, payload={"sha": "T1"}))
    ctx.queue(http_json(status=201, payload={"sha": "C1"}))
    ctx.queue(http_json(status=200, payload={}))
    gh._hitl_tick()
    assert "pushed 1 file(s)" in ctx.logs[-1][1] or any("push.ok" == r["event"] for r in ctx.audit_lines())
    assert gh.TARELGO.deferred == []
    assert gh.TARELGO.stats["pushes"] == 1


# ---------------------------------------------------------------------------
# gh_repo: get / list / create / delete (always HITL)
# ---------------------------------------------------------------------------
def test_repo_get_list_create(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"full_name": REPO, "private": True, "default_branch": "main",
                                 "stargazers_count": 5, "html_url": "u"}))
    ok, out = gh.gh_repo({})
    assert ok and "tarelgo/aia [private]" in out
    ctx.queue(http_json(payload=[{"full_name": "o/r", "private": False, "default_branch": "dev",
                                  "stargazers_count": 0, "html_url": "u"}]))
    ok, out = gh.gh_repo({"op": "list"})
    assert ok and "o/r [public]" in out and "default=dev" in out
    ctx.queue(http_json(status=201, payload={"full_name": "tarelgo/new", "html_url": "u"}))
    ok, out = gh.gh_repo({"op": "create", "name": "new", "private": True})
    assert ok and "tarelgo/new" in out


def test_repo_delete_always_hitl(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ok, msg = gh.gh_repo({"op": "delete"})  # no confirm
    assert not ok and "DELETE" in msg
    ok, out = gh.gh_repo({"op": "delete", "confirm": "DELETE", "hitl": False})  # no bypass
    assert ok and "HITL" in out and ctx.http_calls == []
    rec = gh.TARELGO.deferred[0]
    ctx._approval_results[rec["aid"]] = "approved"
    ctx.queue(http_json(status=204, text=""))
    gh._hitl_tick()
    assert ctx.http_calls[-1]["method"] == "DELETE" and "/repos/tarelgo/aia" in ctx.http_calls[-1]["url"]


# ---------------------------------------------------------------------------
# gh_actions / gh_status / gh_search / gh_gists
# ---------------------------------------------------------------------------
def test_actions_dispatch_204(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=204, text=""))
    ok, out = gh.gh_actions({"op": "dispatch", "workflow": "ci.yml", "ref": "aiki/x"})
    assert ok and "dispatched" in out and "HTTP 204" in out
    assert "/workflows/ci.yml/dispatches" in ctx.http_calls[-1]["url"]
    assert json.loads(ctx.http_calls[-1]["body"]) == {"ref": "aiki/x", "inputs": {}}


def test_actions_runs_and_bad_op(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"workflow_runs": [
        {"id": 9, "name": "CI", "status": "completed", "conclusion": "failure",
         "head_branch": "aiki/x", "html_url": "u"}]}))
    ok, out = gh.gh_actions({"op": "runs", "branch": "aiki/x"})
    assert ok and "run 9 [completed/failure]" in out
    ok, msg = gh.gh_actions({"op": "explode"})
    assert not ok and "op must be" in msg


def test_status_combines_checks(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"state": "failure",
                                 "statuses": [{"context": "build", "state": "failure"}]}))
    ctx.queue(http_json(payload={"check_runs": [
        {"name": "lint", "conclusion": "success"},
        {"name": "build", "conclusion": "failure"}]}))
    ok, out = gh.gh_status({})
    assert ok and "state=failure" in out and "build=failure" in out and "lint=success" in out


def test_search_code_and_validation(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"total_count": 1, "items": [
        {"path": "src/a.py", "repository": {"full_name": REPO}}]}))
    ok, out = gh.gh_search({"q": "wait_approval"})
    assert ok and "tarelgo/aia:src/a.py" in out
    ok, msg = gh.gh_search({"q": "x", "type": "snippets"})
    assert not ok and "code|issues|repos|users" in msg


def test_gists_create_get(gh, ctx):
    ctx.queue(http_json(status=201, payload={"id": "g1", "html_url": "u"}))
    ok, out = gh.gh_gists({"op": "create", "files": {"note.md": "hello"},
                           "description": "hand-off"})
    assert ok and "g1" in out
    body = json.loads(ctx.http_calls[-1]["body"])
    assert body["files"]["note.md"]["content"] == "hello"
    ctx.queue(http_json(payload={"description": "d", "html_url": "u",
                                 "files": {"note.md": {"content": "body"}}}))
    ok, out = gh.gh_gists({"op": "get", "id": "g1"})
    assert ok and "body" in out


# ---------------------------------------------------------------------------
# gh_api: raw escape hatch (fail-closed mutations)
# ---------------------------------------------------------------------------
def test_raw_api_get_allowed(gh, ctx):
    ctx.queue(http_json(payload={"full_name": REPO}))
    ok, out = gh.gh_api({"method": "GET", "path": f"/repos/{REPO}"})
    assert ok and "full_name" in out


def test_raw_api_mutations_off_by_default(gh, ctx):
    ok, msg = gh.gh_api({"method": "POST", "path": f"/repos/{REPO}/issues", "body": {"title": "x"}})
    assert not ok and "disabled" in msg
    ok, msg = gh.gh_api({"method": "DELETE", "path": f"/repos/{REPO}/branches/x"})
    assert not ok and "disabled" in msg


def test_raw_api_mutations_with_flag_and_hitl(gh, ctx):
    ctx._cfg["gh_allow_raw_mutations"] = "true"
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(status=201, payload={"ok": True}))
    ok, out = gh.gh_api({"method": "POST", "path": f"/repos/{REPO}/labels", "body": {"name": "aiki"}})
    assert ok and "201" in out
    ctx._cfg["gh_hitl_mutations"] = "true"
    ctx.http_calls.clear()
    ok, out = gh.gh_api({"method": "DELETE", "path": f"/gists/g1"})
    assert ok and "HITL" in out and ctx.http_calls == []


def test_raw_api_path_guards(gh, ctx):
    ok, msg = gh.gh_api({"method": "GET", "path": "repos/o/r"})
    assert not ok and 'starting with "/"' in msg
    ok, msg = gh.gh_api({"method": "GET", "path": "/repos/o/../user"})
    assert not ok and "traversal" in msg
    ok, msg = gh.gh_api({"method": "GET", "path": "/app/installations"})
    assert not ok and "prefix" in msg


# ---------------------------------------------------------------------------
# Webhooks: signature, ingest door, inbox, dedupe
# ---------------------------------------------------------------------------
def _sig(secret, body):
    return "sha256=" + hmac_mod.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


def test_signature_verification(gh):
    secret = "hook-secret"
    body = json.dumps({"zen": "Keep the ground."})
    assert gh.verify_webhook_signature(secret, _sig(secret, body), body)
    assert not gh.verify_webhook_signature(secret, "sha256=" + "0" * 64, body)
    assert not gh.verify_webhook_signature(secret, "md5=abc", body)
    assert not gh.verify_webhook_signature("", _sig(secret, body), body)


def test_ingest_fail_closed_no_raw_body(gh, ctx):
    gh.TARELGO.bind(ctx)
    ctx._secrets["github_webhook_secret"] = "s"
    with pytest.raises(PermissionError):
        gh.on_ingest(ctx, {"headers": {"x-github-event": "push",
                                       "x-hub-signature-256": "sha256=0" * 31 + "0"},
                           "json": {"ref": "x"}})
    assert any(r["event"] == "webhook.rejected" for r in ctx.audit_lines())


def test_ingest_bad_signature_rejected(gh, ctx):
    gh.TARELGO.bind(ctx)
    ctx._secrets["github_webhook_secret"] = "s"
    body = json.dumps({"ref": "refs/heads/main"})
    with pytest.raises(PermissionError):
        gh.on_ingest(ctx, {"headers": {"x-github-event": "push",
                                       "x-hub-signature-256": _sig("wrong", body)},
                           "raw": body, "json": {"ref": "refs/heads/main"}})


def test_ingest_push_accepted_and_emitted(gh, ctx):
    gh.TARELGO.bind(ctx)
    ctx._secrets["github_webhook_secret"] = "s"
    payload = {"ref": "refs/heads/main", "pusher": {"name": "dev"},
               "commits": [{"message": "fix: x"}],
               "repository": {"full_name": REPO}, "compare": "c"}
    body = json.dumps(payload)
    gh.on_ingest(ctx, {"headers": {"x-github-event": "push",
                                   "x-hub-signature-256": _sig("s", body),
                                   "x-github-delivery": "d1"},
                       "raw": body, "json": payload})
    inbox = list(gh.TARELGO.inbox)
    assert len(inbox) == 1 and inbox[0]["event"] == "push" and inbox[0]["repo"] == REPO
    assert "dev pushed 1 commit(s) to main" in inbox[0]["summary"]
    assert any(n == "custom.tarelgo.github.webhook.push" for n, _ in ctx.events)
    # same delivery again -> deduped
    gh.on_ingest(ctx, {"headers": {"x-github-event": "push",
                                   "x-hub-signature-256": _sig("s", body),
                                   "x-github-delivery": "d1"},
                       "raw": body, "json": payload})
    assert len(list(gh.TARELGO.inbox)) == 1


def test_ingest_ping_and_events_feed(gh, ctx):
    gh.TARELGO.bind(ctx)
    ctx._secrets["github_webhook_secret"] = "s"
    ctx._cfg["gh_webhook_require_signature"] = "false"
    gh.on_ingest(ctx, {"headers": {"x-github-event": "ping"},
                       "json": {"zen": "Design for failure.", "hook": {"url": "h"}}})
    ok, out = gh.gh_events({})
    assert ok and "[1] ping" in out and "Design for failure" in out
    ctx.queue(http_json(payload=[{"type": "PushEvent", "actor": {"login": "l"},
                                  "created_at": "t"}]))
    ok, out = gh.gh_events({"op": "feed", "repo": REPO})
    assert ok and "PushEvent l t" in out
    ok, out = gh.gh_events({"op": "clear"})
    assert ok and list(gh.TARELGO.inbox) == []


def test_events_since_seq_filter(gh, ctx):
    gh.TARELGO.bind(ctx)
    ctx._cfg["gh_webhook_require_signature"] = "false"
    for i, ev in enumerate(("push", "issues", "workflow_run"), 1):
        gh.on_ingest(ctx, {"headers": {"x-github-event": ev, "x-github-delivery": f"d{i}"},
                           "json": {"repository": {"full_name": REPO}}})
    ok, out = gh.gh_events({"since_seq": 2})
    assert ok and "[2]" not in out and "[3]" in out
    ok, out = gh.gh_events({"type": "push"})
    assert ok and "push" in out and "issues" not in out


# ---------------------------------------------------------------------------
# Workflow_run webhook -> CI summary; helpers
# ---------------------------------------------------------------------------
def test_workflow_run_summary(gh):
    repo, summary, url = gh.webhook_summary("workflow_run", {
        "repository": {"full_name": REPO},
        "workflow_run": {"name": "CI", "status": "completed", "conclusion": "failure",
                         "head_branch": "main", "html_url": "u"}})
    assert repo == REPO and "CI [completed/failure]" in summary and url == "u"


def test_pure_helpers(gh):
    assert gh._clip("abcdef", 3) == "abc"
    assert gh._short("0123456789") == "01234567"
    assert gh._one_line("first\nsecond", 10) == "first"
    assert gh._as_bool("true") and gh._as_bool("no") is False


def test_normalize_files(gh):
    files, err = gh._normalize_files({"a.txt": "x"})
    assert err == ""
    assert files == [{"path": "a.txt", "content": "x", "encoding": "utf-8", "delete": False}]
    files, err = gh._normalize_files([{"path": "../evil", "content": "x"}])
    assert not files and "bad file path" in err
    files, err = gh._normalize_files([{"path": "bin.png", "content": "Zg==", "encoding": "base64"},
                                      {"path": "gone.txt", "delete": True}])
    assert err == "" and files[0]["encoding"] == "base64" and files[1]["delete"]


# ---------------------------------------------------------------------------
# Lifecycle: on_load / on_unload / on_error + deferred restore
# ---------------------------------------------------------------------------
def test_lifecycle_and_store_restore(gh, ctx):
    gh.TARELGO.deferred = [{"aid": 99, "kind": "push", "params": {"repo": REPO, "files": {"a": "1"}}}]
    gh.TARELGO.save_deferred()
    gh.TARELGO.inbox.clear()
    gh.TARELGO.inbox_add({"seq": 1, "event": "push", "repo": REPO, "summary": "s", "delivery": "dd"})
    gh.TARELGO.inbox_seq = 2
    gh.on_load(ctx)
    assert gh.TARELGO.thread.is_alive()
    assert len(gh.TARELGO.deferred) == 1          # restored from disk
    assert gh.TARELGO.inbox_seq >= 2
    thread = gh.TARELGO.thread
    gh.on_unload(ctx)
    assert not thread.is_alive()
    assert any("loaded" in m for _, m in ctx.logs)
    gh.on_error(ctx, "boom")
    assert any(r["event"] == "plugin.error" for r in ctx.audit_lines())


def test_repo_url_normalized_to_owner_slash_name(gh, ctx):
    ctx._cfg["gh_default_repo"] = REPO
    ctx.queue(http_json(payload={"full_name": "o/r", "private": False,
                                 "default_branch": "main", "stargazers_count": 0,
                                 "html_url": "u"}))
    ok, out = gh.gh_repo({"repo": "https://github.com/o/r"})
    assert ok and "o/r" in out
    assert "/repos/o/r" in ctx.http_calls[-1]["url"]
