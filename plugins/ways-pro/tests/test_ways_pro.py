"""ways-pro — R1 acceptance: installed, disabled, provider_select silent.

The TGF v2.5 §1/§13 contract for the Ways plugin: the manifest parses
(API >= 2.1 — provider_select), the module refuses on_load on a 1.x kernel,
the hook returns None (the built-in OR-chain answers), and every action
answers (False, refusal).
"""
import re

import pytest

from conftest import FakeCtx, load_manifest, load_module

MANIFEST = load_manifest()


def test_manifest_frozen_contract():
    assert MANIFEST["name"] == "ways-pro"
    assert MANIFEST["api"] == ">=2.1"           # provider_select needs API 2.1
    assert MANIFEST["hooks"] == ["provider_select"]
    assert MANIFEST["on_failure"] == "fail-open"  # a router falls back to the OR-chain
    assert MANIFEST["default_on"] is False
    assert MANIFEST["permissions"]["network"] == []  # no network in R1
    assert "available in 2.0" in MANIFEST["description"]


def test_manifest_secrets_and_actions():
    assert MANIFEST["permissions"]["secrets"] == ["ways_keys_json"]
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["ways_status", "ways_test", "ways_ledger", "ways_route"]
    for a in MANIFEST["actions"]:
        assert re.match(r"^action_[a-z_]+$", a["function"])


def test_on_load_refuses_on_1x_kernel():
    mod = load_module("ways_pro_refuse_1")
    with pytest.raises(RuntimeError) as exc:
        mod.on_load(FakeCtx())
    assert "available in 2.0" in str(exc.value)


def test_provider_select_is_silent_dormant():
    """The hook must NEVER pin a provider on a 1.x kernel: None means the
    kernel's built-in OR-chain answers. Fail-open by design."""
    mod = load_module("ways_pro_refuse_2")
    assert mod.hook_provider_select({"meta": {"agent_id": 1}}) is None


def test_actions_refuse_without_load():
    mod = load_module("ways_pro_refuse_3")
    ok, detail = mod.action_ways_status({}, {})
    assert ok is False and "available in 2.0" in detail
    for act in ("ways_test", "ways_ledger", "ways_route"):
        ok, detail = getattr(mod, f"action_{act}")({}, {})
        assert ok is False and "available in 2.0" in detail
