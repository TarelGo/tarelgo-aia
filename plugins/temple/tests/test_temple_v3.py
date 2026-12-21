"""temple 3.1.0 — the Discourse synthesis (offline suite).

The spec checklist, offline: sigils (issue idempotent / validate catches a
tampered check / lookup / resolve), a fragment lands in SQLite AND in
Discourse carrying its sigil, the write-behind queue (forum down → pending
→ Patrol delivers → post really in the Temple), recall identical from the hot
cache and from the forum after cache loss (TTL-gated rebuild fallback),
forget marks status:forgotten on the forum, consolidate writes the summary
post and archives the episodes, snapshot+reincarnate on a FRESH instance
restores memory from Discourse, DLP redacts secrets before egress, PII
redaction (email/phone/handle/private-ip/card), the leak guard refuses the
plugin's own credentials, shared store without HITL is refused, a tampered
forum post goes to quarantine with an audit record, async_write=false keeps
the v2 loud failure, sync dead-letters a corrupted queue payload, ping
reports the Discourse API health, sigil classes follow the breed.

Contract: (ok: bool, detail: str), never raises.
"""
import json
import pathlib

import pytest

from temple_fixtures import make_temple, load_temple

RUN_A = {"agent_id": "agentA", "agent_name": "Alpha"}


def _post_raw(disc, pid):
    return disc.posts[int(pid)]["raw"]


# ------------------------------------------------------------- NULL1 sigils

