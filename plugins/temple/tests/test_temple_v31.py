"""temple 3.1.0 — the NULL1 naming pass (offline suite).

The NULL1 convention, offline: the machine field is `sigil` (the value is
always NULL1-...), everything a human sees leads with NULL1 —

  - validate/lookup answer "invalid NULL1: ..." / "unknown NULL1: ...",
    never "invalid sigil";
  - a foreign declaration on temple_put / temple_store is refused with a
    NULL1-led message, audited with the machine error name
    `null1_mismatch` and emitted to the bus as custom.temple.denied;
  - every audit JSONL record and every custom.temple.store bus event
    carries the writer's sigil (the NULL1 value);
  - fragment payloads write meta.sigil; v3.0 data (meta.agent_sigil) is
    mapped on read (recall hit shows the same NULL1).

Contract: (ok: bool, detail: str), never raises.
"""
import json
import pathlib

import pytest

from temple_fixtures import make_temple

RUN_A = {"agent_id": "agentA", "agent_name": "Alpha"}


def _own_sigil(mod):
    return json.loads(mod.action_temple_sigil_resolve(
        {"agent_id": "agentA"}, RUN_A)[1])["sigil"]


# ------------------------------------------------------- NULL1-led errors

def test_validate_details_lead_with_null1(tmp_path):
    mod, _ctx, _disc = make_temple(tmp_path)
    # format: not the prefix
    ok, d = mod.action_temple_sigil_validate({"sigil": "SIG-123"}, RUN_A)
    body = json.loads(d)
    assert not ok and body["valid"] is False
    assert body["detail"].startswith("invalid NULL1:")
    assert "NULL1-XXXXX" in body["detail"]            # the format is suggested
    # format: wrong length
    body2 = json.loads(mod.action_temple_sigil_validate(
        {"sigil": "NULL1-SHORT"}, RUN_A)[1])
    assert body2["valid"] is False and body2["detail"].startswith("invalid NULL1:")
    # format: a symbol outside Crockford Base32 (U excluded from the alphabet)
    body3 = json.loads(mod.action_temple_sigil_validate(
        {"sigil": "NULL1-U1U1U-U1U1U-U1U1U-U1U1U-U1U1U-0"}, RUN_A)[1])
    assert body3["valid"] is False and "Crockford" in body3["detail"]
    # a valid NULL1 — no "sigil" word in the human-facing answer
    sig = _own_sigil(mod)
    body4 = json.loads(mod.action_temple_sigil_validate({"sigil": sig}, RUN_A)[1])
    assert body4["valid"] is True and body4["detail"] == "valid NULL1"
    assert "sigil" not in body4["detail"].lower().replace("null1", "")


def test_lookup_unknown_says_unknown_null1(tmp_path):
    mod, _ctx, _disc = make_temple(tmp_path)
    # a format-valid NULL1 that nobody ever issued
    serial = mod._sigil_new_serial()
    stranger = mod._sigil_format(serial, mod._sigil_check_value(serial))
    ok2, detail2 = mod.action_temple_sigil_lookup({"sigil": stranger}, RUN_A)
    assert not ok2 and detail2.startswith("unknown NULL1:")
    # a broken format — invalid NULL1 (not "invalid sigil")
    sig = _own_sigil(mod)
    ok3, detail3 = mod.action_temple_sigil_lookup(
        {"sigil": sig[:-1] + ("0" if sig[-1] != "0" else "1")}, RUN_A)
    assert not ok3 and detail3.startswith("invalid NULL1:")


def test_foreign_declaration_refused_null1_led(tmp_path):
    mod, ctx, _disc = make_temple(tmp_path)
    own = _own_sigil(mod)
    foreign = json.loads(mod.action_temple_sigil_issue(
        {"agent_id": "agentB"}, RUN_A)[1])["sigil"]
    ok, detail = mod.action_temple_put(
        {"kind": "fact", "key": "k", "value": "v", "sigil": foreign}, RUN_A)
    assert not ok
    assert detail.startswith("NULL1 mismatch:")        # a human reads NULL1
    assert foreign in detail and own in detail
    # the machine reads the error name null1_mismatch (the NULL1 audit convention)
    audit = pathlib.Path(ctx.data_path("audit/temple_audit.jsonl")) \
        .read_text(encoding="utf-8")
    assert '"error": "null1_mismatch"' in audit
    assert '"action": "put_denied"' in audit
    # the bus: custom.temple.denied with the sigil field (the writer's NULL1)
    denied = [data for name, data in ctx.events
              if name == "custom.temple.denied"]
    assert denied and denied[0].get("sigil") == own


