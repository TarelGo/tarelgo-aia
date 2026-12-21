"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface the bridge uses:
log / config / secret / http / approval_request / approval_result /
approvals_pending / data_path / event_emit. No network, no kernel needed.
"""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "main.py"


def load_module(unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Minimal PluginContext stand-in for offline tests."""

    def __init__(self, cfg=None, secrets=None):
        self._cfg = dict(cfg or {})
        self._secrets = dict(secrets or {})
        self._approval_results = {}
        self.logs = []
        self.http_calls = []
        self.http_responses = []  # queue of {"ok","status","text","error"}
        self.requests = []        # approval_request calls
        self.resolved = []
        self.events = []
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-gh-test-"))

    def log(self, level, msg):
        self.logs.append((level, msg))

    def config(self, key):
        return self._cfg.get(key)

    def secret(self, key):
        if key not in self._secrets:
            raise Exception("unset secret: " + key)
        return self._secrets[key]

    def http(self, method, url, headers=None, body=None, timeout=None):
        self.http_calls.append({"method": method, "url": url, "headers": headers,
                                "body": body, "timeout": timeout})
        if self.http_responses:
            return self.http_responses.pop(0)
        return {"ok": True, "status": 200, "text": json.dumps({})}

    def queue(self, *responses):
        self.http_responses.extend(responses)

    def approval_request(self, prompt, ttl_hours=24):
        aid = 42 + len(self.requests)
        self.requests.append({"prompt": prompt, "ttl_hours": ttl_hours})
        return aid

    def approval_result(self, aid):
        return self._approval_results.get(aid, "pending")

    def approvals_pending(self):
        return []

    def approval_resolve(self, aid, approved, by=None):
        self.resolved.append({"id": aid, "approved": approved, "by": by})
        return True, "applied"

    def data_path(self, rel):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p)

    def event_emit(self, name, data):
        self.events.append((name, data))

    def audit_lines(self):
        path = Path(self.data_path("audit.jsonl"))
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def http_json(status=200, payload=None, text=None):
    body = text if text is not None else json.dumps(payload if payload is not None else {})
    return {"ok": 200 <= status < 300, "status": status, "text": body, "error": None}


import itertools

_counter = itertools.count()


@pytest.fixture()
def gh():
    return load_module(f"tarelgo_github_main_{next(_counter)}")


@pytest.fixture()
def ctx(gh):
    fake = FakeCtx(secrets={"github_bridge_token": "gh_test_token"})
    fake._cfg["gh_default_branch"] = "main"
    gh.TARELGO.bind(fake)
    return fake
