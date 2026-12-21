# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tarelgo-github: the pride's GitHub integration (Plugin API 1.4+).

GitHub becomes just another surface the pride can work on: trees READ repos,
files, branches, pull requests, issues and releases; trees WRITE through one
explicit action per side effect (commit a file = push, open/merge a PR,
open/comment/close an issue, publish a release); GitHub EVENTS arrive
through the kernel's /ingest/tarelgo-github door and hand off into REAL
kernel tasks. One plugin, one host allowlist (api.github.com), every call
carrying the TarelGo brand:

    User-Agent: TarelGo-AIA/<kernel version>

Setup (Plugins page -> tarelgo-github):

  token           REQUIRED for every gh_* action: a GitHub token (a
                  fine-grained PAT scoped to the repos you manage is the
                  right choice). Stored Fernet-encrypted, decrypted only at
                  call time, never logged.
  webhook_secret  REQUIRED for the webhook door: the "Secret" value GitHub
                  signs deliveries with (repo -> Settings -> Webhooks).
                  Unsigned or wrongly-signed deliveries are refused
                  outright (fail-closed) — the kernel door already did the
                  bearer-key auth; this is the second, GitHub-native lock.
  default_repo    Optional default "owner/name" so trees can omit repo=.
  default_agent_id  Optional numeric agent id for webhook handoff.
  task_tree_json  Optional action-tree template for the handoff task.
                  Placeholders {{gh_event}} {{gh_repo}} {{gh_title}}
                  {{gh_url}} {{gh_sender}} {{gh_json}} are injected into
                  every string value before submission. Empty = notify_admin
                  with a one-line summary.

Webhook routing (what becomes a task):
  issues.opened / issues.reopened        -> task "GitHub issues: issue #N ..."
  pull_request.opened / .reopened        -> task "GitHub pull_request: PR #N ..."
  push                                   -> task "GitHub push: refs/heads/..."
  release.published                      -> task "GitHub release: tag ..."
  everything else                        -> journalled only (github-events.jsonl)

With default_agent_id empty, recognized events are journalled and logged
but no task is submitted — GitHub never sees a failure storm, the admin
sees the bell. Delivery dedupe rides the x-github-delivery GUID (GitHub
retries; a patrol tree must not double-run).

Composition rule of the house: the plugin carries GitHub traffic, the TASK
carries the plan — webhook -> task -> (llm draft, HITL wait_approval, other
plugins' actions) happens in the tree, not in plugin-to-plugin calls.
"""
import base64
import hashlib
import hmac
import json
import re
import threading
import time
from pathlib import Path

from aia import config as kernel_config  # kernel-internal import: VERSION only

CTX = None

API_BASE = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SEARCH_ENDPOINTS = {"repos": "/search/repositories",
                    "issues": "/search/issues",
                    "code": "/search/code"}
TEXT_CAP = 20_000            # decoded file text cap for gh_file_read
BODY_CAP = 60_000            # comment/PR/issue body cap
JOURNAL = "github-events.jsonl"
JOURNAL_LINE_CAP = 3000
DEDUPE_FILE = "delivery-seen.jsonl"
DEDUPE_H = 24                # GitHub retries inside minutes; a day is plenty
MAX_JOURNAL_ROWS = 5000
RAW_ACCEPT = "application/vnd.github.raw"
JSON_ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"


# ------------------------------------------------------------- tiny helpers
def _scrub(text: str) -> str:
    """Never let the token leak into a detail string or the event bell."""
    out = str(text)
    try:
        tok = CTX.secret("token") if CTX else ""
    except Exception:  # noqa: BLE001 — scrubbing must never fail
        tok = ""
    if tok:
        out = out.replace(tok, "***")
    return out[:400]


def _token() -> str:
    tok = CTX.secret("token") if CTX else ""
    if not tok:
        raise ValueError("no GitHub token — set the 'token' secret on the "
                         "Plugins page (tarelgo-github)")
    return tok


def _repo_of(params: dict) -> str:
    repo = str(params.get("repo") or "").strip().strip("/")
    if not repo and CTX:
        repo = str(CTX.config("default_repo") or "").strip().strip("/")
    if not REPO_RE.match(repo):
        raise ValueError("repo must look like 'owner/name' — pass repo=... "
                         "or set the default_repo config")
    return repo


def _ref_name(value, label: str) -> str:
    """A git ref name a tree is allowed to create: no traversal, no globs,
    no control chars — GitHub's own ref rules, enforced before the call."""
    name = str(value or "").strip().strip("/")
    banned = (" ", "~", "^", ":", "?", "*", "[", "\\", "\n", "\r", "\t")
    if not name or ".." in name or name.startswith(".") or name.endswith("/") \
            or name.endswith(".") or name.endswith(".lock") or any(c in name for c in banned):
        raise ValueError(f"bad {label} ref name: {name[:60]!r}")
    return name


def _int_param(params: dict, key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(params.get(key) or default)))
    except (TypeError, ValueError):
        return default


