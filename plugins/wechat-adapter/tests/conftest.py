"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface the adapter uses:
log / config / secret / http / approvals_pending / approval_resolve /
approval_request / data_path / event_emit. No network, no kernel needed.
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
        self.logs = []
        self.http_calls = []
        self.http_responses = []  # queue of {"ok","status","text","error"}
        self.resolved = []
        self.requests = []
        self.events = []
        self.pending_approvals = []
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-test-"))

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
        if "/cgi-bin/token" in url:  # default token endpoint
            return {"ok": True, "status": 200,
                    "text": json.dumps({"access_token": "TOK", "expires_in": 7200})}
        return {"ok": True, "status": 200, "text": json.dumps({"errcode": 0, "errmsg": "ok"})}

    def approvals_pending(self):
        return list(self.pending_approvals)

    def approval_resolve(self, aid, approved, by=None):
        self.resolved.append({"id": aid, "approved": approved, "by": by})
        return True, "applied"

    def approval_request(self, prompt, ttl_hours=24):
        self.requests.append({"prompt": prompt, "ttl_hours": ttl_hours})
        return 42

    def approval_result(self, aid):
        return "pending"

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


@pytest.fixture()
def wx():
    return load_module("tarelgo_wechat_main")


@pytest.fixture()
def ctx():
    return FakeCtx()
