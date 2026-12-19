"""Offline fixtures for temple — a fake kernel context and a fake Discourse.

Everything lives in a UNIQUELY named module (not conftest) so the whole repo's
plugin suites can run under one pytest session without module-name collisions.

FakeCtx mimics the AIA PluginContext surface temple touches: data_path() jail
(absolute paths and '..' refused, resolved inside the private dir), config()/
secret() strings, log() bell lines, event_emit() bus (recorded),
approval_request/approval_result HITL with configurable verdicts and a
transient-failure switch, http() routed into a FakeDiscourse that models
topics, posts with raw bodies, edits, deletions, full-text search over titles
and raw content, 429 (with Retry-After) and 500s.

The plugin entry module loads standalone under a unique module name each time
(the adapters' rule) — temple's globals (CTX/_DB) start fresh per instance,
which is exactly what the multi-instance tests need.
"""
import importlib.util
import itertools
import json
import pathlib
import re
import sys
from urllib.parse import parse_qs, unquote, urlparse

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "main.py"
REPO = PLUGIN_DIR.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))          # so `import aia.plugins.spec` works

_names = itertools.count(1)


def load_temple():
    """Fresh standalone module instance per call — clean CTX/_DB globals."""
    name = "temple_main_%d" % next(_names)
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeDiscourse:
    """In-memory Discourse: topics, posts with raw bodies, edit/delete,
    full-text search over titles and raw content, 429/Retry-After and 500."""

    def __init__(self):
        self.topics = {}          # tid -> {"title": str, "posts": [pid]}
        self.posts = {}           # pid -> {"topic_id": tid, "raw": str}
        self.deleted_topics = set()
        self._next_topic = 100
        self._next_post = 1000
        self.headers_seen = []
        self.fail_429 = 0
        self.fail_500 = 0

    def _resp(self, status, data, headers=None):
        return {"ok": 200 <= status < 300, "status": status,
                "text": json.dumps(data), "error": "", "headers": headers or {}}

    def request(self, method, url, headers=None, body=None, timeout=20.0):
        self.headers_seen.append(dict(headers or {}))
        if self.fail_429 > 0:
            self.fail_429 -= 1
            return self._resp(429, {"errors": ["throttled"]},
                              headers={"Retry-After": "0"})
        if self.fail_500 > 0:
            self.fail_500 -= 1
            return self._resp(500, {"errors": ["boom"]})
        parsed = urlparse(url)
        path = parsed.path
        payload = json.loads(body) if body else None
        m = re.match(r"^/posts/(\d+)\.json$", path)

        if method == "POST" and path == "/posts.json":
            if "title" in (payload or {}):          # new topic (or PM)
                tid, pid = self._next_topic, self._next_post
                self._next_topic += 1
                self._next_post += 1
                self.topics[tid] = {"title": payload["title"], "posts": [pid]}
                self.posts[pid] = {"topic_id": tid, "raw": payload.get("raw", "")}
                return self._resp(200, {"id": pid, "topic_id": tid})
            tid = int((payload or {}).get("topic_id") or 0)
            if tid in self.deleted_topics or tid not in self.topics:
                return self._resp(404, {"errors": ["Topic doesn't exist"]})
            pid = self._next_post
            self._next_post += 1
            self.topics[tid]["posts"].append(pid)
            self.posts[pid] = {"topic_id": tid, "raw": (payload or {}).get("raw", "")}
            return self._resp(200, {"id": pid, "topic_id": tid})

        if method == "PUT" and m:
            pid = int(m.group(1))
            if pid not in self.posts:
                return self._resp(404, {"errors": ["Post not found"]})
            self.posts[pid]["raw"] = (payload or {}).get("raw", self.posts[pid]["raw"])
            return self._resp(200, {"id": pid})

        if method == "GET" and m:
            pid = int(m.group(1))
            if pid not in self.posts:
                return self._resp(404, {"errors": ["Post not found"]})
            return self._resp(200, {"id": pid, "topic_id": self.posts[pid]["topic_id"],
                                    "raw": self.posts[pid]["raw"]})

        if method == "DELETE" and m:
            pid = int(m.group(1))
            if pid not in self.posts:
                return self._resp(404, {"errors": ["Post not found"]})
            tid = self.posts[pid]["topic_id"]
            del self.posts[pid]
            if tid in self.topics and pid in self.topics[tid]["posts"]:
                self.topics[tid]["posts"].remove(pid)
            return self._resp(200, {})

        m = re.match(r"^/t/(\d+)\.json$", path)
        if method == "GET" and m:
            tid = int(m.group(1))
            if tid in self.deleted_topics or tid not in self.topics:
                return self._resp(404, {"errors": ["Topic doesn't exist"]})
            return self._resp(200, {"post_stream": {"stream": list(self.topics[tid]["posts"])}})

        if method == "GET" and path == "/search.json":
            q = unquote(parse_qs(parsed.query).get("q", [""])[0]).lower()
            q = q.strip('"')          # real Discourse treats quotes as phrase syntax
            hits = []
            for tid, t in self.topics.items():
                if q in t["title"].lower():
                    hits.append({"id": tid, "title": t["title"]})
                    continue
                for pid in t["posts"]:
                    if q in self.posts[pid]["raw"].lower():
                        hits.append({"id": tid, "title": t["title"]})
                        break
            return self._resp(200, {"topics": hits[:10]})

        return self._resp(404, {"errors": ["unknown route"]})

    def tamper_post(self, pid, old, new):
        """Simulate on-forum tampering of a stored payload."""
        self.posts[pid]["raw"] = self.posts[pid]["raw"].replace(old, new)