def _require_number(params: dict, key: str = "number") -> int:
    try:
        number = int(params.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be an integer (an issue or PR number)")
    if number <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return number


def _gh(method: str, path: str, *, json_body=None, params=None,
        accept: str = JSON_ACCEPT) -> dict:
    """One GitHub REST call. Returns {ok, status, json, error} and never
    raises for an HTTP outcome — a 404 or a 422 is a RESULT the tree can
    read and react to. Rate limits / auth problems surface honestly in the
    error excerpt (GitHub's own message, clipped, token scrubbed upstream)."""
    url = API_BASE + path
    if params:
        from urllib.parse import urlencode
        url += "?" + urlencode(params)
    headers = {
        "Authorization": "Bearer " + _token(),
        "Accept": accept,
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "TarelGo-AIA/" + kernel_config.VERSION,  # the brand travels
    }
    body = json.dumps(json_body, ensure_ascii=False) if json_body is not None else None
    resp = CTX.http(method, url, headers=headers, body=body)
    if not resp.get("ok"):
        excerpt = ""
        try:
            excerpt = str((json.loads(resp.get("text") or "{}") or {}).get("message") or "")
        except ValueError:
            excerpt = (resp.get("text") or "")[:200]
        return {"ok": False, "status": resp.get("status", 0), "json": None,
                "error": excerpt or resp.get("error") or f"HTTP {resp.get('status', 0)}"}
    try:
        data = json.loads(resp.get("text") or "null")
    except ValueError:
        data = None
    return {"ok": True, "status": resp.get("status"), "json": data, "error": ""}


def _ok(resp: dict) -> dict:
    """Turn a failed call into a loud, clean ValueError (the _run wrapper
    scrubs and clips it)."""
    if not resp.get("ok"):
        raise ValueError(resp.get("error") or f"GitHub API HTTP {resp.get('status')}")
    return resp.get("json") or {}


def _run(fn, params, run_ctx) -> tuple[bool, str]:
    """Shared action wrapper: never raises, mirrors the payload into
    run_ctx vars ({gh} for later nodes), returns compact JSON as detail."""
    try:
        payload = fn(params or {})
    except Exception as exc:  # noqa: BLE001 — a tree node fails, never the run
        return False, _scrub(exc)
    try:
        run_ctx.setdefault("vars", {})["gh"] = payload
    except Exception:  # noqa: BLE001 — vars are a bonus, not a contract
        pass
    return True, json.dumps(payload, ensure_ascii=False)[:2000]


# ------------------------------------------------------------------ repos
def _repo_get(p: dict) -> dict:
    repo = _repo_of(p)
    data = _ok(_gh("GET", f"/repos/{repo}"))
    return {"full_name": data.get("full_name"), "description": data.get("description"),
            "default_branch": data.get("default_branch"), "private": data.get("private"),
            "html_url": data.get("html_url"), "stars": data.get("stargazers_count"),
            "open_issues": data.get("open_issues_count"), "pushed_at": data.get("pushed_at")}


def _file_read(p: dict) -> dict:
    repo = _repo_of(p)
    path = str(p.get("path") or "").strip().strip("/")
    if not path or ".." in path.split("/"):
        raise ValueError("path must be a repo-relative file path without '..'")
    params = {"ref": str(p.get("ref") or "")} if p.get("ref") else None
    data = _ok(_gh("GET", f"/repos/{repo}/contents/{path}", params=params))
    if isinstance(data, list):
        return {"repo": repo, "path": path, "kind": "dir",
                "entries": [{"name": e.get("name"), "type": e.get("type"),
                             "size": e.get("size")} for e in data[:50]]}
    content = str(data.get("content") or "")
    text = base64.b64decode(content).decode("utf-8", errors="replace") if content else ""
    return {"repo": repo, "path": path, "kind": "file", "sha": data.get("sha"),
            "size": data.get("size"), "html_url": data.get("html_url"),
            "text": text[:TEXT_CAP]}


# ---------------------------------------------------------------- branches
def _branch_list(p: dict) -> dict:
    repo = _repo_of(p)
    data = _ok(_gh("GET", f"/repos/{repo}/branches", params={"per_page": 50}))
    branches = [{"name": b.get("name"), "sha": (b.get("commit") or {}).get("sha"),
                 "protected": b.get("protected")} for b in data if isinstance(b, dict)]
    return {"repo": repo, "count": len(branches), "branches": branches}


def _ref_sha(repo: str, ref: str) -> str:
    if SHA_RE.match(ref):
        return ref
    data = _ok(_gh("GET", f"/repos/{repo}/git/ref/heads/{ref}"))
    return (data.get("object") or {}).get("sha") or ""


def _branch_create(p: dict) -> dict:
    repo = _repo_of(p)
    branch = _ref_name(p.get("branch"), "branch")
    from_ref = str(p.get("from_ref") or "").strip()
    if not from_ref:
        from_ref = _repo_get({"repo": repo}).get("default_branch") or "main"
    sha = _ref_sha(repo, from_ref)
    if not sha:
        raise ValueError(f"cannot resolve head sha of '{from_ref}' in {repo}")
    data = _ok(_gh("POST", f"/repos/{repo}/git/refs",
                   json_body={"ref": f"refs/heads/{branch}", "sha": sha}))
    return {"repo": repo, "branch": branch, "from": from_ref, "sha": sha,
            "ref_url": data.get("url")}


# --------------------------------------------------- push (one-file commit)
def _commit_file(p: dict) -> dict:
    """The push surface: one action = one explicit, reviewed commit of ONE
    file. Content comes from the tree (text) or content_b64 (binary-safe);
    the current file sha is fetched automatically so updates never clobber
    an unseen intermediate commit — a stale sha fails loudly instead."""
    repo = _repo_of(p)
    path = str(p.get("path") or "").strip().strip("/")
    if not path or ".." in path.split("/"):
        raise ValueError("path must be a repo-relative file path without '..'")
    message = str(p.get("message") or "").strip()
    if not message:
        raise ValueError("message (the commit message) is required")
    branch = _ref_name(p["branch"], "branch") if p.get("branch") else ""
    content_b64 = str(p.get("content_b64") or "")
    if not content_b64:
        if p.get("content") is None:
            raise ValueError("content (text) or content_b64 is required")
        content_b64 = base64.b64encode(str(p.get("content")).encode("utf-8")).decode("ascii")
    sha = None
    cur = _gh("GET", f"/repos/{repo}/contents/{path}",
              params={"ref": branch} if branch else None)
    if cur.get("ok") and isinstance(cur.get("json"), dict):
        sha = cur["json"].get("sha")
    body: dict = {"message": message, "content": content_b64}
    if branch:
        body["branch"] = branch
    if sha:
        body["sha"] = sha
    data = _ok(_gh("PUT", f"/repos/{repo}/contents/{path}", json_body=body))
    return {"repo": repo, "path": path, "branch": branch, "created": not bool(sha),
            "commit_sha": (data.get("commit") or {}).get("sha"),
            "html_url": (data.get("content") or {}).get("html_url")}


# ------------------------------------------------------------ pull requests
def _pr_create(p: dict) -> dict:
    repo = _repo_of(p)
    title = str(p.get("title") or "").strip()
    head = _ref_name(p.get("head"), "head")
    if not title:
        raise ValueError("title is required")
    base = str(p.get("base") or "").strip()
    if base:
        base = _ref_name(base, "base")
    else:
        base = _repo_get({"repo": repo}).get("default_branch") or "main"
    data = _ok(_gh("POST", f"/repos/{repo}/pulls",
                   json_body={"title": title, "head": head, "base": base,
                              "body": str(p.get("body") or "")[:BODY_CAP]}))
    return {"number": data.get("number"), "state": data.get("state"),
            "head": head, "base": base, "html_url": data.get("html_url")}


def _pr_list(p: dict) -> dict:
    repo = _repo_of(p)
    state = str(p.get("state") or "open").strip().lower()
    if state not in ("open", "closed", "all"):
        state = "open"
    data = _ok(_gh("GET", f"/repos/{repo}/pulls",
                   params={"state": state, "per_page": 30}))
    pulls = [{"number": r.get("number"), "title": r.get("title"),
              "author": (r.get("user") or {}).get("login"),
              "head": (r.get("head") or {}).get("ref"),
              "base": (r.get("base") or {}).get("ref"),
              "draft": r.get("draft"), "html_url": r.get("html_url")}
             for r in data if isinstance(r, dict)]
    return {"repo": repo, "state": state, "count": len(pulls), "pulls": pulls}


def _pr_comment(p: dict) -> dict:
    repo = _repo_of(p)
    number = _require_number(p)
    body = str(p.get("body") or "").strip()
    if not body:
        raise ValueError("body (the comment text) is required")
    data = _ok(_gh("POST", f"/repos/{repo}/issues/{number}/comments",
                   json_body={"body": body[:BODY_CAP]}))
    return {"repo": repo, "number": number, "comment_url": data.get("html_url")}


def _pr_merge(p: dict) -> dict:
    repo = _repo_of(p)
    number = _require_number(p)
    method = str(p.get("method") or "merge").strip().lower()
    if method not in ("merge", "squash", "rebase"):
        raise ValueError("method must be merge, squash or rebase")
    data = _ok(_gh("PUT", f"/repos/{repo}/pulls/{number}/merge",
                   json_body={"merge_method": method}))
    return {"repo": repo, "number": number, "method": method,
            "merged": bool(data.get("merged")), "merge_sha": data.get("sha")}


# ------------------------------------------------------------------- issues
def _issue_create(p: dict) -> dict:
    repo = _repo_of(p)
    title = str(p.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    labels = p.get("labels")
    body: dict = {"title": title, "body": str(p.get("body") or "")[:BODY_CAP]}
    if isinstance(labels, str) and labels.strip():
        body["labels"] = [x.strip() for x in labels.split(",") if x.strip()][:10]
    elif isinstance(labels, list) and labels:
        body["labels"] = [str(x)[:64] for x in labels][:10]
    data = _ok(_gh("POST", f"/repos/{repo}/issues", json_body=body))
    return {"number": data.get("number"), "state": data.get("state"),
            "html_url": data.get("html_url")}


def _issue_list(p: dict) -> dict:
    repo = _repo_of(p)
    state = str(p.get("state") or "open").strip().lower()
    if state not in ("open", "closed", "all"):
        state = "open"
    data = _ok(_gh("GET", f"/repos/{repo}/issues",
                   params={"state": state, "per_page": 30}))
    # The issues API also returns pull requests; this action is honest about
    # being an ISSUE list and filters them out.
    issues = [{"number": r.get("number"), "title": r.get("title"),
               "author": (r.get("user") or {}).get("login"),
               "labels": [l.get("name") for l in (r.get("labels") or [])][:10],
               "html_url": r.get("html_url")}
              for r in data
              if isinstance(r, dict) and not r.get("pull_request")]
    return {"repo": repo, "state": state, "count": len(issues), "issues": issues}


def _issue_comment(p: dict) -> dict:
    return _pr_comment(p)  # same endpoint, same shape — one honest helper


def _issue_close(p: dict) -> dict:
    repo = _repo_of(p)
    number = _require_number(p)
    if str(p.get("comment") or "").strip():
        _ok(_gh("POST", f"/repos/{repo}/issues/{number}/comments",
                json_body={"body": str(p["comment"])[:BODY_CAP]}))
    data = _ok(_gh("PATCH", f"/repos/{repo}/issues/{number}",
                   json_body={"state": "closed"}))
    return {"repo": repo, "number": number, "state": data.get("state"),
            "html_url": data.get("html_url")}


# ----------------------------------------------------------------- releases
def _release_create(p: dict) -> dict:
    repo = _repo_of(p)
    tag = _ref_name(p.get("tag"), "tag")
    body: dict = {"tag_name": tag,
                  "name": str(p.get("name") or tag)[:200],
                  "body": str(p.get("body") or "")[:BODY_CAP]}
    if p.get("target"):
        body["target_commitish"] = _ref_name(p["target"], "target")
    data = _ok(_gh("POST", f"/repos/{repo}/releases", json_body=body))
    return {"id": data.get("id"), "tag_name": data.get("tag_name"),
            "html_url": data.get("html_url")}


def _release_list(p: dict) -> dict:
    repo = _repo_of(p)
    data = _ok(_gh("GET", f"/repos/{repo}/releases", params={"per_page": 10}))
    releases = [{"tag_name": r.get("tag_name"), "name": r.get("name"),
                 "html_url": r.get("html_url"), "published_at": r.get("published_at"),
                 "prerelease": r.get("prerelease")}
                for r in data if isinstance(r, dict)]
    return {"repo": repo, "count": len(releases), "releases": releases}


# ------------------------------------------------------------------- search
def _search(p: dict) -> dict:
    kind = str(p.get("kind") or "repos").strip().lower()
    if kind not in SEARCH_ENDPOINTS:
        raise ValueError("kind must be repos, issues or code")
    query = str(p.get("q") or "").strip()
    if not query:
        raise ValueError("q (the search query) is required")
    repo = str(p.get("repo") or "").strip().strip("/")
    if repo and kind in ("issues", "code") and REPO_RE.match(repo):
        query = f"{query} repo:{repo}"
    per = _int_param(p, "n", 10, 1, 20)
    data = _ok(_gh("GET", SEARCH_ENDPOINTS[kind],
                   params={"q": query, "per_page": per}))
    items = data.get("items") or []
    if kind == "repos":
        results = [{"full_name": r.get("full_name"), "html_url": r.get("html_url"),
                    "stars": r.get("stargazers_count"),
                    "description": (r.get("description") or "")[:200]}
                   for r in items[:per] if isinstance(r, dict)]
    elif kind == "issues":
        results = [{"number": r.get("number"), "title": r.get("title"),
                    "state": r.get("state"), "html_url": r.get("html_url"),
                    "repo": (r.get("repository_url") or "")
                    .replace("https://api.github.com/repos/", "")}
                   for r in items[:per] if isinstance(r, dict)]
    else:
        results = [{"path": r.get("path"),
                    "repo": (r.get("repository") or {}).get("full_name"),
                    "html_url": r.get("html_url")}
                   for r in items[:per] if isinstance(r, dict)]
    return {"kind": kind, "q": query, "total_count": data.get("total_count"),
            "results": results}


# ------------------------------------------------------- action tree surface
def action_gh_repo_get(params, run_ctx):
    """Repository card -> {gh.full_name}, {gh.default_branch}, ..."""
    return _run(_repo_get, params, run_ctx)


def action_gh_file_read(params, run_ctx):
    """File text (or dir listing) -> {gh.text} / {gh.entries}."""
    return _run(_file_read, params, run_ctx)


def action_gh_branch_list(params, run_ctx):
    """Branch list -> {gh.branches}."""
    return _run(_branch_list, params, run_ctx)


def action_gh_branch_create(params, run_ctx):
    """New branch from a ref -> {gh.branch}, {gh.sha}."""
    return _run(_branch_create, params, run_ctx)


def action_gh_commit_file(params, run_ctx):
    """One-file commit (push) -> {gh.commit_sha}, {gh.html_url}."""
    return _run(_commit_file, params, run_ctx)


def action_gh_pr_create(params, run_ctx):
    """Open a PR -> {gh.number}, {gh.html_url}."""
    return _run(_pr_create, params, run_ctx)


def action_gh_pr_list(params, run_ctx):
    """List PRs -> {gh.pulls}."""
    return _run(_pr_list, params, run_ctx)


def action_gh_pr_comment(params, run_ctx):
    """Comment on a PR -> {gh.comment_url}."""
    return _run(_pr_comment, params, run_ctx)


def action_gh_pr_merge(params, run_ctx):
    """Merge a PR -> {gh.merged}, {gh.merge_sha}."""
    return _run(_pr_merge, params, run_ctx)


def action_gh_issue_create(params, run_ctx):
    """Open an issue -> {gh.number}, {gh.html_url}."""
    return _run(_issue_create, params, run_ctx)


def action_gh_issue_list(params, run_ctx):
    """List issues (PRs filtered out) -> {gh.issues}."""
    return _run(_issue_list, params, run_ctx)


def action_gh_issue_comment(params, run_ctx):
    """Comment on an issue -> {gh.comment_url}."""
    return _run(_issue_comment, params, run_ctx)


def action_gh_issue_close(params, run_ctx):
    """Close an issue (optional comment first) -> {gh.state}."""
    return _run(_issue_close, params, run_ctx)


def action_gh_release_create(params, run_ctx):
    """Publish a release -> {gh.tag_name}, {gh.html_url}."""
    return _run(_release_create, params, run_ctx)


def action_gh_release_list(params, run_ctx):
    """List recent releases -> {gh.releases}."""
    return _run(_release_list, params, run_ctx)


def action_gh_code_search(params, run_ctx):
    """Search repos/issues/code -> {gh.results}, {gh.total_count}."""
    return _run(_search, params, run_ctx)


# ---------------------------------------------------------- webhook door
def _verify_sig(secret: str, body: str, provided: str) -> tuple[bool, str]:
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    got = (provided or "").strip()
    if got.lower().startswith("sha256="):
        got = got[7:].strip()
    if not got:
        return False, f"signature header 'x-hub-signature-256' missing"
    if not hmac.compare_digest(got.lower(), expected):
        return False, "HMAC signature mismatch"
    return True, ""


def _seen_delivery(ctx, delivery: str) -> bool:
    """True if this x-github-delivery GUID arrived within the dedupe window
    (GitHub retries deliveries; a patrol tree must not double-run)."""
    path = Path(ctx.data_path(DEDUPE_FILE))
    now = time.time()
    rows = []
    seen = False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    ts, guid = ln.strip().split("|", 1)
                except ValueError:
                    continue
                if now - float(ts) < DEDUPE_H * 3600:
                    rows.append((ts, guid))
                    if guid == delivery:
                        seen = True
    except FileNotFoundError:
        pass
    if not seen:
        rows.append((str(now), delivery))
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for ts, guid in rows[-MAX_JOURNAL_ROWS:]:
            fh.write(f"{ts}|{guid}\n")
    tmp.replace(path)
    return seen


def _journal(ctx, event: dict, note: str, handled: bool) -> None:
    """One JSONL line per delivery (meta + short excerpt) in the fs jail."""
    payload = event.get("json")
    excerpt = json.dumps(payload, ensure_ascii=False) if payload is not None \
        else str(event.get("raw_text") or "")
    line = {
        "ts": event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "event": (event.get("headers") or {}).get("x-github-event", ""),
        "delivery": (event.get("headers") or {}).get("x-github-delivery", ""),
        "ip": event.get("ip"),
        "handled": handled,
        "note": note[:200],
        "excerpt": excerpt[:800],
    }
    with open(Path(ctx.data_path(JOURNAL)), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")


def _inject(tree: dict, repl: dict) -> dict:
    """Placeholder injection into every string value (walked recursively)."""
    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, str):
            for k, v in repl.items():
                if k in node:
                    node = node.replace(k, v)
            return node
        return node
    return walk(tree)


def _handoff(ctx, gh_event: str, repo: str, title: str, url: str,
             sender: str, payload: dict) -> None:
    """The trail handoff: a signed GitHub event becomes a REAL kernel task
    through ctx.tasks_submit — the kernel keeps every guard (agent active,
    tree validator, per-plugin daily cap)."""
    agent_id = str(ctx.config("default_agent_id") or "").strip()
    if not agent_id:
        ctx.log("warn", f"GitHub {gh_event} on {repo or '?'}: no default_agent_id "
                        f"configured — event journalled only")
        return
    tree_json = str(ctx.config("task_tree_json") or "").strip()
    tree = None
    if tree_json:
        try:
            tree = json.loads(tree_json)
        except ValueError:
            tree = None
    if not isinstance(tree, dict):
        tree = {"act": "notify_admin",
                "params": {"message": "GitHub {{gh_event}} on {{gh_repo}}: "
                                      "{{gh_title}} ({{gh_url}})"}}
    repl = {
        "{{gh_json}}": json.dumps(payload, ensure_ascii=False)[:8000],
        "{{gh_event}}": gh_event,
        "{{gh_repo}}": repo,
        "{{gh_title}}": title,
        "{{gh_url}}": url,
        "{{gh_sender}}": sender,
    }
    ok, detail = ctx.tasks_submit(agent_id, f"GitHub {gh_event}: {title}"[:120],
                                  _inject(tree, repl))
    if ok:
        ctx.log("info", f"GitHub {gh_event} on {repo} -> task: {detail}")
    else:
        ctx.log("warn", f"GitHub {gh_event} handoff refused: {_scrub(detail)}")


def _route_event(ctx, gh_event: str, payload: dict) -> bool:
    """Map one signed delivery onto a handoff. Returns True when the event
    class is recognized (even if no task was configured — logged), False
    for events we only journal."""
    if not isinstance(payload, dict):
        return False
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    sender = str((payload.get("sender") or {}).get("login") or "")
    if gh_event == "issues":
        if str(payload.get("action") or "") not in ("opened", "reopened"):
            return False
        issue = payload.get("issue") or {}
        _handoff(ctx, gh_event, repo,
                 f"issue #{issue.get('number')}: {str(issue.get('title') or '')[:120]}",
                 str(issue.get("html_url") or ""), sender, payload)
        return True
    if gh_event == "pull_request":
        if str(payload.get("action") or "") not in ("opened", "reopened"):
            return False
        pr = payload.get("pull_request") or {}
        _handoff(ctx, gh_event, repo,
                 f"PR #{pr.get('number')}: {str(pr.get('title') or '')[:120]}",
                 str(pr.get("html_url") or ""), sender, payload)
        return True
    if gh_event == "push":
        ref = str(payload.get("ref") or "")
        commits = payload.get("commits") or []
        _handoff(ctx, gh_event, repo,
                 f"push to {ref or '?'} ({len(commits)} commit(s))",
                 str(payload.get("compare") or ""), sender, payload)
        return True
    if gh_event == "release":
        if str(payload.get("action") or "") != "published":
            return False
        rel = payload.get("release") or {}
        _handoff(ctx, gh_event, repo, f"release {rel.get('tag_name', '')}",
                 str(rel.get("html_url") or ""), sender, payload)
        return True
    return False


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4 inbound webhook hook for GitHub deliveries. The
    kernel door already authenticated the per-plugin bearer key, capped the
    body and counted the delivery; THIS layer verifies the GitHub-native
    HMAC (fail-closed — no webhook_secret configured means every delivery
    is refused loudly), dedupes retries and routes the event."""
    global CTX
    CTX = ctx
    headers = event.get("headers") or {}
    body = str(event.get("raw_text") or "")
    try:
        secret = str(ctx.secret("webhook_secret") or "")
    except Exception:  # noqa: BLE001 — undeclared/unset secret == no door
        secret = ""
    if not secret:
        ctx.log("warn", "webhook refused: no webhook_secret set — GitHub "
                        "deliveries are refused until it is configured")
        raise ValueError("webhook_secret is not configured")
    ok, err = _verify_sig(secret, body, headers.get("x-hub-signature-256", ""))
    if not ok:
        ctx.log("warn", f"webhook signature rejected: {err}")
        raise ValueError(f"signature rejected: {err}")
    delivery = str(headers.get("x-github-delivery") or "").strip()
    if delivery and _seen_delivery(ctx, delivery):
        _journal(ctx, event, "skipped duplicate delivery", handled=False)
        ctx.log("info", f"delivery {delivery[:12]} skipped (retry within {DEDUPE_H}h)")
        return
    gh_event = str(headers.get("x-github-event") or "unknown").strip()
    payload = event.get("json") if isinstance(event.get("json"), dict) else {}
    handled = _route_event(ctx, gh_event, payload)
    _journal(ctx, event,
             f"event {gh_event}: {'handed off' if handled else 'journalled only'}",
             handled=handled)
    if not handled:
        ctx.log("info", f"GitHub event '{gh_event}' journalled (no task class for it)")