def test_store_refused_foreign_declaration(tmp_path):
    mod, ctx, _disc = make_temple(tmp_path)
    own = _own_sigil(mod)
    foreign = json.loads(mod.action_temple_sigil_issue(
        {"agent_id": "agentB"}, RUN_A)[1])["sigil"]
    ok, detail = mod.action_temple_store(
        {"kind": "note", "key": "n", "value": "v", "sigil": foreign}, RUN_A)
    assert not ok and detail.startswith("NULL1 mismatch:")
    audit = pathlib.Path(ctx.data_path("audit/temple_audit.jsonl")) \
        .read_text(encoding="utf-8")
    assert '"error": "null1_mismatch"' in audit
    denied = [data for name, data in ctx.events
              if name == "custom.temple.denied"]
    assert denied and denied[0].get("sigil") == own


# ---------------------------------------- sigil in audit + bus payloads

def test_audit_records_and_store_events_carry_sigil(tmp_path):
    mod, ctx, _disc = make_temple(tmp_path)
    ok, _ = mod.action_temple_put({"kind": "fact", "key": "k", "value": "v"},
                                  RUN_A)
    assert ok
    own = _own_sigil(mod)
    # audit JSONL: field sigil, value NULL1-... (NULL1 convention §4)
    lines = [json.loads(l) for l in pathlib.Path(
        ctx.data_path("audit/temple_audit.jsonl"))
        .read_text(encoding="utf-8").splitlines() if l.strip()]
    stores = [r for r in lines if r.get("action") == "store"]
    assert stores and stores[0].get("sigil") == own
    assert all("agent_sigil" not in r for r in lines)   # the old name is gone
    # the bus: custom.temple.store carries the sigil even among 8+ keys
    ev = [data for name, data in ctx.events if name == "custom.temple.store"]
    assert ev and ev[0].get("sigil") == own


# ------------------------------------------------------- meta.sigil write

def test_fragment_meta_uses_sigil_key_and_maps_legacy(tmp_path):
    mod, _ctx, disc = make_temple(tmp_path)
    ok, _ = mod.action_temple_put({"kind": "fact", "key": "lang",
                                   "value": "english"}, RUN_A)
    assert ok
    row = mod._get_fragment("agentA", "fact", "lang")
    payload = json.loads(row["body"])
    own = _own_sigil(mod)
    assert payload["meta"]["sigil"] == own              # the new field name
    assert "agent_sigil" not in payload["meta"]         # and it alone
    # v3.0 compatibility: agent_sigil data reads fine (recall maps it)
    payload["meta"]["agent_sigil"] = payload["meta"].pop("sigil")
    payload["checksum"] = mod._checksum(payload)
    mod._q("UPDATE fragments SET body=? WHERE agent_id='agentA'"
           " AND kind='fact'", (json.dumps(payload, ensure_ascii=False),))
    r = json.loads(mod.action_temple_recall(
        {"q": "english", "agent_id": "agentA"}, RUN_A)[1])
    assert r["count"] == 1 and r["hits"][0]["sigil"] == own


def test_denied_event_declared_in_manifest(tmp_path):
    """custom.temple.denied is declared in the manifest and present in
    _EVENT_MAP — the bus is not silent on refusals."""
    from aia.plugins.spec import parse as spec_parse
    here = pathlib.Path(__file__).resolve().parent.parent
    spec = spec_parse(here / "plugin.yaml")
    assert "custom.temple.denied" in spec["events"]
    mod, _ctx, _disc = make_temple(tmp_path)
    assert mod._EVENT_MAP["store_denied"] == "custom.temple.denied"
    assert mod._EVENT_MAP["put_denied"] == "custom.temple.denied"
