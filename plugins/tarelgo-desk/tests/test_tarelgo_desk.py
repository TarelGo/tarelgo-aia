"""tarelgo-desk 1.0.0 — offline unit suite (fake kernel, no AIA).

Covers: manifest validity, the bundled seed (installed into an EMPTY book
only, admin edits win, seed=false skips), address book CRUD (slug rules,
kind rules, duplicate/update/refuse paths, list filters), the devlog
(append/tail/search, per-slug retention, honest refusals), handoff briefs
(save/show/keep cap, composed from entry + log), desk_recall (the
'new session' loader — brief composition, refusal for unknown slugs),
desk_status (activity + STALE flags), event bus signatures, fs-jail
discipline and the greppable tarelgo:desk:v1 brand line.
"""
import importlib.util
import json
import pathlib
import sys

import pytest

from aia.plugins import spec as spec_mod
from aia.plugins.spec import PluginSpecError

HERE = pathlib.Path(__file__).resolve().parent.parent


def load_module(unique_name: str = "tarelgo_desk_main"):
    """Load the desk's entry module standalone under a unique name
    (the adapters' rule: never `import conftest`, never share names)."""
    spec = importlib.util.spec_from_file_location(unique_name,
                                                  HERE / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


def out(run_ctx: dict) -> dict:
    """The desk's namespace in the run context, the kernel's way:
    actions store under run_ctx['vars']['desk'] so {desk.brief} renders."""
    return (run_ctx.get("vars") or {}).get("desk") or {}


# ------------------------------------------------------------ 1. manifest
def test_manifest_is_valid():
    mf = HERE / "plugin.yaml"
    assert mf.exists()
    s = spec_mod.parse(mf)
    assert s["name"] == "tarelgo-desk"
    assert s["version"] == "1.0.0"
    assert s["entry"] == "plugin.py"
    assert s["permissions"]["fs"] is True
    assert s["permissions"]["network"] == []
    assert s["permissions"]["secrets"] == []
    names = [a["name"] for a in s["actions"]]
    assert names == ["desk_book", "desk_log", "desk_handoff",
                     "desk_recall", "desk_status"]
    keys = {c["key"] for c in s["permissions"]["config"]}
    assert keys == {"stale_days", "log_max", "handoffs_kept", "seed"}
    assert all(a["description"] for a in s["actions"])
    assert s["description"].startswith("The agent's coding desk")


def test_manifest_unknown_key_refused(tmp_path):
    bad = tmp_path / "plugin.yaml"
    text = (HERE / "plugin.yaml").read_text(encoding="utf-8")
    bad.write_text(text + "\npriority_bogus: 1\n", encoding="utf-8")
    with pytest.raises(PluginSpecError):
        spec_mod.parse(bad)


def test_signature_and_seed_file_present():
    assert (HERE / "seed-book.json").exists()
    seed = json.loads((HERE / "seed-book.json").read_text(encoding="utf-8"))
    assert seed["signature"] == "tarelgo:desk:v1"
    slugs = set(seed["entries"])
    assert {"tarelgo-aia", "tarelgo-standards",
            "tarelgo-official-plugins"} <= slugs
    for slug, fields in seed["entries"].items():
        assert fields["kind"] in ("repo", "dir", "service", "doc",
                                  "host", "other")


# ------------------------------------------------------------ 2. the seed
def test_seed_installs_into_empty_book(desk, ctx):
    vars_ = {}
    ok, detail = desk.action_desk_book({"op": "list"}, vars_)
    assert ok
    entries = out(vars_)["entries"]
    assert out(vars_)["count"] == 5
    assert {e["slug"] for e in entries} == {
        "tarelgo-aia", "tarelgo-standards", "tarelgo-official-plugins",
        "tarelgo-skill-remote", "tarelgo-desk-playbook"}
    assert all(e["source"] == "bundled-seed" for e in entries)
    aia = next(e for e in entries if e["slug"] == "tarelgo-aia")
    assert aia["url"] == "https://github.com/TarelGo/tarelgo-aia"
    assert aia["branch"] == "main"
    assert "kernel is sacred" in aia["notes"]
    assert any("seed installed" in msg for (_, msg) in ctx.logs)


def test_seed_never_overwrites_admin_book(desk, ctx):
    ok, _ = desk.action_desk_book(
        {"op": "update", "slug": "tarelgo-aia",
         "notes": "admin's own note, the seed must not win"}, {})
    assert ok
    # simulate a kernel reload with the seed still enabled
    desk.CTX = None
    desk.on_load(ctx)
    vars_ = {}
    desk.action_desk_book({"op": "get", "slug": "tarelgo-aia"}, vars_)
    assert out(vars_)["entry"]["notes"] == \
        "admin's own note, the seed must not win"
    assert out(vars_)["entry"]["source"] == "admin"


def test_seed_config_off_skips_install(ctx):
    ctx._cfg["seed"] = "false"
    mod = load_module()
    mod.CTX = None
    mod.on_load(ctx)
    vars_ = {}
    mod.action_desk_book({"op": "list"}, vars_)
    assert out(vars_)["count"] == 0
    mod.CTX = None


# ------------------------------------------------------ 3. address book
def test_book_add_get_roundtrip(desk):
    ok, detail = desk.action_desk_book(
        {"op": "add", "slug": "zai-workbench", "kind": "repo",
         "url": "https://github.com/TarelGo/tarelgo-aia",
         "path": "/srv/work/tarelgo-aia", "branch": "feat/desk",
         "tags": "core, desk, TarelGo_1",
         "notes": "the agent's own working clone"}, {})
    assert ok and "added 'zai-workbench'" in detail
    vars_ = {}
    ok, _ = desk.action_desk_book({"op": "get", "slug": "zai-workbench"},
                                  vars_)
    assert ok
    e = out(vars_)["entry"]
    assert e["kind"] == "repo"
    assert e["tags"] == ["core", "desk", "tarelgo_1"]
    assert e["source"] == "admin"
    assert e["created"] and e["updated"]


def test_book_duplicate_add_refused_then_update_works(desk):
    ok, detail = desk.action_desk_book(
        {"op": "add", "slug": "tarelgo-aia", "kind": "repo"}, {})
    assert not ok and "already exists" in detail
    ok, detail = desk.action_desk_book(
        {"op": "update", "slug": "tarelgo-aia", "branch": "release"},
        {})
    assert ok and "updated 'tarelgo-aia'" in detail
    vars_ = {}
    desk.action_desk_book({"op": "get", "slug": "tarelgo-aia"}, vars_)
    assert out(vars_)["entry"]["branch"] == "release"


def test_book_slug_rules(desk):
    for bad in ("", "UPPER", "9lives", "-lead", "has space", "../evil",
                "x" * 60):
        ok, _ = desk.action_desk_book({"op": "add", "slug": bad,
                                       "kind": "repo"}, {})
        assert not ok, f"slug {bad!r} must be refused"
    ok, _ = desk.action_desk_book({"op": "add", "slug": "a", "kind": "dir"},
                                  {})
    assert ok  # one-char slug is fine


def test_book_kind_rules(desk):
    ok, detail = desk.action_desk_book(
        {"op": "add", "slug": "kindless", "kind": "spaceship"}, {})
    assert not ok and "kind" in detail
    ok, _ = desk.action_desk_book({"op": "add", "slug": "kindless"}, {})
    assert ok  # kind optional on add -> defaults to 'other' via fields
    vars_ = {}
    desk.action_desk_book({"op": "get", "slug": "kindless"}, vars_)
    assert out(vars_)["entry"]["kind"] == "other"


def test_book_list_filters(desk):
    desk.action_desk_book({"op": "add", "slug": "repo-one", "kind": "repo",
                           "url": "https://github.com/TarelGo/x",
                           "tags": ["alpha"]}, {})
    desk.action_desk_book({"op": "add", "slug": "doc-one", "kind": "doc",
                           "notes": "the deploy runbook"}, {})
    vars_ = {}
    desk.action_desk_book({"op": "list", "kind": "repo"}, vars_)
    assert out(vars_)["count"] >= 1
    assert all(e["kind"] == "repo" for e in out(vars_)["entries"])
    desk.action_desk_book({"op": "list", "tag": "alpha"}, vars_)
    assert {e["slug"] for e in out(vars_)["entries"]} >= {"repo-one"}
    desk.action_desk_book({"op": "list", "query": "runbook"}, vars_)
    assert {e["slug"] for e in out(vars_)["entries"]} >= {"doc-one"}


def test_book_remove_keeps_history(desk):
    desk.action_desk_log({"op": "append", "slug": "gone-soon",
                          "summary": "added then removed on purpose"}, {})
    desk.action_desk_book({"op": "add", "slug": "gone-soon", "kind": "dir"},
                          {})
    ok, detail = desk.action_desk_book({"op": "remove", "slug": "gone-soon"},
                                       {})
    assert ok and "removed 'gone-soon'" in detail
    ok, detail = desk.action_desk_book({"op": "get", "slug": "gone-soon"},
                                       {})
    assert not ok
    # the devlog remembers
    vars_ = {}
    ok, _ = desk.action_desk_log({"slug": "gone-soon", "n": 5}, vars_)
    assert ok and out(vars_)["count"] == 1


# ------------------------------------------------------------ 4. devlog
def test_log_append_tail_roundtrip(desk):
    for i in range(3):
        ok, detail = desk.action_desk_log(
            {"op": "append", "slug": "tarelgo-aia",
             "summary": f"step {i}: moved the needle",
             "artifacts": ["commit abc1234"],
             "next": [f"step {i + 1}"], "actor": "zai"}, {})
        assert ok and "devlog 'tarelgo-aia'" in detail
    vars_ = {}
    ok, detail = desk.action_desk_log({"slug": "tarelgo-aia", "n": 2},
                                      vars_)
    assert ok and out(vars_)["count"] == 2
    assert out(vars_)["log"][-1]["summary"] == "step 2: moved the needle"
    assert out(vars_)["log"][-1]["actor"] == "zai"
    assert "last 2 of 3" in detail


def test_log_append_requires_summary_and_valid_slug(desk):
    ok, detail = desk.action_desk_log({"op": "append", "slug": "tarelgo-aia",
                                       "summary": "   "}, {})
    assert not ok and "summary" in detail
    ok, _ = desk.action_desk_log({"op": "append", "slug": "BAD SLUG",
                                  "summary": "x"}, {})
    assert not ok
    ok, _ = desk.action_desk_log({"op": "append", "summary": "no slug"}, {})
    assert not ok


def test_log_retention_per_slug(desk):
    ctx2 = desk.CTX
    ctx2._cfg["log_max"] = "60"
    for i in range(65):
        ok, _ = desk.action_desk_log(
            {"op": "append", "slug": "retained",
             "summary": f"line {i:03d}"}, {})
        assert ok
    vars_ = {}
    desk.action_desk_log({"slug": "retained", "n": 100}, vars_)
    assert out(vars_)["count"] == 60
    first = out(vars_)["log"][0]["summary"]
    assert first == "line 005"          # the oldest five were trimmed
    # other slugs untouched
    desk.action_desk_log({"op": "append", "slug": "other",
                          "summary": "untouched stream"}, {})
    desk.action_desk_log({"slug": "other", "n": 5}, vars_)
    assert out(vars_)["count"] == 1


def test_log_search(desk):
    desk.action_desk_log({"op": "append", "slug": "tarelgo-aia",
                          "summary": "rebuilt the source zip"}, {})
    desk.action_desk_log({"op": "append", "slug": "tarelgo-aia",
                          "summary": "audited the plugin count"}, {})
    vars_ = {}
    ok, detail = desk.action_desk_log(
        {"slug": "tarelgo-aia", "op": "search", "query": "SOURCE ZIP"},
        vars_)
    assert ok and out(vars_)["count"] == 1
    ok, _ = desk.action_desk_log({"slug": "tarelgo-aia", "op": "search"},
                                 vars_)
    assert not ok       # query required


# ------------------------------------------------------- 5. handoff
def test_handoff_save_show_roundtrip(desk):
    desk.action_desk_log({"op": "append", "slug": "tarelgo-standards",
                          "summary": "wave-2 specs drafted"}, {})
    ok, detail = desk.action_desk_handoff(
        {"op": "save", "slug": "tarelgo-standards",
         "note": "specs drafted, validator green, README pending",
         "next": ["write README", "push to GitHub"]}, {})
    assert ok and "saved" in detail and "{desk.brief}" in detail
    vars_ = {}
    ok, detail = desk.action_desk_handoff(
        {"op": "show", "slug": "tarelgo-standards"}, vars_)
    assert ok
    brief = out(vars_)["brief"]
    assert brief["signature"] == "tarelgo:desk:v1"
    assert brief["entry"]["url"] == \
        "https://github.com/TarelGo/tarelgo-standards"
    assert brief["note"].startswith("specs drafted")
    assert brief["next"] == ["write README", "push to GitHub"]
    assert len(brief["log_tail"]) == 1


def test_handoff_save_requires_content(desk):
    ok, detail = desk.action_desk_handoff(
        {"op": "save", "slug": "tarelgo-aia", "note": "", "next": []}, {})
    assert not ok and "empty handoff" in detail


def test_handoff_keep_cap(desk):
    desk.CTX._cfg["handoffs_kept"] = "3"
    for i in range(5):
        ok, _ = desk.action_desk_handoff(
            {"op": "save", "slug": "capped", "note": f"handoff {i}"}, {})
        assert ok
    d = desk._handoff_dir("capped")
    briefs = sorted(p.name for p in d.glob("brief-*.json"))
    assert len(briefs) == 3
    vars_ = {}
    desk.action_desk_handoff({"op": "show", "slug": "capped"}, vars_)
    assert out(vars_)["brief"]["note"] == "handoff 4"   # latest wins


def test_handoff_show_without_save_refuses(desk):
    ok, detail = desk.action_desk_handoff(
        {"op": "show", "slug": "never-saved"}, {})
    assert not ok and "no saved brief" in detail


# ------------------------------------------------------------ 6. recall
def test_recall_composes_full_brief(desk):
    desk.action_desk_log({"op": "append", "slug": "tarelgo-aia",
                          "summary": "session one: plugin shipped"}, {})
    desk.action_desk_handoff({"op": "save", "slug": "tarelgo-aia",
                              "note": "all suites green, zips rebuilt",
                              "next": ["push tomorrow"]}, {})
    vars_ = {}
    ok, detail = desk.action_desk_recall({"slug": "tarelgo-aia"}, vars_)
    assert ok and "{desk.brief}" in detail
    brief = out(vars_)["brief"]
    assert brief["entry"]["slug"] == "tarelgo-aia"
    assert brief["handoff"]["note"] == "all suites green, zips rebuilt"
    assert brief["log_tail"][-1]["summary"] == \
        "session one: plugin shipped"


def test_recall_without_handoff_still_returns_context(desk):
    desk.action_desk_log({"op": "append", "slug": "tarelgo-standards",
                          "summary": "log-only history"}, {})
    vars_ = {}
    ok, detail = desk.action_desk_recall({"slug": "tarelgo-standards"},
                                         vars_)
    assert ok
    brief = out(vars_)["brief"]
    assert brief["handoff"] is None
    assert len(brief["log_tail"]) == 1


def test_recall_unknown_slug_refused(desk):
    ok, detail = desk.action_desk_recall({"slug": "ghost-project"}, {})
    assert not ok and "not in the address book" in detail


# ------------------------------------------------------------ 7. status
def test_status_overview_and_stale_flag(desk):
    ok, detail = desk.action_desk_status({}, {})
    assert ok and "project(s)" in detail
    vars_ = {}
    desk.action_desk_status({}, vars_)
    st = out(vars_)["status"]
    assert st["projects"] == 5 and st["seeded"] == 5
    assert {r["slug"] for r in st["entries"]} >= {"tarelgo-aia"}
    row = next(r for r in st["entries"] if r["slug"] == "tarelgo-aia")
    assert row["stale"] is False          # seeded today
    assert row["log_lines"] == 0
    # forge an old devlog line -> stale
    p = desk._log_path()
    lines = desk._load_log()
    lines.append({"ts": "2020-01-01T00:00:00Z", "slug": "tarelgo-aia",
                  "actor": "ghost", "summary": "ancient history",
                  "artifacts": [], "next": []})
    desk._save_log(lines)
    desk.action_desk_status({}, vars_)
    row = next(r for r in out(vars_)["status"]["entries"]
               if r["slug"] == "tarelgo-aia")
    assert row["stale"] is True and row["log_lines"] == 1
    assert p.exists()


def test_status_stale_disabled_at_zero(desk):
    desk.CTX._cfg["stale_days"] = "0"
    lines = desk._load_log()
    lines.append({"ts": "2020-01-01T00:00:00Z", "slug": "tarelgo-aia",
                  "actor": "ghost", "summary": "ancient",
                  "artifacts": [], "next": []})
    desk._save_log(lines)
    vars_ = {}
    ok, _ = desk.action_desk_status({}, vars_)
    assert ok
    row = next(r for r in out(vars_)["status"]["entries"]
               if r["slug"] == "tarelgo-aia")
    assert row["stale"] is False


# ------------------------------------------- 8. events, brand, jail
def test_events_emitted_on_mutations(desk, ctx):
    desk.action_desk_book({"op": "add", "slug": "evt-check",
                           "kind": "repo"}, {})
    desk.action_desk_log({"op": "append", "slug": "evt-check",
                          "summary": "one line"}, {})
    desk.action_desk_handoff({"op": "save", "slug": "evt-check",
                              "note": "done"}, {})
    kinds = [e for e, _ in ctx.events]
    assert "custom.tarelgo.desk.book.changed" in kinds
    assert "custom.tarelgo.desk.log.appended" in kinds
    assert "custom.tarelgo.desk.handoff.saved" in kinds


def test_brand_line_greppable(desk, ctx):
    desk.action_desk_book({"op": "add", "slug": "brand-check",
                           "kind": "doc"}, {})
    assert any("tarelgo:desk:v1" in msg for (_, msg) in ctx.logs)
    assert any(msg.startswith("[tarelgo:desk]") for (_, msg) in ctx.logs)


def test_fs_jail_discipline(desk):
    # the desk never writes outside its private dir, even with hostile data
    ok, _ = desk.action_desk_book(
        {"op": "add", "slug": "jail-check", "kind": "dir",
         "path": "../../elsewhere", "notes": "path stored verbatim, "
         "never resolved"}, {})
    assert ok      # the PATH is data, not a write target
    base = desk.CTX.data_path("")
    stray = [p for p in base.parent.parent.parent.rglob("book.json")
             if desk.CTX.data_path("book.json") != p]
    assert not stray


def test_torn_devlog_tail_is_skipped(desk):
    p = desk._log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"ts":"2026-01-01T00:00:00Z","slug":"torn","actor":"a",'
                 '"summary":"good line","artifacts":[],"next":[]}\n'
                 '{"ts":"torn', encoding="utf-8")
    vars_ = {}
    ok, _ = desk.action_desk_log({"slug": "torn", "n": 10}, vars_)
    assert ok and out(vars_)["count"] == 1
    ok, _ = desk.action_desk_log({"op": "append", "slug": "torn",
                                  "summary": "still writable"}, {})
    assert ok
