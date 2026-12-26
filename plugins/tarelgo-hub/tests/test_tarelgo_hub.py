"""tarelgo-hub — R1 acceptance: installed, disabled, refuse everything.

The TGF v2.5 §1/§13 contract for the Federation Core plugins: the manifest
parses, the module refuses on_load on a 1.x kernel with "available in 2.0",
and every declared action answers (False, refusal) instead of crashing.
"""
import re

import pytest

from conftest import FakeCtx, load_manifest, load_module

MANIFEST = load_manifest()


def test_manifest_frozen_contract():
    assert MANIFEST["name"] == "tarelgo-hub"
    assert MANIFEST["api"] == ">=2.0"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-closed"
    assert MANIFEST["permissions"]["network"] == []  # no network in R1
    assert "available in 2.0" in MANIFEST["description"]
    assert MANIFEST["entry"] == "plugin.py"


def test_manifest_actions_declared():
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["hub_status", "hub_join", "hub_send", "hub_peers", "hub_leave"]
    for a in MANIFEST["actions"]:
        assert re.match(r"^action_[a-z_]+$", a["function"])


def test_on_load_refuses_on_1x_kernel():
    mod = load_module("tarelgo_hub_refuse_1")
    with pytest.raises(RuntimeError) as exc:
        mod.on_load(FakeCtx())
    assert "available in 2.0" in str(exc.value)


def test_actions_refuse_without_load():
    mod = load_module("tarelgo_hub_refuse_2")
    ok, detail = mod.action_hub_status({}, {})
    assert ok is False and "available in 2.0" in detail
    for act in ("hub_join", "hub_send", "hub_peers", "hub_leave"):
        ok, detail = getattr(mod, f"action_{act}")({}, {})
        assert ok is False and "available in 2.0" in detail


def test_on_load_refusal_is_loud_but_bounded():
    """The kernel converts a raising on_load into status=error + rollback;
    the message must name the plugin so the audit stays readable."""
    mod = load_module("tarelgo_hub_refuse_3")
    with pytest.raises(RuntimeError) as exc:
        mod.on_load(FakeCtx())
    assert "tarelgo-hub" in str(exc.value)
