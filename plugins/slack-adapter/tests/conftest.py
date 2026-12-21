"""Load the slack-adapter entry module standalone and provide a fake kernel
context.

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


def load_module(unique_name: str = "slack_adapter_under_test"):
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
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-slack-test-"))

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
        return {"ok": True, "status": 200,
                "text": json.dumps({"ok": True, "ts": "1766000000.000100"})}

    def approvals_pending(self):
        return list(self.pending_approvals)

    def approval_resolve(self, aid, approved, by=None):
        self.resolved.append({"id": aid, "approved": approved, "by": by})
        for row in self.pending_approvals:
            if row.get("id") == aid:
                row["status"] = "resolved"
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


@pytest.fixture()
def hub():
    """Fresh hub bound to a FakeCtx with a working setup."""
    mod = load_module()
    ctx = FakeCtx(
        cfg={
            "mode": "socket",
            "slack_hitl_channel_id": "C0123456789",
            "slack_admin_user_ids": "U0123ABCDEF,U999ZZZWXY",
            "read_channel_ids": "C0123456789,C0555AAA333",
            "interactive_port": "0",  # tests start the server on an ephemeral port
        },
        secrets={"slack_bot_token": "xoxb-test-token",
                 "slack_signing_secret": "test-signing-secret"},
    )
    mod.TARELGO.bind(ctx)
    mod.TARELGO.stop.clear()
    mod.TARELGO.seen = set()
    mod.TARELGO._warned = set()
    mod.TARELGO.stats = {"sent": 0, "verdicts": 0, "refused": 0, "errors": 0,
                         "bad_signature": 0, "stale_updates": 0}
    yield mod, ctx
    mod.TARELGO.stop.set()


def slack_click(user="U0123ABCDEF", channel="C0123456789", value="tarelgo:approve:12",
                ts="1766000000.000100"):
    return {
        "type": "block_actions",
        "user": {"id": user},
        "channel": {"id": channel},
        "message": {"ts": ts},
        "actions": [{"action_id": "tarelgo_verdict", "value": value}],
    }
