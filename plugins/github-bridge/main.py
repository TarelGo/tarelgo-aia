# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — github-bridge (official TarelGo Development plugin).

Gives AIKI hands on GitHub through the REST API (api.github.com). Not a
messenger transport — this is the "AIKI acts" plugin: it works with the
repositories the token can reach and covers the everyday surface:

    gh_repo      repos: get / list / create / branches / delete (HITL)
    gh_read      file content (decoded), directory listing, recursive tree
    gh_write     create/update one file (contents API, base64 handled)
    gh_delete    delete one file (HITL-able)
    gh_push      multi-file atomic commit (blobs -> tree -> commit -> ref)
    gh_pull      fetch new commits since the last pull cursor; fork sync
                 (merge-upstream) — "pulls" for Trails
    gh_branch    create / list / get / delete branches
    gh_merge     branch -> branch merge (POST /merges, HITL-able)
    gh_commits   list / get / compare
    gh_issue     create / list / get / comment / edit / close / reopen / assign
    gh_label     repo labels + labels on issues (add / set / remove)
    gh_pr        create / list / get / files / comment / review / merge /
                 close / ready — merge is HITL-able
    gh_release   create / list / latest / get / delete (HITL-able)
    gh_actions   workflows / dispatch / runs / run / jobs / rerun / cancel /
                 artifacts — AIKI dispatches CI and watches it
    gh_status    combined status + check-runs of a ref
    gh_search    code / issues / repos / users
    gh_gists     create / list / get / delete — quick hand-off artifacts
    gh_events    webhook inbox (or GET /events feed) — what happened since
                 the last check, ready to be handed to a task / Trail
    gh_api       raw REST escape hatch, path-prefix allowlisted, mutations
                 disabled until gh_allow_raw_mutations=true (HITL-able)

Inbound: GitHub webhooks on the kernel ingest door. X-Hub-Signature-256 is
verified against github_webhook_secret (fail-closed); deliveries are cached
in the plugin inbox and re-emitted on the event bus as
custom.tarelgo.github.webhook.<event> — a push or a failed CI run can hand
work straight into a Trail; gh_events reads the inbox.

HITL: destructive ops (push / merge / release / delete / raw mutations) can
defer to a kernel approval (params.hitl=true or config gh_hitl_mutations);
the stored op executes automatically when the verdict is "approve", a repo
delete ALWAYS defers. Silence before the TTL is a REJECT (kernel fail-safe).