class FakeCtx:
    """Minimal PluginContext stand-in for offline tests (with HITL knobs)."""

    def __init__(self, base, disc):
        self._base = pathlib.Path(base).resolve()
        self._base.mkdir(parents=True, exist_ok=True)
        # the LEGACY suite exercises the v1.x discourse carrier by default;
        # v2 tests override cfg with driver=sqlite / driver=remote
        self._cfg = {"driver": "discourse"}
        self._secrets = {"discourse_api_key": "test-key-123"}
        self.discourse = disc
        self.logs = []
        self.events = []
        self.prompts = []
        self.approvals = {}
        self._aid = 0
        self.auto_approve = False     # approve every future approval instantly
        self.next_verdict = None      # force verdict of the NEXT approval
        self.approval_fail_once = 0   # raise N times from approval_result
        self.http_script = []         # scripted responses BEFORE the fake forum
        self.roster = [
            {"id": 1, "name": "AIA Prime", "breed": "aia", "status": "active"},
            {"id": 2, "name": "Scout", "breed": "aiki", "status": "active"},
            {"id": 3, "name": "Weaver", "breed": "aiki", "status": "active"},
        ]

    def data_path(self, rel=""):
        """Kernel-faithful jail: absolute paths and '..' are refused."""
        rel = str(rel or "")
        if rel.startswith("/") or ".." in rel.split("/"):
            raise PermissionError("path escapes the sandbox: %s" % rel)
        rel = rel.strip()
        p = (self._base / rel).resolve() if rel else self._base
        if p != self._base and self._base not in p.parents:
            raise PermissionError("path escapes the sandbox: %s" % rel)
        return p

    def config(self, key):
        return self._cfg.get(key, "")

    def secret(self, key):
        return self._secrets.get(key, "")

    def log(self, level, msg):
        self.logs.append((level, str(msg)))

    def event_emit(self, name, data=None):
        self.events.append((name, data))
        return 0

    def pride_list(self):
        return self.roster

    def http(self, method, url, headers=None, body=None, timeout=20.0):
        if self.http_script:            # scripted remote responses first
            script = self.http_script.pop(0)
            script.setdefault("ok", 200 <= script.get("status", 200) < 300)
            script.setdefault("text", "{}")
            script.setdefault("error", "")
            return script
        return self.discourse.request(method, url, headers=headers,
                                      body=body, timeout=timeout)

    def approval_request(self, prompt, ttl_hours=None):
        self._aid += 1
        self.prompts.append(prompt)
        verdict = self.next_verdict or ("approved" if self.auto_approve else "pending")
        self.approvals[self._aid] = verdict
        return self._aid

    def approval_result(self, aid):
        if self.approval_fail_once > 0:
            self.approval_fail_once -= 1
            raise RuntimeError("transient kernel hiccup")
        return self.approvals.get(aid, "missing")


def make_temple(tmp_path, disc=None, cfg=None, sub="inst"):
    """A fresh temple instance: own module globals, own sqlite, own data dir;
    optionally sharing one FakeDiscourse (the 'new instance' scenario)."""
    disc = disc if disc is not None else FakeDiscourse()
    ctx = FakeCtx(pathlib.Path(tmp_path) / sub, disc)
    for k, v in (cfg or {}).items():
        ctx._cfg[k] = v
    mod = load_temple()
    mod.on_load(ctx)
    return mod, ctx, disc