def test_sigil_issue_valid_idempotent_breed_classes(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    ok, d = mod.action_temple_sigil_issue({"agent_id": "1"}, RUN_A)
    b = json.loads(d)
    assert ok and b["sigil"].startswith("NULL1-")
    assert b["class"] == "PRM"                     # roster id 1 is the AIA
    parts = b["sigil"].split("-")
    assert len(parts) == 7 and all(len(p) == 5 for p in parts[1:6])
    ok2, d2 = mod.action_temple_sigil_issue({"agent_id": "1"}, RUN_A)
    b2 = json.loads(d2)
    assert ok2 and b2["sigil"] == b["sigil"] and b2["created"] is False
    # the breed defines the class: AIKI → HNT, an explicit class overrides,
    # junk — refused
    assert json.loads(mod.action_temple_sigil_issue(
        {"agent_id": "2"}, RUN_A)[1])["class"] == "HNT"
    assert json.loads(mod.action_temple_sigil_issue(
        {"agent_id": "tr1", "class": "TRL"}, RUN_A)[1])["class"] == "TRL"
    ok5, _d5 = mod.action_temple_sigil_issue(
        {"agent_id": "bad", "class": "XXX"}, RUN_A)
    assert not ok5


def test_sigil_validate_catches_tampered_check(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    sig = json.loads(mod.action_temple_sigil_issue(
        {"agent_id": "agentA"}, RUN_A)[1])["sigil"]
    ok, d = mod.action_temple_sigil_validate({"sigil": sig}, RUN_A)
    assert ok and json.loads(d)["valid"] is True
    bad = sig[:-1] + ("0" if sig[-1] != "0" else "1")
    ok2, d2 = mod.action_temple_sigil_validate({"sigil": bad}, RUN_A)
    assert not ok2 and json.loads(d2)["valid"] is False
    ok3, d3 = mod.action_temple_sigil_validate({"sigil": "NULL1-NOPE"}, RUN_A)
    assert not ok3 and json.loads(d3)["valid"] is False      # format refused
    # resolve ↔ lookup — one entity, one sigil
    b4 = json.loads(mod.action_temple_sigil_resolve(
        {"agent_id": "agentA"}, RUN_A)[1])
    assert b4["sigil"] == sig
    b5 = json.loads(mod.action_temple_sigil_lookup({"sigil": sig}, RUN_A)[1])
    assert b5["agent_id"] == "agentA" and b5["class"]


# --------------------------------------------------- SQLite + Discourse put

def test_put_lands_in_sqlite_and_discourse_with_sigil(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    ok, detail = mod.action_temple_put(
        {"kind": "fact", "key": "language", "value": "ru"}, RUN_A)
    assert ok, detail
    row = mod._get_fragment("agentA", "fact", "language")
    assert row is not None and row["status"] == "active"
    payload = json.loads(row["body"])
    sigil = payload["meta"]["sigil"]          # the NULL1 convention: field sigil
    assert sigil.startswith("NULL1-")
    # v3.0 compatibility: old agent_sigil data reads fine, recall maps it
    payload["meta"]["agent_sigil"] = payload["meta"].pop("sigil")
    payload["checksum"] = mod._checksum(payload)      # an honest recompute
    mod._q("UPDATE fragments SET body=? WHERE agent_id='agentA' AND kind='fact'",
           (json.dumps(payload, ensure_ascii=False),))
    r = json.loads(mod.action_temple_recall(
        {"q": "ru", "agent_id": "agentA", "kind": "fact"}, RUN_A)[1])
    hits = r.get("hits") or []
    assert hits and hits[0]["sigil"] == sigil
    # the agent's Temple topic carries the sigil in the title; the post —
    # tags in the body
    tid = int(row["topic_id"])
    assert tid in disc.topics and sigil in disc.topics[tid]["title"]
    raw = _post_raw(disc, row["post_id"])
    assert "agent:agentA" in raw and "kind:fact" in raw
    assert "status:active" in raw and '"checksum"' in raw
    # a repeat write spawns neither a topic nor a sigil
    sig_row = mod._q("SELECT sigil FROM sigils WHERE agent_id=? AND active=1",
                     ("agentA",), "one")
    mod.action_temple_put({"kind": "fact", "key": "language", "value": "ru"},
                          RUN_A)
    assert len(disc.topics) == 1
    assert mod._q("SELECT sigil FROM sigils WHERE agent_id=? AND active=1",
                  ("agentA",), "one")["sigil"] == sig_row["sigil"]


# --------------------------------------------------- write-behind sync queue

def test_forum_down_queue_pending_then_patrol_delivers(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    disc.fail_500 = 10                      # the forum is down, persistently
    ok, detail = mod.action_temple_put(
        {"kind": "fact", "key": "k", "value": "v"}, RUN_A)
    assert ok and "queued" in detail        # the write is NOT lost
    body = json.loads(mod.action_temple_sync_status({}, RUN_A)[1])
    assert body["queue"]["pending"] == 1
    # the forum is back — Patrol delivers (spec: "the Patrol retry delivers")
    disc.fail_500 = 0
    ok2, d2 = mod.action_temple_patrol({}, RUN_A)
    sres = json.loads(d2)["sync"]
    assert sres["delivered"] == 1
    row = mod._get_fragment("agentA", "fact", "k")
    assert row["post_id"] in disc.posts
    raw = _post_raw(disc, row["post_id"])
    assert '"key": "k"' in raw and "kind:fact" in raw
    body2 = json.loads(mod.action_temple_sync_status({}, RUN_A)[1])
    assert body2["queue"]["pending"] == 0


def test_sync_push_and_status_dead_letter_on_corruption(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    disc.fail_500 = 10
    mod.action_temple_put({"kind": "note", "key": "n1", "value": "v1"}, RUN_A)
    disc.fail_500 = 0
    # the envelope is corrupted in the queue — an honest dead-letter, not an
    # endless retry
    mod._q("UPDATE sync_queue SET payload='{corrupted' WHERE status='pending'")
    ok, d = mod.action_temple_sync({"direction": "push"}, RUN_A)
    body = json.loads(d)
    assert body["push"]["dead"] == 1 and body["push"]["delivered"] == 0
    st = json.loads(mod.action_temple_sync_status({}, RUN_A)[1])
    assert st["queue"]["dead"] == 1 and st["queue"]["pending"] == 0
    assert "corrupt payload" in st["dead_sample"][0]["last_error"]


def test_async_write_off_keeps_loud_v2_failure(tmp_path):
    mod, ctx, disc = make_temple(tmp_path, cfg={"async_write": "false"})
    disc.fail_500 = 10
    ok, detail = mod.action_temple_put(
        {"kind": "fact", "key": "k", "value": "v"}, RUN_A)
    assert not ok and "HTTP 500" in detail   # like v2: a loud refusal


# ----------------------------------------- recall: hot cache vs the Temple

def test_recall_identical_from_cache_and_forum(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    mod.action_temple_put(
        {"kind": "fact", "key": "coffee", "value": "morning espresso ritual"},
        RUN_A)
    r1 = json.loads(mod.action_temple_recall(
        {"q": "espresso", "agent_id": "agentA"}, RUN_A)[1])
    assert r1["count"] == 1
    hit1 = r1["hits"][0]
    assert hit1["sigil"].startswith("NULL1-")
    # a clean instance on the same forum: the cache is empty — recall pulls
    # from the Temple
    mod2, ctx2, _ = make_temple(tmp_path, disc=disc, sub="inst2")
    r2 = json.loads(mod2.action_temple_recall(
        {"q": "espresso", "agent_id": "agentA"}, RUN_A)[1])
    assert r2["count"] == 1
    hit2 = r2["hits"][0]
    assert hit2["key"] == hit1["key"] == "coffee"
    assert hit2["sigil"] == hit1["sigil"]
    assert mod2._get_fragment("agentA", "fact", "coffee") is not None


# ------------------------------------------------------- forget / consolidate

def test_forget_marks_forgotten_on_forum_and_cleans_index(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    mod.action_temple_put({"kind": "note", "key": "tmp", "value": "a note"},
                          RUN_A)
    pid = mod._get_fragment("agentA", "note", "tmp")["post_id"]
    ok, detail = mod.action_temple_forget({"kind": "note", "key": "tmp"}, RUN_A)
    assert ok and "archived tag" in detail
    assert "status:forgotten" in _post_raw(disc, pid)
    assert mod._get_fragment("agentA", "note", "tmp")["status"] == "forgotten"


def test_consolidate_summary_post_and_archive(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    for i in range(2):
        mod.action_temple_put({"kind": "episode", "key": "e%d" % i,
                               "value": "event %d" % i}, RUN_A)
    ok, detail = mod.action_temple_consolidate(
        {"summary_text": "end-of-night summary", "summary_key": "night-1",
         "archive": "true"}, RUN_A)
    body = json.loads(detail)
    assert body["archived"] == 2
    srow = mod._get_fragment("agentA", "summary", "night-1")
    assert srow and srow["status"] == "active"
    assert srow["post_id"] in disc.posts          # the summary post is in the Temple
    erow = mod._get_fragment("agentA", "episode", "e0")
    assert erow["status"] == "archived"
    assert "status:archived" in _post_raw(disc, erow["post_id"])


# ---------------------------------------- snapshot + reincarnate, fresh instance

def test_snapshot_reincarnate_fresh_instance_from_forum(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    mod.action_temple_put({"kind": "fact", "key": "lang", "value": "english"},
                          RUN_A)
    ok, detail = mod.action_temple_snapshot(
        {"label": "birth", "primary": "true"}, RUN_A)
    assert ok, detail
    ctx.auto_approve = True
    # a CLEAN instance on the same forum: an empty fs-jail, an empty index
    mod2, ctx2, _ = make_temple(tmp_path, disc=disc, sub="inst2")
    ctx2.auto_approve = True
    ok2, d2 = mod2.action_temple_reincarnate(
        {"agent_id": "agentA", "confirm": "REINCARNATE"}, RUN_A)
    assert ok2, d2
    res = json.loads(d2)
    assert res["restored"] >= 1
    r = json.loads(mod2.action_temple_recall(
        {"q": "english", "agent_id": "agentA"}, RUN_A)[1])
    assert r["count"] == 1 and r["hits"][0]["key"] == "lang"


# ------------------------------------------------------------- anti-leak

def test_dlp_secret_redacted_before_forum(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    ok, _ = mod.action_temple_put(
        {"kind": "note", "key": "creds",
         "value": "token: sk-abcdefghijklmnopqrst1234"}, RUN_A)
    assert ok
    raw = _post_raw(disc, mod._get_fragment("agentA", "note", "creds")["post_id"])
    assert "sk-abcdefghijklmnopqrst" not in raw
    assert "[REDACTED:secret-ref]" in raw


def test_pii_redaction_email_phone_handle_ip_card(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    ok, _ = mod.action_temple_put(
        {"kind": "note", "key": "contact",
         "value": "mail ivan@mail.ru, phone +79161234567, handle @ivanov, "
                  "ip 192.168.1.10, card 4111111111111111"}, RUN_A)
    assert ok
    raw = _post_raw(disc, mod._get_fragment("agentA", "note", "contact")["post_id"])
    assert "ivan@mail.ru" not in raw and "[REDACTED:email-ref]" in raw
    assert "+79161234567" not in raw and "[REDACTED:phone-ref]" in raw
    assert "@ivanov" not in raw and "[REDACTED:tg-handle-ref]" in raw
    assert "192.168.1.10" not in raw and "[REDACTED:ip-ref]" in raw
    assert "4111111111111111" not in raw and "[REDACTED:card-ref]" in raw


def test_leak_guard_refuses_own_credentials(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    own_key = ctx._secrets["discourse_api_key"]
    ok, detail = mod.action_temple_put(
        {"kind": "note", "key": "oops",
         "value": "my key: %s" % own_key}, RUN_A)
    assert not ok and "leak guard" in detail
    # nothing written — not into the index, not onto the forum
    assert mod._get_fragment("agentA", "note", "oops") is None
    assert all(own_key not in p["raw"] for p in disc.posts.values())
    assert any(n == "custom.temple.leak" for n, _d in ctx.events)


# ------------------------------------------------- shared HITL / checksum gate

def test_shared_store_without_hitl_is_refused(tmp_path):
    mod, ctx, disc = make_temple(tmp_path, cfg={"mode": "shared",
                                                "category_id": "42",
                                                "hitl_timeout_sec": "1"})
    ctx.next_verdict = "rejected"
    ok, detail = mod.action_temple_put(
        {"kind": "fact", "key": "pub", "value": "v"}, RUN_A)
    assert not ok and "HITL" in detail
    ctx.next_verdict = None                   # silence = REJECT
    ok2, detail2 = mod.action_temple_put(
        {"kind": "fact", "key": "pub2", "value": "v2"}, RUN_A)
    assert not ok2 and "HITL" in detail2


def test_tampered_forum_post_quarantined_with_audit(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    mod.action_temple_put({"kind": "fact", "key": "integrity",
                           "value": "important"}, RUN_A)
    pid = mod._get_fragment("agentA", "fact", "integrity")["post_id"]
    disc.tamper_post(pid, "important", "HACKED")
    ok, detail = mod.action_temple_verify({"deep": "true"}, RUN_A)
    assert ok
    assert mod._q("SELECT COUNT(*) c FROM quarantine", (), "one")["c"] == 1
    audit_blob = pathlib.Path(ctx.data_path("audit/temple_audit.jsonl")) \
        .read_text(encoding="utf-8")
    assert '"action": "quarantine"' in audit_blob


# --------------------------------------------------------- health & metrics

def test_ping_reports_discourse_api_health(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    ok, d = mod.action_temple_ping({}, RUN_A)
    body = json.loads(d)
    assert body["version"] == __import__("yaml").safe_load((pathlib.Path(__file__).resolve().parents[1] / "plugin.yaml").read_text())["version"]
    assert body["sigils"] is True and "sync_pending" in body
    assert "api_health" in body and "keeper_temple_keeper" in body["api_health"]


def test_stats_report_sigil_and_queue(tmp_path):
    mod, ctx, disc = make_temple(tmp_path)
    mod.action_temple_put({"kind": "fact", "key": "k", "value": "v"}, RUN_A)
    body = json.loads(mod.action_temple_stats({}, RUN_A)[1])
    assert body["sigil"] and body["sigil"]["sigil"].startswith("NULL1-")
    assert body["sync_queue"] == {"pending": 0, "dead": 0}
    assert body["driver"] == "discourse"