Fail-closed: no github_bridge_token -> every op refuses; writes into
gh_protected_paths (.github/** by default) and pushes into
gh_protected_branches are refused; secrets only in the kernel secrets
store; audit lines to data/plugins/.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import re
import threading
import time
from collections import deque
from urllib.parse import quote, urlencode

PLUGIN_NAME = "github-bridge"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"                     # current REST API version
ACCEPT_JSON = "application/vnd.github+json"

RESULT_MAX = 500                               # action result fed to the LLM
PROMPT_MAX = 1500                              # HITL approval prompt
FILE_CLIP_DEFAULT = 20000                      # ctx.http bodies cap ~20 KB
PUSH_FILES_MAX = 20                            # files per atomic push
PER_PAGE_MAX = 100                             # GitHub per_page hard cap
TREE_ENTRIES_MAX = 300
INBOX_MAX = 100                                # cached webhook deliveries
SUMMARY_LINE_MAX = 160
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)               # 429/5xx exponential ladder

DEFAULT_PROTECTED_PATHS = ".github/**"         # writes into CI never by default
DEFAULT_PROTECTED_BRANCHES = ""                # empty = no branch is sacred
RAW_PREFIXES = ("/repos/", "/user/", "/orgs/", "/search/", "/gists/", "/git/")
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
WEBHOOK_EVENTS = ["push", "pull_request", "issues", "issue_comment",
                  "workflow_run", "release", "ping"]

GITHUB_REPO_URL_RE = re.compile(r"^(https?://)?(www\.)?github\.com/")


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _as_bool(value, default: bool = False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _short(sha: str) -> str:
    return str(sha or "")[:8]


def _one_line(text: str, limit: int = SUMMARY_LINE_MAX) -> str:
    return _clip(((text or "").strip().splitlines() or [""])[0], limit)


def _epoch(date: str) -> float:
    """'2026-02-01T10:00:00Z' -> epoch seconds (0 on garbage)."""
    try:
        return time.mktime(time.strptime((date or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


class TarelgoHub:
    """The main plugin variable — the TarelGo brand hub.

    Kernel context, brand constants, the GitHub REST wrapper, the webhook
    inbox, deferred HITL ops and every observability primitive (event bell
    log, JSONL audit, event bus emit).
    """

    def __init__(self, plugin: str, platform: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.platform = platform
        self.event_ns = f"custom.{BRAND}.{platform}"   # custom.tarelgo.github.*
        self.log_tag = f"[{BRAND}:{plugin}]"
        self.inbox: deque = deque(maxlen=INBOX_MAX)  # webhook deliveries
        self.inbox_seq = 1
        self.deliveries: set = set()                 # X-GitHub-Delivery dedupe
        self.deferred: list = []                     # pending HITL ops
        self.branch_cache: dict = {}                 # repo -> default branch
        self.stop = threading.Event()
        self.thread = None
        self.stats = {"ops": 0, "pushes": 0, "webhooks": 0,
                      "deferred_executed": 0, "deferred_rejected": 0, "errors": 0}
        self._warned: set = set()

    # -- lifecycle -----------------------------------------------------------
    def bind(self, ctx) -> None:
        self.ctx = ctx

    # -- kernel accessors ------------------------------------------------------
    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_bool(self, key: str, default: bool = False) -> bool:
        try:
            value = self.ctx.config(key)
        except Exception:
            value = None
        if value is None or str(value).strip() == "":
            return default          # unset config -> the fail-closed default
        return _as_bool(value, default)

    def cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(int(self.cfg(key, str(default)) or default), high))
        except Exception:
            return default

    def secret(self, key: str) -> str:
        try:
            value = self.ctx.secret(key)
        except Exception:
            return ""
        return (value or "").strip()

    # -- observability ---------------------------------------------------------
    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "origin": self.brand, "plugin": self.plugin, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass  # fs disabled — audit degrades to the event bell
        return record

    def emit(self, name: str, data) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}", _clip_obj(data, 6000))
        except Exception:
            pass  # event bus is optional sugar — never break the op path

    # -- http with exponential backoff -----------------------------------------
    def http_json(self, method: str, url: str, headers=None, body=None,
                  timeout: float = 20.0, attempts: int = 3) -> dict:
        """One HTTP call through ctx.http; 429/5xx (and GitHub secondary rate
        limit 403s) walk the backoff ladder, other 4xx are the caller's call."""
        last = {"ok": False, "status": 0, "json": None, "text": "", "error": "not attempted"}
        for attempt in range(max(1, attempts)):
            if attempt:
                time.sleep(BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)])
            try:
                res = self.ctx.http(method, url, headers=headers or {}, body=body, timeout=timeout)
            except Exception as exc:
                last = {"ok": False, "status": 0, "json": None, "text": "",
                        "error": f"{type(exc).__name__}: {exc}"}
                continue
            status = int(res.get("status") or 0)
            text = res.get("text") or ""
            parsed = None
            if text:
                try:
                    parsed = json.loads(text)
                except Exception:
                    parsed = None
            last = {"ok": bool(res.get("ok")), "status": status, "json": parsed,
                    "text": text, "error": res.get("error")}
            rate_limited = status == 403 and "rate limit" in text.lower()
            if last["ok"] and status < 500 and not rate_limited:
                return last
            if status == 429 or status >= 500 or rate_limited:
                self.log("warn", f"HTTP {status} — exponential backoff, retry {attempt + 1}/{attempts}")
                continue
            return last  # other 4xx: caller decides
        return last

    def api(self, method: str, path: str, query: dict | None = None,
            body: dict | None = None, attempts: int = 3) -> dict:
        """One GitHub REST call. Returns {ok, status, data, error}; ok means
        2xx (204 -> data={}). 201/202/204 are all fine — callers branch on ok."""
        token = self.secret("github_bridge_token")
        if not token:
            return {"ok": False, "status": 0, "data": None,
                    "error": "no github_bridge_token — set the secret on the Plugins page"}
        clean = "/" + str(path or "").lstrip("/")
        url = API_BASE + clean
        if query:
            url += "?" + urlencode({k: v for k, v in query.items() if v is not None and v != ""})
        headers = {"Authorization": f"Bearer {token}", "Accept": ACCEPT_JSON,
                   "X-GitHub-Api-Version": API_VERSION, "Content-Type": "application/json"}
        payload = json.dumps(body, ensure_ascii=False) if body is not None else None
        started = time.monotonic()
        res = self.http_json(method, url, headers=headers, body=payload,
                             timeout=20.0, attempts=attempts)
        latency_ms = int((time.monotonic() - started) * 1000)
        status = int(res.get("status") or 0)
        data = res.get("json")
        if status == 204:                       # no content — success for dispatch/rerun
            data = {}
        ok = status < 300 and bool(res.get("ok"))
        error = res.get("error")
        if not ok and isinstance(data, dict) and data.get("message"):
            error = data.get("message")         # GitHub errors carry a message
        return {"ok": ok, "status": status, "data": data,
                "error": _clip(error or "", 300), "latency_ms": latency_ms,
                "url": url, "method": method}

    def call(self, method: str, path: str, query=None, body=None, attempts: int = 3) -> dict:
        """api() + audit + stats — every real op goes through here."""
        res = self.api(method, path, query=query, body=body, attempts=attempts)
        self.stats["ops"] += 1
        if res["ok"]:
            return res
        self.stats["errors"] += 1
        self.audit("op.failed", method=method, path=_clip(path, 200),
                   http=res["status"], error=res["error"])
        self.emit("op.failed", {"method": method, "path": _clip(path, 200),
                                "http": res["status"], "error": res["error"]})
        return res

    # -- config helpers ---------------------------------------------------------
    def default_repo(self, params: dict) -> str:
        repo = str((params or {}).get("repo") or "").strip()
        repo = GITHUB_REPO_URL_RE.sub("", repo).strip("/")
        return repo or self.cfg("gh_default_repo")

    def default_branch(self, repo: str, params: dict | None = None) -> str:
        given = str((params or {}).get("branch") or "").strip()
        if given:
            return given
        cfg_branch = self.cfg("gh_default_branch")
        if cfg_branch:
            return cfg_branch
        if repo in self.branch_cache:
            return self.branch_cache[repo]
        res = self.api("GET", f"/repos/{repo}")
        branch = str(((res.get("data") or {}).get("default_branch")) or "main")
        self.branch_cache[repo] = branch
        return branch

    def protected_paths(self) -> list:
        return [p.strip().replace("**", "*")
                for p in self.cfg("gh_protected_paths", DEFAULT_PROTECTED_PATHS).replace(" ", "").split(",")
                if p.strip()]

    def protected_branches(self) -> list:
        return [b.strip() for b in self.cfg("gh_protected_branches", DEFAULT_PROTECTED_BRANCHES).replace(" ", "").split(",")
                if b.strip()]

    # -- fs-backed stores --------------------------------------------------------
    def _load_json(self, rel: str, default):
        try:
            with open(self.ctx.data_path(rel), "r", encoding="utf-8") as fh:
                return json.loads(fh.read() or "null")
        except Exception:
            return default

    def _save_json(self, rel: str, value) -> None:
        try:
            with open(self.ctx.data_path(rel), "w", encoding="utf-8") as fh:
                fh.write(json.dumps(value, ensure_ascii=False))
        except Exception:
            pass

    def load_stores(self) -> None:
        """Inbox + deferred ops survive plugin reloads."""
        saved = self._load_json("deferred.json", []) or []
        self.deferred = [r for r in saved if isinstance(r, dict) and r.get("aid")]
        saved_inbox = [r for r in (self._load_json("inbox.jsonl", None) or []) if isinstance(r, dict)]
        if saved_inbox:
            self.inbox_seq = max(int(r.get("seq") or 0) for r in saved_inbox) + 1
            for line in saved_inbox:
                self.inbox.append(line)
                if line.get("delivery"):
                    self.deliveries.add(line["delivery"])

    def save_deferred(self) -> None:
        self._save_json("deferred.json", self.deferred)

    def inbox_add(self, record: dict) -> None:
        record["seq"] = record.get("seq") or self.inbox_seq
        self.inbox.append(record)
        try:
            with open(self.ctx.data_path("inbox.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass  # fs disabled — inbox lives in memory only


TARELGO = TarelgoHub(PLUGIN_NAME, "github")


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable)
# ---------------------------------------------------------------------------
def _protected(paths) -> list:
    """Which of the given paths hit gh_protected_paths (fnmatch, ** = *)."""
    pats = TARELGO.protected_paths()
    return [p for p in paths if any(fnmatch.fnmatch(str(p), pat) for pat in pats)]


def _branch_is_protected(branch: str) -> bool:
    return any(fnmatch.fnmatch(branch, b) for b in TARELGO.protected_branches())


def _fmt_repo(r: dict) -> str:
    vis = "private" if r.get("private") else "public"
    return (f"{r.get('full_name')} [{vis}] default={r.get('default_branch')} "
            f"stars={r.get('stargazers_count', 0)} {r.get('html_url')}")


def _fmt_commit(c: dict) -> str:
    sha = _short(c.get("sha"))
    commit = c.get("commit") or {}
    msg = _one_line(commit.get("message"), 72)
    author = (commit.get("author") or {}).get("name") or "?"
    date = str((commit.get("author") or {}).get("date") or "")[:10]
    return f"{sha} {author} {date} {msg}"


def _fmt_pr(p: dict) -> str:
    labels = ",".join(l.get("name") or "" for l in (p.get("labels") or [])[:5])
    draft = " draft" if p.get("draft") else ""
    return (f"#{p.get('number')} [{p.get('state')}{draft}] {p.get('title')} "
            f"by {((p.get('user') or {}).get('login')) or '?'} "
            f"{(p.get('head') or {}).get('ref')}->{(p.get('base') or {}).get('ref')} "
            f"{('labels=' + labels) if labels else ''}")


def _fmt_issue(i: dict) -> str:
    pr = " (PR)" if i.get("pull_request") else ""
    return (f"#{i.get('number')} [{i.get('state')}] {i.get('title')}{pr} "
            f"by {((i.get('user') or {}).get('login')) or '?'} "
            f"labels={','.join(l.get('name') or '' for l in (i.get('labels') or [])[:5])}")


def _fmt_run(r: dict) -> str:
    return (f"run {r.get('id')} [{r.get('status')}"
            f"{('/' + r['conclusion']) if r.get('conclusion') else ''}] "
            f"{r.get('name')} @ {r.get('head_branch')} {r.get('html_url')}")


def _fmt_ref(ref: dict) -> str:
    return f"{(ref.get('ref') or '').replace('refs/heads/', '')} -> {_short((ref.get('object') or {}).get('sha'))}"


# ---------------------------------------------------------------------------
# HITL deferred ops (stored op + kernel approval, executed on "approve")
# ---------------------------------------------------------------------------
DEFERRED_KINDS: dict = {}  # kind -> impl(params) -> (bool, str); filled below


def _hitl_wanted(params: dict) -> bool:
    hitl = params.get("hitl")
    if hitl is not None:
        return _as_bool(hitl)
    return TARELGO.cfg_bool("gh_hitl_mutations", False)


def defer_op(kind: str, params: dict, summary: list):
    """Store the op behind a kernel approval. Returns (deferred, message);
    on success message tells AIKI the op will run once the verdict lands."""
    prompt = _clip("tarelgo github " + kind + "\n" + "\n".join(summary), PROMPT_MAX)
    ttl = TARELGO.cfg_int("gh_hitl_ttl_hours", 24, 1, 720)
    try:
        aid = TARELGO.ctx.approval_request(prompt, ttl)
    except Exception as exc:
        return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
    record = {"aid": aid, "kind": kind,
              "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "params": params}
    TARELGO.deferred.append(record)
    TARELGO.save_deferred()
    TARELGO.audit("deferred.pending", aid=aid, kind=kind)
    TARELGO.emit("deferred.pending", {"aid": aid, "kind": kind})
    TARELGO.log("info", f"gh_{kind} deferred behind approval #{aid} (TTL {ttl}h)")
    return True, (f"HITL: approval #{aid} created for gh_{kind} — it executes "
                  f"automatically once approved (silence for {ttl}h = REJECT).")


def _hitl_tick() -> None:
    """One sweep of the deferred queue: approved -> execute, rejected -> drop."""
    if not TARELGO.deferred:
        return
    for record in list(TARELGO.deferred):
        aid = record.get("aid")
        try:
            raw = TARELGO.ctx.approval_result(aid)
        except Exception as exc:
            TARELGO.log("warn", f"approval_result #{aid} failed: {type(exc).__name__}: {exc}")
            continue
        state = str(raw or "pending").lower()
        if "approv" in state or "apply" in state:
            impl = DEFERRED_KINDS.get(record.get("kind"))
            params = dict(record.get("params") or {})
            params.pop("hitl", None)
            ok, detail = impl(params) if impl else (False, "no executor for this kind")
            TARELGO.stats["deferred_executed"] += 1 if ok else 0
            TARELGO.audit("deferred.executed", aid=aid, kind=record.get("kind"),
                          ok=ok, detail=_clip(detail, 200))
            TARELGO.emit("deferred.executed", {"aid": aid, "kind": record.get("kind"), "ok": ok})
            if not ok:
                TARELGO.log("error", f"deferred gh_{record.get('kind')} #{aid} failed: {detail}")
            TARELGO.deferred.remove(record)
            TARELGO.save_deferred()
        elif any(tag in state for tag in ("reject", "declin", "deni", "expir")):
            TARELGO.stats["deferred_rejected"] += 1
            TARELGO.audit("deferred.rejected", aid=aid, kind=record.get("kind"), state=state)
            TARELGO.emit("deferred.rejected", {"aid": aid, "kind": record.get("kind"), "state": state})
            TARELGO.deferred.remove(record)
            TARELGO.save_deferred()


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.is_set():
        try:
            fn()
        except Exception as exc:  # a loop hiccup must never kill the thread
            TARELGO.log("error", f"background loop error: {type(exc).__name__}: {exc}")
        TARELGO.stop.wait(interval)


# ---------------------------------------------------------------------------
# Content ops: read / write / delete / push / pull
# ---------------------------------------------------------------------------
def _normalize_files(files) -> tuple:
    """[{path, content, encoding, delete}] or {path: content} -> clean list."""
    if isinstance(files, dict):
        files = [{"path": k, "content": v} for k, v in files.items()]
    out, err = [], ""
    for f in files or []:
        if not isinstance(f, dict):
            err = "each file must be an object {path, content, encoding?, delete?}"
            break
        path = str(f.get("path") or "").strip().lstrip("/")
        if not path or ".." in path.split("/"):
            err = f"bad file path: {path!r}"
            break
        enc = str(f.get("encoding") or "utf-8").lower()
        if enc not in ("utf-8", "base64"):
            err = f"encoding must be utf-8|base64 for {path}"
            break
        if f.get("content") is None and not _as_bool(f.get("delete")):
            err = f"file {path} needs content (or delete=true)"
            break
        out.append({"path": path, "content": f.get("content"), "encoding": enc,
                    "delete": _as_bool(f.get("delete"))})
    return out, err


def _push_summary(p: dict, paths: list) -> list:
    return ["kind: push (atomic multi-file commit)",
            f"repo: {TARELGO.default_repo(p) or '(unset!)'}",
            f"branch: {p.get('branch') or TARELGO.cfg('gh_default_branch') or '(default)'}",
            f"message: {_one_line(p.get('message'), 120)}",
            "files: " + ", ".join(paths[:15]) + (" ..." if len(paths) > 15 else "")]


def _push_impl(params: dict) -> tuple:
    """blobs -> tree (base_tree) -> commit -> fast-forward ref update."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_push needs params.repo (or the gh_default_repo config)"
        files, err = _normalize_files(p.get("files"))
        if err:
            return False, err
        deletes = [str(x).lstrip("/") for x in (p.get("delete") or [])]
        paths = [f["path"] for f in files if not f["delete"]] + deletes
        if not paths:
            return False, "gh_push needs files (or delete paths)"
        if len(files) > PUSH_FILES_MAX:
            return False, f"at most {PUSH_FILES_MAX} files per atomic push (split the commit)"
        hits = _protected(paths)
        if hits:
            return False, f"refused: protected paths {hits} (gh_protected_paths)"
        branch = TARELGO.default_branch(repo, p)
        if _branch_is_protected(branch):
            return False, f"refused: branch {branch} is in gh_protected_branches"
        message = _one_line(p.get("message") or f"tarelgo push: {len(paths)} file(s)", 256)
        ref = TARELGO.call("GET", f"/repos/{repo}/git/ref/heads/{quote(branch, safe='')}")
        if not ref["ok"]:
            if ref["status"] != 404 or not _as_bool(p.get("create_branch")):
                return False, f"cannot resolve branch {branch}: {ref['error']} (create_branch=true to create it)"
            base_ref = TARELGO.call("GET", f"/repos/{repo}/git/ref/heads/{quote(TARELGO.default_branch(repo), safe='')}")
            if not base_ref["ok"]:
                return False, f"cannot resolve base branch: {base_ref['error']}"
            created = TARELGO.call("POST", f"/repos/{repo}/git/refs", body={
                "ref": f"refs/heads/{branch}",
                "sha": ((base_ref["data"] or {}).get("object") or {}).get("sha")})
            if not created["ok"]:
                return False, f"cannot create branch {branch}: {created['error']}"
            ref = base_ref
        base_sha = ((ref["data"] or {}).get("object") or {}).get("sha")
        base_commit = TARELGO.call("GET", f"/repos/{repo}/git/commits/{base_sha}")
        if not base_commit["ok"]:
            return False, f"cannot read base commit: {base_commit['error']}"
        base_tree = ((base_commit["data"] or {}).get("tree") or {}).get("sha")
        tree = []
        for f in files:
            if f["delete"]:
                tree.append({"path": f["path"], "mode": "100644", "type": "blob", "sha": None})
                continue
            if f["encoding"] == "base64":
                blob_body = {"content": str(f["content"]), "encoding": "base64"}
            else:
                blob_body = {"content": str(f["content"]), "encoding": "utf-8"}
            blob = TARELGO.call("POST", f"/repos/{repo}/git/blobs", body=blob_body)
            if not blob["ok"]:
                return False, f"blob {f['path']}: {blob['error']}"
            tree.append({"path": f["path"], "mode": "100644", "type": "blob",
                         "sha": (blob["data"] or {}).get("sha")})
        new_tree = TARELGO.call("POST", f"/repos/{repo}/git/trees",
                                body={"base_tree": base_tree, "tree": tree})
        if not new_tree["ok"]:
            return False, f"tree: {new_tree['error']}"
        new_commit = TARELGO.call("POST", f"/repos/{repo}/git/commits", body={
            "message": message, "tree": (new_tree["data"] or {}).get("sha"),
            "parents": [base_sha]})
        if not new_commit["ok"]:
            return False, f"commit: {new_commit['error']}"
        upd = TARELGO.call("PATCH", f"/repos/{repo}/git/refs/heads/{quote(branch, safe='')}",
                           body={"sha": (new_commit["data"] or {}).get("sha"), "force": False})
        if not upd["ok"]:
            return False, f"ref update: {upd['error']} (branch moved underneath? retry gh_push)"
        sha = (new_commit["data"] or {}).get("sha") or ""
        TARELGO.stats["pushes"] += 1
        TARELGO.audit("push.ok", repo=repo, branch=branch, files=paths, commit=_short(sha))
        TARELGO.emit("push", {"repo": repo, "branch": branch, "commit": sha, "files": paths})
        listing = ", ".join(paths[:10]) + (" ..." if len(paths) > 10 else "")
        return True, f"pushed {len(paths)} file(s) to {repo}@{branch} commit {_short(sha)}: {listing}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_push(params, run_ctx=None):
    """Action node: gh_push — multi-file atomic commit via the Git Data API.
    params.files = [{path, content, encoding: utf-8|base64, delete?}] or
    {path: content}; params.delete = [paths]; params.create_branch for new
    branches; params.hitl=true defers the whole push behind a kernel approval."""
    try:
        p = dict(params or {})
        files, err = _normalize_files(p.get("files"))
        if err and not p.get("delete"):
            return False, err
        paths = [f["path"] for f in files] + [str(x).lstrip("/") for x in (p.get("delete") or [])]
        if not paths:
            return False, "gh_push needs files (or delete paths)"
        hits = _protected(paths)
        if hits:
            return False, f"refused: protected paths {hits} (gh_protected_paths)"
        if _hitl_wanted(p):
            deferred, msg = defer_op("push", {k: v for k, v in p.items() if k != "hitl"},
                                     _push_summary(p, paths))
            return (True, msg) if deferred else (False, msg)
        return _push_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_read(params, run_ctx=None):
    """Action node: gh_read — file content (decoded + clipped), directory
    listing or a recursive tree of repo@ref."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_read needs params.repo (or the gh_default_repo config)"
        op = str(p.get("op") or ("tree" if not p.get("path") else "file")).lower()
        ref = p.get("ref") or TARELGO.default_branch(repo, p)
        clip = TARELGO.cfg_int("gh_file_max_chars", FILE_CLIP_DEFAULT, 200, 200000)
        if op in ("file", "dir"):
            path = str(p.get("path") or "").strip().lstrip("/")
            res = TARELGO.call("GET", f"/repos/{repo}/contents/{quote(path, safe='/')}",
                               query={"ref": ref})
            if not res["ok"]:
                return False, f"{repo}@{ref}/{path or '(root)'}: {res['error']}"
            data = res["data"]
            if isinstance(data, list):          # GitHub returns a dir listing
                lines = [f"{'d' if e.get('type') == 'dir' else 'f'} {e.get('path')} ({e.get('size', 0)}b)"
                         for e in data[:TREE_ENTRIES_MAX]]
                more = f"\n[{len(data) - TREE_ENTRIES_MAX} more entries]" if len(data) > TREE_ENTRIES_MAX else ""
                return True, f"{repo}@{ref}/{path or '(root)'} — {len(data)} entries:\n" + "\n".join(lines) + more
            if op == "dir":
                return False, f"{path} is a file — read it with op=file (default)"
            b64 = data.get("content") or ""
            if (data.get("encoding") or "") != "base64":
                return False, (f"{path} is too large for the contents API ({data.get('size')}b) — "
                               f"fetch the blob directly: gh_api path=/repos/{repo}/git/blobs/{data.get('sha')}")
            try:
                text = base64.b64decode(b64).decode("utf-8", "replace")
            except Exception as exc:
                return False, f"decode failed (binary file?): {type(exc).__name__}: {exc}"
            truncated = len(text) > clip
            head = (f"{repo}@{ref}:{path} sha={data.get('sha')} size={data.get('size')}b"
                    + (" [TRUNCATED]" if truncated else ""))
            return True, head + "\n" + text[:clip]
        if op == "tree":
            res = TARELGO.call("GET", f"/repos/{repo}/git/trees/{quote(str(ref), safe='')}",
                               query={"recursive": "1"})
            if not res["ok"]:
                return False, f"tree {repo}@{ref}: {res['error']}"
            data = res["data"] or {}
            entries = data.get("tree") or []
            lines = []
            for e in entries[:TREE_ENTRIES_MAX]:
                size = f"{e.get('size', 0)}b" if e.get("type") == "blob" else "-"
                lines.append(f"{'d' if e.get('type') == 'tree' else 'f'} {e.get('path')} ({size})")
            more = f"\n[{len(entries) - TREE_ENTRIES_MAX} more entries]" if len(entries) > TREE_ENTRIES_MAX else ""
            note = "\n[GitHub truncated the tree — narrow with op=dir or params.ref]" if data.get("truncated") else ""
            return True, (f"{repo}@{ref} — {len(entries)} entries:\n" + "\n".join(lines) + more + note)
        return False, "op must be file|dir|tree"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_write(params, run_ctx=None):
    """Action node: gh_write — create/update one file (contents API).
    params: path, content, encoding utf-8|base64, branch, message, hitl?"""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_write needs params.repo (or the gh_default_repo config)"
        path = str(p.get("path") or "").strip().lstrip("/")
        if not path or ".." in path.split("/"):
            return False, "gh_write needs a safe params.path"
        if p.get("content") is None:
            return False, "gh_write needs params.content"
        if str(p.get("encoding") or "utf-8").lower() not in ("utf-8", "base64"):
            return False, "encoding must be utf-8|base64"
        if _protected([path]):
            return False, f"refused: protected path {path} (gh_protected_paths)"
        branch = TARELGO.default_branch(repo, p)
        if _branch_is_protected(branch):
            return False, f"refused: branch {branch} is in gh_protected_branches"
        if _hitl_wanted(p):
            summary = ["kind: write (single file commit)", f"repo: {repo}",
                       f"path: {path}", f"branch: {branch}",
                       f"message: {_one_line(p.get('message') or f'tarelgo: update {path}', 120)}",
                       f"content: {len(str(p.get('content')))} chars ({p.get('encoding') or 'utf-8'})"]
            deferred, msg = defer_op("write", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        return _write_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _write_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    path = str(p.get("path") or "").strip().lstrip("/")
    branch = TARELGO.default_branch(repo, p)
    enc = str(p.get("encoding") or "utf-8").lower()
    content = str(p.get("content"))
    b64 = content if enc == "base64" else base64.b64encode(content.encode("utf-8")).decode("ascii")
    body = {"message": _one_line(p.get("message") or f"tarelgo: update {path}", 256),
            "content": b64, "branch": branch}
    existing = TARELGO.api("GET", f"/repos/{repo}/contents/{quote(path, safe='/')}", query={"ref": branch})
    updating = existing["ok"] and isinstance(existing["data"], dict)
    if updating:
        body["sha"] = existing["data"].get("sha")   # contents API needs the file sha to update
    res = TARELGO.call("PUT", f"/repos/{repo}/contents/{quote(path, safe='/')}", body=body)
    if not res["ok"]:
        return False, f"write {path}: {res['error']}"
    commit = ((res["data"] or {}).get("commit") or {})
    TARELGO.stats["pushes"] += 1
    TARELGO.audit("write.ok", repo=repo, branch=branch, path=path, commit=_short(commit.get("sha")))
    return True, (f"{'updated' if updating else 'created'} {repo}:{path} @ {branch} "
                  f"commit {_short(commit.get('sha'))} {commit.get('html_url') or ''}".strip())


def gh_delete(params, run_ctx=None):
    """Action node: gh_delete — remove one file (contents API, needs its sha;
    the plugin resolves the sha itself). params: repo, path, branch, message?"""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_delete needs params.repo"
        path = str(p.get("path") or "").strip().lstrip("/")
        if not path or ".." in path.split("/"):
            return False, "gh_delete needs a safe params.path"
        if _protected([path]):
            return False, f"refused: protected path {path} (gh_protected_paths)"
        branch = TARELGO.default_branch(repo, p)
        if _branch_is_protected(branch):
            return False, f"refused: branch {branch} is in gh_protected_branches"
        if _hitl_wanted(p):
            summary = ["kind: delete (single file)", f"repo: {repo}", f"path: {path}",
                       f"branch: {branch}",
                       f"message: {_one_line(p.get('message') or f'tarelgo: delete {path}', 120)}"]
            deferred, msg = defer_op("delete", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        return _delete_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _delete_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    path = str(p.get("path") or "").strip().lstrip("/")
    branch = TARELGO.default_branch(repo, p)
    existing = TARELGO.api("GET", f"/repos/{repo}/contents/{quote(path, safe='/')}", query={"ref": branch})
    if not existing["ok"]:
        return False, f"file {path}: {existing['error']}"
    sha = (existing["data"] or {}).get("sha")
    if not sha:
        return False, f"{path} is a directory — delete files one by one"
    res = TARELGO.call("DELETE", f"/repos/{repo}/contents/{quote(path, safe='/')}", body={
        "message": _one_line(p.get("message") or f"tarelgo: delete {path}", 256),
        "sha": sha, "branch": branch})
    if not res["ok"]:
        return False, f"delete {path}: {res['error']}"
    commit = ((res["data"] or {}).get("commit") or {})
    TARELGO.audit("delete.ok", repo=repo, branch=branch, path=path, commit=_short(commit.get("sha")))
    return True, f"deleted {repo}:{path} @ {branch} commit {_short(commit.get('sha'))}"


def gh_pull(params, run_ctx=None):
    """Action node: gh_pull — 'pulls' for Trails. mode=fetch (default): lists
    commits newer than the persisted per-repo cursor and moves the cursor;
    mode=sync: POST /merge-upstream syncs a fork branch with its upstream."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_pull needs params.repo (or the gh_default_repo config)"
        mode = str(p.get("mode") or "fetch").lower()
        branch = TARELGO.default_branch(repo, p)
        if mode == "sync":
            res = TARELGO.call("POST", f"/repos/{repo}/merge-upstream", body={"branch": branch})
            if not res["ok"]:
                return False, f"sync {repo}@{branch}: {res['error']} (sync works on fork repos)"
            data = res["data"] or {}
            out = (f"synced {repo}@{branch} with upstream: "
                   f"{data.get('merge_type') or 'already up to date'} {(data.get('message') or '')}").strip()
            return True, _clip(out, RESULT_MAX)
        if mode != "fetch":
            return False, "mode must be fetch|sync"
        cursors = TARELGO._load_json("cursors.json", {}) or {}
        key = f"{repo}@{branch}"
        prev = str((cursors.get(key) or {}).get("sha") or "")
        limit = TARELGO.cfg_int("gh_pull_max", 10, 1, 50)
        res = TARELGO.call("GET", f"/repos/{repo}/commits",
                           query={"sha": branch, "per_page": limit, "since": p.get("since")})
        if not res["ok"]:
            return False, f"commits {repo}@{branch}: {res['error']}"
        commits = res["data"] or []
        if not commits:
            return True, f"{repo}@{branch}: no commits"
        lines, fresh = [], 0
        for c in commits:
            if prev and str(c.get("sha") or "").startswith(prev):
                break
            lines.append(_fmt_commit(c))
            fresh += 1
        cursors[key] = {"sha": commits[0].get("sha"),
                        "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        TARELGO._save_json("cursors.json", cursors)
        since_note = " (params.since)" if p.get("since") else ""
        head = (f"{repo}@{branch}: {fresh} new commit(s) since "
                f"{_short(prev) or '(first pull — cursor established)' + since_note}; "
                f"cursor -> {_short(commits[0].get('sha'))}")
        return True, head + ("\n" + "\n".join(lines) if lines else "")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Branches / merges / commits
# ---------------------------------------------------------------------------
def gh_branch(params, run_ctx=None):
    """Action node: gh_branch — op=list (default) | get | create | delete.
    create: params.name (+ params.sha, else the repo default branch head);
    delete refuses protected branches and honors hitl."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_branch needs params.repo"
        op = str(p.get("op") or "list").lower()
        if op == "list":
            res = TARELGO.call("GET", f"/repos/{repo}/branches",
                               query={"per_page": min(int(p.get("per_page") or 30), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"branches {repo}: {res['error']}"
            rows = res["data"] or []
            lines = [f"{b.get('name')} -> {_short((b.get('commit') or {}).get('sha'))}"
                     f"{(' [protected]' if b.get('protected') else '')}" for b in rows]
            return True, f"{repo} branches ({len(rows)}):\n" + "\n".join(lines)
        if op == "get":
            branch = str(p.get("branch") or TARELGO.default_branch(repo))
            res = TARELGO.call("GET", f"/repos/{repo}/branches/{quote(branch, safe='')}")
            if not res["ok"]:
                return False, f"branch {branch}: {res['error']}"
            d = res["data"] or {}
            return True, (f"{repo}:{branch} head={_short((d.get('commit') or {}).get('sha'))} "
                          f"protected={bool(d.get('protected'))}")
        if op == "create":
            name = str(p.get("name") or "").strip()
            if not name or ".." in name:
                return False, "gh_branch op=create needs params.name"
            sha = str(p.get("sha") or "").strip()
            if not sha:
                base = TARELGO.call("GET", f"/repos/{repo}/git/ref/heads/{quote(TARELGO.default_branch(repo), safe='')}")
                if not base["ok"]:
                    return False, f"cannot resolve default branch head: {base['error']}"
                sha = ((base["data"] or {}).get("object") or {}).get("sha")
            res = TARELGO.call("POST", f"/repos/{repo}/git/refs",
                               body={"ref": f"refs/heads/{name}", "sha": sha})
            if not res["ok"]:
                return False, f"create branch {name}: {res['error']}"
            return True, f"created {repo}:{name} from {_short(sha)}"
        if op == "delete":
            name = str(p.get("branch") or p.get("name") or "").strip()
            if not name:
                return False, "gh_branch op=delete needs params.branch"
            if _branch_is_protected(name):
                return False, f"refused: branch {name} is in gh_protected_branches"
            if _hitl_wanted(p):
                summary = ["kind: branch_delete", f"repo: {repo}", f"branch: {name}"]
                deferred, msg = defer_op("branch_delete", {k: v for k, v in p.items() if k != "hitl"}, summary)
                return (True, msg) if deferred else (False, msg)
            res = TARELGO.call("DELETE", f"/repos/{repo}/git/refs/heads/{quote(name, safe='')}")
            if not res["ok"]:
                return False, f"delete branch {name}: {res['error']}"
            return True, f"deleted {repo}:{name}"
        return False, "op must be list|get|create|delete"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_merge(params, run_ctx=None):
    """Action node: gh_merge — POST /merges (branch -> branch, no PR needed).
    params: base, head, commit_message?, hitl? — 409 means conflicts."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_merge needs params.repo"
        base, head = str(p.get("base") or "").strip(), str(p.get("head") or "").strip()
        if not base or not head:
            return False, "gh_merge needs params.base and params.head"
        if _branch_is_protected(base):
            return False, f"refused: base branch {base} is in gh_protected_branches"
        if _hitl_wanted(p):
            summary = ["kind: merge (branch into branch)", f"repo: {repo}",
                       f"merge: {head} -> {base}",
                       f"message: {_one_line(p.get('commit_message') or '(default)', 120)}"]
            deferred, msg = defer_op("merge", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        return _merge_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _merge_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    base, head = str(p.get("base") or "").strip(), str(p.get("head") or "").strip()
    body = {"base": base, "head": head}
    if p.get("commit_message"):
        body["commit_message"] = _one_line(p.get("commit_message"), 256)
    res = TARELGO.call("POST", f"/repos/{repo}/merges", body=body)
    if res["status"] == 204:
        return True, f"{repo}: {head} is already merged into {base} (nothing to do)"
    if not res["ok"]:
        return False, f"merge {head} -> {base}: {res['error']}" + (" (conflicts — resolve manually)" if res["status"] == 409 else "")
    d = res["data"] or {}
    return True, (f"merged {head} -> {repo}:{base} commit {_short(d.get('sha'))} "
                  f"({d.get('html_url') or ''})").strip()


def gh_commits(params, run_ctx=None):
    """Action node: gh_commits — op=list (default; filters path/since/sha) |
    get (message + files +-) | compare (base...head: ahead/behind + files)."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_commits needs params.repo"
        op = str(p.get("op") or "list").lower()
        if op == "list":
            res = TARELGO.call("GET", f"/repos/{repo}/commits", query={
                "sha": p.get("sha") or p.get("branch") or TARELGO.default_branch(repo, p),
                "path": p.get("path"), "since": p.get("since"), "until": p.get("until"),
                "per_page": min(int(p.get("per_page") or 15), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"commits {repo}: {res['error']}"
            rows = res["data"] or []
            return True, f"{repo} commits ({len(rows)}):\n" + "\n".join(_fmt_commit(c) for c in rows)
        if op == "get":
            ref = str(p.get("sha") or p.get("ref") or "").strip()
            if not ref:
                return False, "gh_commits op=get needs params.sha"
            res = TARELGO.call("GET", f"/repos/{repo}/commits/{quote(ref, safe='')}")
            if not res["ok"]:
                return False, f"commit {ref}: {res['error']}"
            d = res["data"] or {}
            files = [f"{f.get('status')} {f.get('filename')} +{f.get('additions', 0)}/-{f.get('deletions', 0)}"
                     for f in (d.get("files") or [])[:30]]
            stats = d.get("stats") or {}
            head = _fmt_commit(d) + f" total +{stats.get('additions', 0)}/-{stats.get('deletions', 0)}"
            return True, head + ("\n" + "\n".join(files) if files else "")
        if op == "compare":
            base, head = str(p.get("base") or "").strip(), str(p.get("head") or "").strip()
            if not base or not head:
                return False, "gh_commits op=compare needs params.base and params.head"
            span = f"{quote(base, safe='')}...{quote(head, safe='')}"
            res = TARELGO.call("GET", f"/repos/{repo}/compare/{span}")
            if not res["ok"]:
                return False, f"compare {base}...{head}: {res['error']}"
            d = res["data"] or {}
            files = [f"{f.get('status')} {f.get('filename')} +{f.get('additions', 0)}/-{f.get('deletions', 0)}"
                     for f in (d.get("files") or [])[:30]]
            return True, (f"{repo} {base}...{head}: {d.get('status')} "
                          f"ahead={d.get('ahead_by')} behind={d.get('behind_by')} "
                          f"commits={d.get('total_commits')} files={len(d.get('files') or [])}"
                          + ("\n" + "\n".join(files) if files else ""))
        return False, "op must be list|get|compare"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Issues / labels / PRs
# ---------------------------------------------------------------------------
def gh_issue(params, run_ctx=None):
    """Action node: gh_issue — op=create|list|get|comment|edit|close|reopen|
    assign. params: repo, number, title, body, labels, state, assignees."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_issue needs params.repo"
        op = str(p.get("op") or "list").lower()
        if op == "create":
            title = _one_line(p.get("title"), 200)
            if not title:
                return False, "gh_issue op=create needs params.title"
            body = {"title": title, "body": _clip(p.get("body") or "", 60000)}
            if p.get("labels"):
                body["labels"] = [str(x) for x in (p["labels"] if isinstance(p["labels"], list) else [p["labels"]])]
            if p.get("assignees"):
                body["assignees"] = [str(x) for x in (p["assignees"] if isinstance(p["assignees"], list) else [p["assignees"]])]
            res = TARELGO.call("POST", f"/repos/{repo}/issues", body=body)
            if not res["ok"]:
                return False, f"create issue: {res['error']}"
            d = res["data"] or {}
            TARELGO.audit("issue.created", repo=repo, number=d.get("number"))
            return True, f"created issue {repo}#{d.get('number')}: {d.get('title')} {d.get('html_url')}"
        if op == "list":
            res = TARELGO.call("GET", f"/repos/{repo}/issues", query={
                "state": p.get("state") or "open", "labels": p.get("labels"),
                "assignee": p.get("assignee"), "sort": p.get("sort") or "updated",
                "per_page": min(int(p.get("per_page") or 20), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"issues {repo}: {res['error']}"
            rows = res["data"] or []
            return True, f"{repo} issues ({p.get('state') or 'open'}, {len(rows)}):\n" + "\n".join(_fmt_issue(i) for i in rows)
        number = p.get("number")
        if op in ("get", "comment", "edit", "close", "reopen", "assign") and not number:
            return False, f"gh_issue op={op} needs params.number"
        if op == "get":
            res = TARELGO.call("GET", f"/repos/{repo}/issues/{int(number)}")
            if not res["ok"]:
                return False, f"issue #{number}: {res['error']}"
            d = res["data"] or {}
            lines = [_fmt_issue(d), _clip(d.get("body") or "(no body)", 2000)]
            if _as_bool(p.get("comments")):
                cres = TARELGO.call("GET", f"/repos/{repo}/issues/{int(number)}/comments",
                                    query={"per_page": min(int(p.get("comments_limit") or 10), PER_PAGE_MAX)})
                for c in (cres["data"] or []):
                    lines.append(f"{(c.get('user') or {}).get('login')}: {_one_line(c.get('body'), 200)}")
            return True, "\n".join(lines)
        if op == "comment":
            text = p.get("body") or p.get("text")
            if not text:
                return False, "gh_issue op=comment needs params.body"
            res = TARELGO.call("POST", f"/repos/{repo}/issues/{int(number)}/comments",
                               body={"body": _clip(text, 60000)})
            if not res["ok"]:
                return False, f"comment #{number}: {res['error']}"
            return True, f"commented {repo}#{number} {(res['data'] or {}).get('html_url') or ''}".strip()
        if op in ("edit", "close", "reopen"):
            body = {}
            if op == "close":
                body["state"] = "closed"
            elif op == "reopen":
                body["state"] = "open"
            else:
                if p.get("title"):
                    body["title"] = _one_line(p["title"], 200)
                if p.get("body"):
                    body["body"] = _clip(p["body"], 60000)
                if p.get("state"):
                    body["state"] = p["state"]
            if not body:
                return False, "gh_issue op=edit needs title/body/state"
            res = TARELGO.call("PATCH", f"/repos/{repo}/issues/{int(number)}", body=body)
            if not res["ok"]:
                return False, f"edit #{number}: {res['error']}"
            return True, f"#{number} -> {((res['data'] or {}).get('state') or 'updated')} ({repo})"
        if op == "assign":
            who = p.get("assignees") or []
            who = who if isinstance(who, list) else [who]
            res = TARELGO.call("POST", f"/repos/{repo}/issues/{int(number)}/assignees",
                               body={"assignees": [str(x) for x in who]})
            if not res["ok"]:
                return False, f"assign #{number}: {res['error']}"
            names = ",".join((a.get("login") or "") for a in ((res["data"] or {}).get("assignees") or []))
            return True, f"#{number} assignees: {names or '(none)'}"
        return False, "op must be create|list|get|comment|edit|close|reopen|assign"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_label(params, run_ctx=None):
    """Action node: gh_label — repo labels + issue labels:
    op=list (default) | create (name,color,description) | add | set | remove."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_label needs params.repo"
        op = str(p.get("op") or "list").lower()
        if op == "list":
            res = TARELGO.call("GET", f"/repos/{repo}/labels",
                               query={"per_page": min(int(p.get("per_page") or 50), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"labels {repo}: {res['error']}"
            rows = res["data"] or []
            return True, f"{repo} labels ({len(rows)}):\n" + "\n".join(
                f"{l.get('name')} #{l.get('color')} {l.get('description') or ''}" for l in rows)
        if op == "create":
            name = str(p.get("name") or "").strip()
            if not name:
                return False, "gh_label op=create needs params.name"
            res = TARELGO.call("POST", f"/repos/{repo}/labels", body={
                "name": name, "color": str(p.get("color") or "ededed").lstrip("#"),
                "description": _clip(p.get("description") or "", 100)})
            if not res["ok"]:
                return False, f"create label: {res['error']}"
            return True, f"created label {name} in {repo}"
        number = p.get("number")
        if op in ("add", "set", "remove") and not number:
            return False, f"gh_label op={op} needs params.number"
        labels = p.get("labels")
        labels = [str(x) for x in labels] if isinstance(labels, list) else ([str(labels)] if labels else [])
        if op in ("add", "set") and not labels:
            return False, f"gh_label op={op} needs params.labels"
        if op == "add":
            res = TARELGO.call("POST", f"/repos/{repo}/issues/{int(number)}/labels", body={"labels": labels})
        elif op == "set":
            res = TARELGO.call("PUT", f"/repos/{repo}/issues/{int(number)}/labels", body={"labels": labels})
        elif op == "remove":
            res = TARELGO.call("DELETE", f"/repos/{repo}/issues/{int(number)}/labels/{quote(labels[0], safe='')}")
        else:
            return False, "op must be list|create|add|set|remove"
        if not res["ok"]:
            return False, f"label {op} #{number}: {res['error']}"
        return True, f"labels on {repo}#{number}: {op} done"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_pr(params, run_ctx=None):
    """Action node: gh_pr — op=create|list|get|files|comment|review|merge|
    close|ready. merge accepts merge_method merge|squash|rebase and defers
    to HITL when asked."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_pr needs params.repo"
        op = str(p.get("op") or "list").lower()
        if op == "create":
            title, head, base = _one_line(p.get("title"), 200), str(p.get("head") or "").strip(), str(p.get("base") or "").strip()
            if not (title and head and base):
                return False, "gh_pr op=create needs title, head, base"
            body = {"title": title, "head": head, "base": base,
                    "body": _clip(p.get("body") or "", 60000),
                    "draft": _as_bool(p.get("draft"))}
            res = TARELGO.call("POST", f"/repos/{repo}/pulls", body=body)
            if not res["ok"]:
                return False, f"create PR: {res['error']}"
            d = res["data"] or {}
            TARELGO.audit("pr.created", repo=repo, number=d.get("number"), head=head, base=base)
            return True, f"opened PR {repo}#{d.get('number')}: {title} {d.get('html_url')}"
        if op == "list":
            res = TARELGO.call("GET", f"/repos/{repo}/pulls", query={
                "state": p.get("state") or "open", "base": p.get("base"),
                "head": p.get("head"), "sort": p.get("sort") or "updated",
                "per_page": min(int(p.get("per_page") or 20), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"PRs {repo}: {res['error']}"
            rows = res["data"] or []
            return True, f"{repo} PRs ({p.get('state') or 'open'}, {len(rows)}):\n" + "\n".join(_fmt_pr(x) for x in rows)
        number = p.get("number")
        if op in ("get", "files", "comment", "review", "merge", "close", "ready") and not number:
            return False, f"gh_pr op={op} needs params.number"
        if op == "get":
            res = TARELGO.call("GET", f"/repos/{repo}/pulls/{int(number)}")
            if not res["ok"]:
                return False, f"PR #{number}: {res['error']}"
            d = res["data"] or {}
            body = _clip((d.get("body") or "(no body)"), 1500)
            return True, (_fmt_pr(d) + f" mergeable={d.get('mergeable')} url={d.get('html_url')}\n{body}")
        if op == "files":
            res = TARELGO.call("GET", f"/repos/{repo}/pulls/{int(number)}/files",
                               query={"per_page": min(int(p.get("per_page") or 30), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"PR #{number} files: {res['error']}"
            rows = res["data"] or []
            lines = [f"{f.get('status')} {f.get('filename')} +{f.get('additions', 0)}/-{f.get('deletions', 0)}"
                     for f in rows]
            return True, f"PR {repo}#{number} files ({len(rows)}):\n" + "\n".join(lines)
        if op == "comment":
            text = p.get("body") or p.get("text")
            if not text:
                return False, "gh_pr op=comment needs params.body"
            res = TARELGO.call("POST", f"/repos/{repo}/issues/{int(number)}/comments",
                               body={"body": _clip(text, 60000)})
            if not res["ok"]:
                return False, f"comment #{number}: {res['error']}"
            return True, f"commented PR {repo}#{number}"
        if op == "review":
            event = str(p.get("event") or "COMMENT").upper()
            if event not in ("APPROVE", "REQUEST_CHANGES", "COMMENT"):
                return False, "event must be APPROVE|REQUEST_CHANGES|COMMENT"
            body = {"event": event}
            if p.get("body"):
                body["body"] = _clip(p["body"], 60000)
            res = TARELGO.call("POST", f"/repos/{repo}/pulls/{int(number)}/reviews", body=body)
            if not res["ok"]:
                return False, f"review #{number}: {res['error']}"
            return True, f"review {event} submitted on {repo}#{number}"
        if op == "merge":
            if _hitl_wanted(p):
                summary = ["kind: pr_merge", f"repo: {repo}", f"PR: #{number}",
                           f"method: {p.get('merge_method') or 'merge'}"]
                deferred, msg = defer_op("pr_merge", {k: v for k, v in p.items() if k != "hitl"}, summary)
                return (True, msg) if deferred else (False, msg)
            return _pr_merge_impl(p)
        if op == "close":
            res = TARELGO.call("PATCH", f"/repos/{repo}/pulls/{int(number)}", body={"state": "closed"})
            if not res["ok"]:
                return False, f"close #{number}: {res['error']}"
            return True, f"PR {repo}#{number} closed"
        if op == "ready":
            res = TARELGO.call("PATCH", f"/repos/{repo}/pulls/{int(number)}", body={"draft": False})
            if not res["ok"]:
                return False, f"ready #{number}: {res['error']}"
            return True, f"PR {repo}#{number} marked ready for review"
        return False, "op must be create|list|get|files|comment|review|merge|close|ready"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _pr_merge_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    number = int(p.get("number") or 0)
    method = str(p.get("merge_method") or "merge").lower()
    if method not in ("merge", "squash", "rebase"):
        return False, "merge_method must be merge|squash|rebase"
    body = {"merge_method": method}
    if p.get("commit_title"):
        body["commit_title"] = _one_line(p["commit_title"], 256)
    if p.get("commit_message"):
        body["commit_message"] = _clip(p["commit_message"], 60000)
    res = TARELGO.call("PUT", f"/repos/{repo}/pulls/{number}/merge", body=body)
    if not res["ok"]:
        why = {405: " (PR not mergeable / branch protected)", 409: " (conflicts)"}.get(res["status"], "")
        return False, f"merge #{number}: {res['error']}{why}"
    d = res["data"] or {}
    return True, f"merged PR {repo}#{number} ({method}): {d.get('message')} sha {_short(d.get('sha'))}"


# ---------------------------------------------------------------------------
# Releases
# ---------------------------------------------------------------------------
def gh_release(params, run_ctx=None):
    """Action node: gh_release — op=create (tag_name required; hitl-able) |
    list | latest | get (tag) | delete (hitl-able). Asset uploads need binary
    transport and stay on the roadmap."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_release needs params.repo"
        op = str(p.get("op") or "latest").lower()
        if op in ("create", "delete") and _hitl_wanted(p):
            summary = [f"kind: release ({op})", f"repo: {repo}",
                       f"tag: {p.get('tag_name') or '?'}",
                       f"name: {_one_line(p.get('name') or p.get('tag_name'), 120)}"]
            deferred, msg = defer_op("release", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        return _release_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _release_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    op = str(p.get("op") or "latest").lower()
    if op == "create":
        tag = str(p.get("tag_name") or "").strip()
        if not tag:
            return False, "gh_release op=create needs params.tag_name"
        res = TARELGO.call("POST", f"/repos/{repo}/releases", body={
            "tag_name": tag, "target_commitish": p.get("target_commitish"),
            "name": _one_line(p.get("name") or tag, 200),
            "body": _clip(p.get("body") or "", 60000),
            "draft": _as_bool(p.get("draft")), "prerelease": _as_bool(p.get("prerelease"))})
        if not res["ok"]:
            return False, f"create release {tag}: {res['error']}"
        d = res["data"] or {}
        return True, f"released {repo} {d.get('tag_name')} {d.get('html_url')}"
    if op == "list":
        res = TARELGO.call("GET", f"/repos/{repo}/releases",
                           query={"per_page": min(int(p.get("per_page") or 10), PER_PAGE_MAX)})
        if not res["ok"]:
            return False, f"releases {repo}: {res['error']}"
        rows = res["data"] or []
        lines = [f"{r.get('tag_name')} {(r.get('name') or '')}"
                 f"{' draft' if r.get('draft') else ''}{' pre' if r.get('prerelease') else ''}"
                 f" {r.get('published_at') or ''}" for r in rows]
        return True, f"{repo} releases ({len(rows)}):\n" + "\n".join(lines)
    if op == "latest":
        res = TARELGO.call("GET", f"/repos/{repo}/releases/latest")
        if not res["ok"]:
            return False, f"latest release: {res['error']}"
        d = res["data"] or {}
        assets = ", ".join(a.get("name") or "" for a in (d.get("assets") or []))
        return True, (f"{repo} latest: {d.get('tag_name')} ({d.get('name')}) "
                      f"published={d.get('published_at')}"
                      + (f" assets: {assets}" if assets else "") + f" {d.get('html_url')}").strip()
    if op == "get":
        tag = str(p.get("tag_name") or "").strip()
        if not tag:
            return False, "gh_release op=get needs params.tag_name"
        res = TARELGO.call("GET", f"/repos/{repo}/releases/tags/{quote(tag, safe='')}")
        if not res["ok"]:
            return False, f"release {tag}: {res['error']}"
        d = res["data"] or {}
        return True, f"{repo} release {d.get('tag_name')}: {_clip(d.get('body') or '(no notes)', 1000)}"
    if op == "delete":
        tag = str(p.get("tag_name") or "").strip()
        if not tag:
            return False, "gh_release op=delete needs params.tag_name"
        got = TARELGO.api("GET", f"/repos/{repo}/releases/tags/{quote(tag, safe='')}")
        if not got["ok"]:
            return False, f"release {tag}: {got['error']}"
        rid = (got["data"] or {}).get("id")
        res = TARELGO.call("DELETE", f"/repos/{repo}/releases/{rid}")
        if not res["ok"]:
            return False, f"delete release {tag}: {res['error']}"
        return True, f"deleted release {repo} {tag} (git tag itself is left alone)"
    return False, "op must be create|list|latest|get|delete"


# ---------------------------------------------------------------------------
# Repos (top-level) / Actions CI / status / search / gists / inbox / raw API
# ---------------------------------------------------------------------------
def gh_repo(params, run_ctx=None):
    """Action node: gh_repo — op=get (default) | list | create | branches |
    delete. Deleting a repo ALWAYS defers to HITL and needs
    params.confirm="DELETE" — the one op with no bypass."""
    try:
        p = dict(params or {})
        op = str(p.get("op") or "get").lower()
        if op == "list":
            per = min(int(p.get("per_page") or 30), PER_PAGE_MAX)
            if p.get("org"):
                res = TARELGO.call("GET", f"/orgs/{quote(str(p['org']), safe='')}/repos",
                                   query={"per_page": per, "sort": p.get("sort") or "pushed",
                                          "type": p.get("type")})
            else:
                res = TARELGO.call("GET", "/user/repos", query={
                    "per_page": per, "sort": p.get("sort") or "pushed",
                    "affiliation": p.get("affiliation") or "owner,collaborator"})
            if not res["ok"]:
                return False, f"repos list: {res['error']}"
            rows = res["data"] or []
            return True, f"repos ({len(rows)}):\n" + "\n".join(_fmt_repo(r) for r in rows)
        if op == "create":
            name = str(p.get("name") or "").strip()
            if not name or "/" in name or ".." in name:
                return False, "gh_repo op=create needs a bare params.name"
            res = TARELGO.call("POST", "/user/repos", body={
                "name": name, "private": _as_bool(p.get("private")),
                "description": _clip(p.get("description") or "", 350),
                "auto_init": _as_bool(p.get("auto_init"))})
            if not res["ok"]:
                return False, f"create repo {name}: {res['error']}"
            d = res["data"] or {}
            TARELGO.audit("repo.created", repo=d.get("full_name"))
            return True, f"created repo {d.get('full_name')} {d.get('html_url')}"
        if op == "branches":
            return gh_branch({**p, "op": "list"}, run_ctx)
        if op == "delete":
            repo = TARELGO.default_repo(p)
            if not repo:
                return False, "gh_repo op=delete needs params.repo"
            if str(p.get("confirm") or "").strip() != "DELETE":
                return False, 'refused: repo delete needs params.confirm="DELETE" (and it will still ask a human)'
            summary = ["kind: repo_delete (irreversible)", f"repo: {repo}"]
            deferred, msg = defer_op("repo_delete", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        # default: get one repo
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_repo needs params.repo (or the gh_default_repo config)"
        res = TARELGO.call("GET", f"/repos/{repo}")
        if not res["ok"]:
            return False, f"repo {repo}: {res['error']}"
        d = res["data"] or {}
        extra = "" if not p.get("verbose") else (
            f"\nlanguage={d.get('language')} pushed={d.get('pushed_at')} "
            f"open_issues={d.get('open_issues_count')} fork={bool(d.get('fork'))}")
        return True, _fmt_repo(d) + extra
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _repo_delete_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    if str(p.get("confirm") or "").strip() != "DELETE":
        return False, 'refused: repo delete needs params.confirm="DELETE"'
    res = TARELGO.call("DELETE", f"/repos/{repo}")
    if not res["ok"]:
        return False, f"delete repo {repo}: {res['error']}"
    return True, f"deleted repo {repo} (irreversible — done under approval #{p.get('_aid', '-')})"


def _branch_delete_impl(params: dict) -> tuple:
    p = dict(params or {})
    repo = TARELGO.default_repo(p)
    name = str(p.get("branch") or p.get("name") or "").strip()
    if _branch_is_protected(name):
        return False, f"refused: branch {name} is in gh_protected_branches"
    res = TARELGO.call("DELETE", f"/repos/{repo}/git/refs/heads/{quote(name, safe='')}")
    if not res["ok"]:
        return False, f"delete branch {name}: {res['error']}"
    return True, f"deleted {repo}:{name}"


def gh_actions(params, run_ctx=None):
    """Action node: gh_actions — GitHub Actions CI:
    op=workflows | dispatch (workflow, ref, inputs) | runs | run | jobs |
    rerun | cancel | artifacts. dispatch answers 204 = success."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_actions needs params.repo"
        op = str(p.get("op") or "runs").lower()
        base = f"/repos/{repo}/actions"
        if op == "workflows":
            res = TARELGO.call("GET", f"{base}/workflows",
                               query={"per_page": min(int(p.get("per_page") or 30), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"workflows: {res['error']}"
            rows = ((res["data"] or {}).get("workflows")) or []
            lines = [f"{w.get('name')} [{w.get('state')}] {(w.get('path') or '').split('/')[-1]} id={w.get('id')}"
                     for w in rows]
            return True, f"{repo} workflows ({len(rows)}):\n" + "\n".join(lines)
        if op == "dispatch":
            wf = str(p.get("workflow") or "").strip()
            ref = str(p.get("ref") or TARELGO.default_branch(repo, p))
            if not wf:
                return False, "gh_actions op=dispatch needs params.workflow (file name like ci.yml or id)"
            inputs = p.get("inputs") if isinstance(p.get("inputs"), dict) else {}
            res = TARELGO.call("POST", f"{base}/workflows/{quote(wf, safe='')}/dispatches",
                               body={"ref": ref, "inputs": inputs})
            if not res["ok"]:
                return False, f"dispatch {wf}: {res['error']}"
            TARELGO.audit("ci.dispatch", repo=repo, workflow=wf, ref=ref)
            return True, (f"dispatched {wf} on {repo}@{ref} (HTTP 204) — "
                          f"watch it: gh_actions op=runs branch={ref}")
        if op == "runs":
            res = TARELGO.call("GET", f"{base}/runs", query={
                "branch": p.get("branch"), "event": p.get("event"),
                "status": p.get("status"), "workflow_id": p.get("workflow"),
                "per_page": min(int(p.get("per_page") or 15), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"runs: {res['error']}"
            rows = ((res["data"] or {}).get("workflow_runs")) or []
            return True, f"{repo} runs ({len(rows)}):\n" + "\n".join(_fmt_run(r) for r in rows)
        run_id = p.get("run_id")
        if op in ("run", "jobs", "rerun", "cancel", "artifacts") and not run_id:
            return False, f"gh_actions op={op} needs params.run_id"
        if op == "run":
            res = TARELGO.call("GET", f"{base}/runs/{int(run_id)}")
            if not res["ok"]:
                return False, f"run {run_id}: {res['error']}"
            d = res["data"] or {}
            return True, (_fmt_run(d) + f" event={d.get('event')} sha={_short(d.get('head_sha'))} "
                          f"attempt={d.get('run_attempt')}")
        if op == "jobs":
            res = TARELGO.call("GET", f"{base}/runs/{int(run_id)}/jobs",
                               query={"per_page": min(int(p.get("per_page") or 20), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"jobs {run_id}: {res['error']}"
            rows = ((res["data"] or {}).get("jobs")) or []
            lines = [f"{j.get('name')} [{j.get('status')}{('/' + j['conclusion']) if j.get('conclusion') else ''}] "
                     f"steps={len(j.get('steps') or [])}" for j in rows]
            return True, f"run {run_id} jobs ({len(rows)}):\n" + "\n".join(lines)
        if op == "rerun":
            res = TARELGO.call("POST", f"{base}/runs/{int(run_id)}/rerun")
            if not res["ok"]:
                return False, f"rerun {run_id}: {res['error']}"
            return True, f"rerun started for run {run_id}"
        if op == "cancel":
            res = TARELGO.call("POST", f"{base}/runs/{int(run_id)}/cancel")
            if not res["ok"]:
                return False, f"cancel {run_id}: {res['error']}"
            return True, f"cancel requested for run {run_id}"
        if op == "artifacts":
            res = TARELGO.call("GET", f"{base}/runs/{int(run_id)}/artifacts")
            if not res["ok"]:
                return False, f"artifacts {run_id}: {res['error']}"
            rows = ((res["data"] or {}).get("artifacts")) or []
            lines = [f"{a.get('name')} {a.get('size_in_bytes', 0)}b id={a.get('id')} expired={a.get('expired')}"
                     for a in rows]
            note = "" if not rows else "\n(download needs binary transport — grab the id via gh_api)"
            return True, f"run {run_id} artifacts ({len(rows)}):\n" + "\n".join(lines) + note
        return False, "op must be workflows|dispatch|runs|run|jobs|rerun|cancel|artifacts"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_status(params, run_ctx=None):
    """Action node: gh_status — combined commit status + check-runs of a ref:
    'state=success; checks: build=success, lint=failure' — CI verdict for Trails."""
    try:
        p = dict(params or {})
        repo = TARELGO.default_repo(p)
        if not repo:
            return False, "gh_status needs params.repo"
        ref = str(p.get("ref") or p.get("sha") or TARELGO.default_branch(repo, p)).strip()
        res = TARELGO.call("GET", f"/repos/{repo}/commits/{quote(ref, safe='')}/status")
        state = "unknown"
        statuses = []
        if res["ok"]:
            state = (res["data"] or {}).get("state") or state
            statuses = [(s.get("context") or "?", s.get("state") or "?")
                        for s in ((res["data"] or {}).get("statuses") or [])[:15]]
        runs = []
        cres = TARELGO.call("GET", f"/repos/{repo}/commits/{quote(ref, safe='')}/check-runs")
        if cres["ok"]:
            runs = [((c.get("name") or "?"), (c.get("conclusion") or c.get("status") or "?"))
                    for c in ((cres["data"] or {}).get("check_runs")) or []][:15]
        checks = [f"{n}={s}" for n, s in statuses] + [f"{n}={s}" for n, s in runs if (n, s) not in statuses]
        head = f"{repo}@{_short(ref)} state={state} checks={len(checks)}"
        return True, head + (":\n" + "\n".join(checks) if checks else " (no CI statuses yet)")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_search(params, run_ctx=None):
    """Action node: gh_search — GitHub search: type=code (default) | issues |
    repos | users. Code search is rate-limited to ~10 req/min."""
    try:
        p = dict(params or {})
        q = str(p.get("q") or "").strip()
        if not q:
            return False, "gh_search needs params.q"
        kind = str(p.get("type") or "code").lower()
        if kind not in ("code", "issues", "repos", "users"):
            return False, "type must be code|issues|repos|users"
        res = TARELGO.call("GET", f"/search/{kind}", query={
            "q": q, "per_page": min(int(p.get("per_page") or 20), 50), "page": p.get("page") or 1})
        if not res["ok"]:
            return False, f"search {kind}: {res['error']}"
        data = res["data"] or {}
        items = data.get("items") or []
        lines = []
        if kind == "code":
            lines = [f"{((i.get('repository') or {}).get('full_name'))}:{i.get('path')}" for i in items]
        elif kind == "issues":
            lines = [f"{((i.get('repository_url') or '').rsplit('/', 1)[-1])}#{i.get('number')} "
                     f"[{i.get('state')}] {_one_line(i.get('title'), 100)}" for i in items]
        elif kind == "repos":
            lines = [_fmt_repo(i) for i in items]
        else:
            lines = [f"{i.get('login')} type={i.get('type')}" for i in items]
        total = data.get("total_count", len(items))
        return True, f"search {kind} '{q}': {total} result(s), showing {len(items)}:\n" + "\n".join(lines)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_gists(params, run_ctx=None):
    """Action node: gh_gists — quick hand-off artifacts: op=create (files:
    {name: content}) | list | get (id) | delete (id)."""
    try:
        p = dict(params or {})
        op = str(p.get("op") or "list").lower()
        if op == "create":
            files = p.get("files")
            if not isinstance(files, dict) or not files:
                return False, "gh_gists op=create needs params.files = {name: content}"
            norm = {}
            for name, content in files.items():
                norm[str(name).replace("/", "_")] = {"content": str(content)}
            res = TARELGO.call("POST", "/gists", body={
                "files": norm, "description": _clip(p.get("description") or "", 400),
                "public": _as_bool(p.get("public"))})
            if not res["ok"]:
                return False, f"create gist: {res['error']}"
            d = res["data"] or {}
            return True, f"gist {d.get('id')} created: {d.get('html_url')}"
        if op == "list":
            res = TARELGO.call("GET", "/gists",
                               query={"per_page": min(int(p.get("per_page") or 20), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"gists: {res['error']}"
            rows = res["data"] or []
            lines = [f"{g.get('id')} {list((g.get('files') or {}).keys())[:5]} "
                     f"{g.get('description') or ''}" for g in rows]
            return True, f"gists ({len(rows)}):\n" + "\n".join(lines)
        gid = p.get("id")
        if op in ("get", "delete") and not gid:
            return False, f"gh_gists op={op} needs params.id"
        if op == "get":
            res = TARELGO.call("GET", f"/gists/{gid}")
            if not res["ok"]:
                return False, f"gist {gid}: {res['error']}"
            d = res["data"] or {}
            out = [d.get("description") or "(no description)", f"url={d.get('html_url')}"]
            for name, f in list((d.get("files") or {}).items())[:5]:
                out.append(f"--- {name}\n{_clip(f.get('content') or '(truncated)', 2000)}")
            return True, "\n".join(out)
        if op == "delete":
            res = TARELGO.call("DELETE", f"/gists/{gid}")
            if not res["ok"]:
                return False, f"delete gist {gid}: {res['error']}"
            return True, f"deleted gist {gid}"
        return False, "op must be create|list|get|delete"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_events(params, run_ctx=None):
    """Action node: gh_events — what happened since the last check, ready to
    be handed to a task / Trail. op=inbox (default: cached webhook deliveries,
    filters repo/type/since_seq) | feed (GET /repos/.../events via API) |
    clear."""
    try:
        p = dict(params or {})
        op = str(p.get("op") or "inbox").lower()
        if op == "clear":
            TARELGO.inbox.clear()
            TARELGO.deliveries.clear()
            TARELGO._save_json("inbox.jsonl", [])
            return True, "inbox cleared"
        if op == "feed":
            repo = TARELGO.default_repo(p)
            if not repo:
                return False, "gh_events op=feed needs params.repo"
            res = TARELGO.call("GET", f"/repos/{repo}/events",
                               query={"per_page": min(int(p.get("per_page") or 20), PER_PAGE_MAX)})
            if not res["ok"]:
                return False, f"events {repo}: {res['error']}"
            rows = res["data"] or []
            lines = [f"{e.get('type')} {((e.get('actor') or {}).get('login')) or '?'} "
                     f"{e.get('created_at') or ''}" for e in rows]
            return True, f"{repo} events ({len(rows)}):\n" + "\n".join(lines)
        if op != "inbox":
            return False, "op must be inbox|feed|clear"
        want_repo, want_type = TARELGO.default_repo(p), p.get("type")
        since, limit = int(p.get("since_seq") or 0), min(int(p.get("limit") or 20), INBOX_MAX)
        rows = [r for r in TARELGO.inbox
                if r.get("seq", 0) > since
                and (not want_repo or r.get("repo") == want_repo)
                and (not want_type or r.get("event") == want_type)]
        rows = rows[-limit:]
        if not rows:
            hint = (" no webhook deliveries yet — point the GitHub repo webhook at the kernel "
                    f"ingest URL (…/ingest/{PLUGIN_NAME}?key=…) or use op=feed for the API route.")
            return True, f"gh_events inbox is empty.{hint}"
        lines = [f"[{r.get('seq')}] {r.get('event')} {r.get('repo') or ''}: {r.get('summary') or ''}"
                 for r in rows]
        return True, (f"gh_events inbox: {len(rows)} delivery(ies), latest seq "
                      f"{TARELGO.inbox_seq - 1}:\n" + "\n".join(lines))
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def gh_api(params, run_ctx=None):
    """Action node: gh_api — raw REST escape hatch for everything this pack
    does not wrap yet. GET is always allowed; POST/PUT/PATCH/DELETE are off
    until gh_allow_raw_mutations=true (and are HITL-able like the rest).
    Path prefixes allowed: repos/, user/, orgs/, search/, gists/, git/."""
    try:
        p = dict(params or {})
        method = str(p.get("method") or "GET").upper()
        path = str(p.get("path") or "").strip()
        if not path.startswith("/"):
            return False, 'gh_api needs params.path starting with "/"'
        if ".." in path:
            return False, "refused: path traversal"
        if not path.startswith(RAW_PREFIXES):
            return False, f"refused: path prefix must be one of {', '.join(RAW_PREFIXES)}"
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return False, "method must be GET|POST|PUT|PATCH|DELETE"
        mutating = method in MUTATING
        if mutating and not TARELGO.cfg_bool("gh_allow_raw_mutations", False):
            return False, "refused: raw mutations are disabled (config gh_allow_raw_mutations=true to enable)"
        if mutating and _hitl_wanted(p):
            summary = ["kind: api (raw REST mutation)", f"method: {method}", f"path: {path}",
                       f"body: {_clip(json.dumps(p.get('body') or {}, ensure_ascii=False), 300)}"]
            deferred, msg = defer_op("api", {k: v for k, v in p.items() if k != "hitl"}, summary)
            return (True, msg) if deferred else (False, msg)
        return _api_impl(p)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _api_impl(params: dict) -> tuple:
    p = dict(params or {})
    method = str(p.get("method") or "GET").upper()
    path = str(p.get("path") or "")
    query = p.get("query") if isinstance(p.get("query"), dict) else None
    body = p.get("body") if isinstance(p.get("body"), dict) else None
    res = TARELGO.call(method, path, query=query, body=body)
    if not res["ok"]:
        return False, f"gh_api {method} {path}: HTTP {res['status']} {res['error']}"
    data = res["data"]
    if isinstance(data, list):
        return True, (f"{method} {path} -> {len(data)} item(s):\n"
                      f"{_clip(json.dumps(data[:5], ensure_ascii=False), 1500)}")
    return True, f"{method} {path} -> HTTP {res['status']}\n{_clip(json.dumps(data, ensure_ascii=False), 1500)}"


# every deferred kind must have an executor before the loop can fire it
DEFERRED_KINDS.update({
    "push": _push_impl,
    "write": _write_impl,
    "delete": _delete_impl,
    "merge": _merge_impl,
    "pr_merge": _pr_merge_impl,
    "release": _release_impl,
    "branch_delete": _branch_delete_impl,
    "repo_delete": _repo_delete_impl,
    "api": _api_impl,
})


# ---------------------------------------------------------------------------
# Inbound: GitHub webhooks on the kernel ingest door
# ---------------------------------------------------------------------------
def verify_webhook_signature(secret: str, signature: str, raw_body: str) -> bool:
    """X-Hub-Signature-256 = 'sha256=' + hex(HMAC-SHA256(secret, raw body)).
    Fail-closed: an unset secret refuses everything."""
    if not secret:
        return False
    if not signature or not signature.startswith("sha256="):
        return False
    mac = hmac.new(secret.encode("utf-8"), (raw_body or "").encode("utf-8"), hashlib.sha256)
    return hmac.compare_digest(mac.hexdigest(), signature[7:].strip().lower())


def webhook_summary(ev_name: str, payload: dict) -> tuple:
    """(repo, one-line summary, url) for the inbox record / event bus."""
    repo = (((payload.get("repository") or {})).get("full_name")) or ""
    url = ""
    if ev_name == "ping":
        return repo, f"webhook connected: {(payload.get('zen') or '')[:80]}", payload.get("hook", {}).get("url") or ""
    if ev_name == "push":
        branch = str(payload.get("ref") or "").replace("refs/heads/", "")
        pusher = ((payload.get("pusher") or {}).get("name")) or "?"
        commits = payload.get("commits") or []
        first = _one_line(((commits[0] or {}).get("message") or ""), 80) if commits else ""
        url = payload.get("compare") or ""
        return repo, f"{pusher} pushed {len(commits)} commit(s) to {branch}" + (f": {first}" if first else ""), url
    if ev_name == "pull_request":
        pr = payload.get("pull_request") or {}
        url = pr.get("html_url") or ""
        return repo, (f"PR #{pr.get('number')} {payload.get('action')} by "
                      f"{((pr.get('user') or {}).get('login')) or '?'}: {_one_line(pr.get('title'), 80)}"), url
    if ev_name in ("issues", "issue_comment"):
        issue = payload.get("issue") or {}
        who = (((payload.get("comment") or {}).get("user") or {}).get("login")) or ((issue.get("user") or {}).get("login")) or "?"
        url = issue.get("html_url") or ""
        return repo, f"issue #{issue.get('number')} {payload.get('action')} by {who}: {_one_line(issue.get('title'), 80)}", url
    if ev_name == "workflow_run":
        run = payload.get("workflow_run") or {}
        url = run.get("html_url") or ""
        return repo, (f"CI {run.get('name')} [{run.get('status')}"
                      f"{('/' + run['conclusion']) if run.get('conclusion') else ''}] "
                      f"@ {run.get('head_branch')}"), url
    if ev_name == "release":
        rel = payload.get("release") or {}
        url = rel.get("html_url") or ""
        return repo, f"release {rel.get('tag_name')} {payload.get('action')}", url
    return repo, f"{ev_name} event received", url


def process_delivery(ev_name: str, delivery: str, payload: dict) -> None:
    """Dedupe, cache in the inbox (fs-backed), emit on the event bus."""
    if delivery and delivery in TARELGO.deliveries:
        return  # GitHub retries deliveries on timeout — never double-count
    if delivery:
        TARELGO.deliveries.add(delivery)
    repo, summary, url = webhook_summary(ev_name, payload)
    record = {"seq": TARELGO.inbox_seq, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "event": ev_name, "delivery": delivery, "repo": repo,
              "summary": _clip(summary, 300), "url": _clip(url or "", 200)}
    TARELGO.inbox_seq += 1
    TARELGO.inbox_add(record)
    TARELGO.stats["webhooks"] += 1
    TARELGO.audit("webhook.received", ev=ev_name, delivery=delivery, repo=repo,
                  summary=_clip(summary, 120))
    TARELGO.emit(f"webhook.{ev_name}", {"repo": repo, "summary": summary,
                                        "url": url, "seq": record["seq"]})


def on_ingest(ctx, event) -> None:
    """Kernel ingest door: one GitHub webhook delivery. Raise to reject."""
    headers = event.get("headers") or {}
    ev_name = str(headers.get("x-github-event") or event.get("event") or "").strip()
    signature = str(headers.get("x-hub-signature-256") or "")
    delivery = str(headers.get("x-github-delivery") or "")
    raw = event.get("raw") or event.get("body")
    raw = raw if isinstance(raw, str) else None
    if TARELGO.cfg_bool("gh_webhook_require_signature", True):
        if raw is None:
            TARELGO.audit("webhook.rejected", reason="no raw body to verify")
            TARELGO.log("warn", "rejected: the ingest door passed no raw body — pass event['raw'] "
                                "or set gh_webhook_require_signature=false (at your own risk)")
            raise PermissionError("x-hub-signature-256 cannot be verified without the raw body")
        if not verify_webhook_signature(TARELGO.secret("github_webhook_secret"), signature, raw):
            TARELGO.audit("webhook.rejected", reason="signature unset or mismatch", delivery=delivery)
            TARELGO.log("warn", "webhook rejected: X-Hub-Signature-256 unset or mismatch")
            raise PermissionError("x-hub-signature-256 check failed")
    payload = event.get("json")
    if not isinstance(payload, dict) and raw:
        try:
            payload = json.loads(raw)
        except Exception:
            payload = None
    if not isinstance(payload, dict):
        TARELGO.audit("webhook.skipped", reason="not a JSON object")
        return
    process_delivery(ev_name or "unknown", delivery, payload)


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.load_stores()
    interval = max(5.0, float(TARELGO.cfg("gh_hitl_poll_interval", "20") or 20))
    TARELGO.thread = threading.Thread(target=_loop, args=(interval, _hitl_tick),
                                      name="tarelgo-github-hitl", daemon=True)
    TARELGO.thread.start()
    deferred = len(TARELGO.deferred)
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — 19 gh_* actions active, "
                    f"webhook inbox on, deferred queue {deferred} op(s), HITL poll {interval:.0f}s")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
