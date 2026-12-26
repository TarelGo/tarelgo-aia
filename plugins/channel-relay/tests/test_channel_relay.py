"""channel-relay offline tests — manifest, scan, dedup, caps, captions."""
import json
import sqlite3
import time
from contextlib import closing

from conftest import add_source

TME_HTML = """
<div class="tgme_widget_message ..." data-post="daily_cat_clips/101">
  <div class="tgme_widget_message_text">Cat video of the day!</div>
  <video src="https://cdn2.telesco.pe/file/cat101.mp4"></video>
</div>
<div class="tgme_widget_message ..." data-post="daily_cat_clips/102">
  <div class="tgme_widget_message_text">Second post with <b>bold</b>.</div>
  <div style="background-image:url('https://cdn4.telesco.pe/file/p102.jpg')"></div>
</div>
<div class="tgme_widget_message ..." data-post="daily_cat_clips/103">
</div>
"""

TG_UPDATES = {"ok": True, "status": 200, "text": "", "error": "",
              "json": {"ok": True, "result": [
    {"update_id": 10, "channel_post": {
        "message_id": 501, "text": "hello from the channel",
        "chat": {"id": -1001234}}},
    {"update_id": 11, "channel_post": {
        "message_id": 502, "video": {"file_id": "VID1"},
        "caption": "cute", "chat": {"id": -1001234}}},
    {"update_id": 12, "channel_post": {
        "message_id": 7, "text": "other channel",
        "chat": {"id": -1009999}}},
]}}


# ------------------------------------------------------------ manifest
def test_source_add_happy(relay, ctx):
    ok, d = add_source(relay, ctx)
    assert ok and "saved" in d, d
    out = {"vars": {}}
    ok2, d2 = relay.action_relay_source({"op": "list"}, out)
    assert ok2 and d2.startswith("1 source")
    row = out["vars"]["relay"]["sources"][0]
    assert row["kind"] == "telegram_public"
    assert row["media"] == 1 and row["mode"] == "auto"


def test_source_validations(relay, ctx):
    cases = [
        {"kind": "rss"}, {"kind": "instagram"},
        {"kind": "telegram_public", "target_kind": "instagram"},
        {"kind": "telegram_public", "target_kind": "max", "channel": "@x",
         "target_chat": ""},
        {"kind": "telegram_bot", "channel": "@notnumeric"},
        {"kind": "telegram_public", "target_kind": "max",
         "target_chat": "@notnumeric"},
    ]
    for over in cases:
        ok, d = add_source(relay, ctx, **over)
        assert not ok, over
    ok, d = add_source(relay, ctx, name="Bad Name")
    assert not ok and "name must match" in d


def test_source_set_pause_remove(relay, ctx):
    add_source(relay, ctx)
    ok, d = relay.action_relay_source({"op": "set", "name": "cats",
                                       "status": "paused",
                                       "interval_min": "15"}, {})
    assert ok and "updated" in d
    row = relay._get_source("cats")
    assert row["status"] == "paused" and row["interval_min"] == 15
    ok2, _ = relay.action_relay_source({"op": "set", "name": "cats",
                                        "status": "bogus"}, {})
    assert not ok2
    ok3, d3 = relay.action_relay_source({"op": "remove", "name": "cats"}, {})
    assert ok3 and "removed" in d3
    assert relay._get_source("cats") is None


# ------------------------------------------------------------ captions
def test_tpl_fill(relay, ctx):
    post = {"text": "The video", "url": "https://t.me/c/1"}
    out = relay._tpl_fill("From {channel}: {title} {url}", post,
                          {"channel": "@daily_cat_clips"})
    assert out == "From daily_cat_clips: The video https://t.me/c/1"


def test_clean_html(relay):
    out = relay._clean_html("<p>a<br>b</p><script>x</script>")
    assert "x" not in out and "a" in out and "b" in out


# -------------------------------------------------------------- scans
def test_scan_public_parses_posts(relay, ctx):
    relay._get = lambda url, headers=None: {
        "ok": True, "status": 200, "text": TME_HTML, "json": None,
        "error": ""}
    add_source(relay, ctx)
    row = relay._get_source("cats")
    posts, err = relay._tg_scan_public(row)
    assert err == ""
    assert [p["id"] for p in posts] == [101, 102, 103]
    assert posts[0]["media_kind"] == "video"
    assert posts[0]["media_url"].endswith(".mp4")
    assert posts[1]["media_kind"] == "photo"
    assert posts[2]["media_kind"] == ""
    assert "Cat video" in posts[0]["text"]
    assert "bold" in posts[1]["text"]


def test_scan_public_rejects_bad_names(relay, ctx):
    add_source(relay, ctx, channel="@bad name!")
    row = relay._get_source("cats")
    posts, err = relay._tg_scan_public(row)
    assert not posts and "bad public channel" in err


def test_scan_bot_filters_chat_and_cursors(relay, ctx):
    relay._tg_call = lambda method, token, params=None: TG_UPDATES
    add_source(relay, ctx, kind="telegram_bot", channel="-1001234",
               target_kind="telegram", target_chat="-100777")
    row = relay._get_source("cats")
    posts, err = relay._tg_scan_bot(row)
    assert err == ""
    assert [p["id"] for p in posts] == [501, 502]
    assert posts[1]["media_file_id"] == "VID1"
    with closing(sqlite3.connect(str(ctx.data_path(
            "channel-relay.db")))) as con:
        cursor = con.execute("SELECT value FROM cursors WHERE source_id=1"
                             ).fetchone()[0]
    assert cursor == "13"   # max update_id + 1


def test_scan_max_history(relay, ctx):
    relay._get = lambda url, headers=None: {
        "ok": True, "status": 200, "json": {"messages": [
            {"seq": 12, "body": {"text": "newest"}},
            {"seq": 11, "body": {"text": "older",
                                 "attachments": [{"type": "video",
                                                  "payload": {
                                                      "url": "https://x/v"}}]}},
        ]}, "text": "", "error": ""}
    add_source(relay, ctx, kind="max_channel", channel="-100555",
               target_kind="telegram", target_chat="-100777")
    row = relay._get_source("cats")
    posts, err = relay._max_scan(row)
    assert err == ""
    assert [p["text"] for p in posts] == ["older", "newest"]  # oldest first
    assert posts[0]["media_url"] == "https://x/v"


# -------------------------------------------------------------- relay
def _ground(relay, posts):
    """Patch the SCANNER (not _new_posts) so the real dedup filter runs."""
    def scanner(source):
        return ([dict(p, media_file_id=p.get("media_file_id", ""),
                      media_kind=p.get("media_kind", ""),
                      media_url=p.get("media_url", ""),
                      url=p.get("url", "")) for p in posts], "")
    relay._tg_scan_public = scanner


def test_relay_dedup_never_twice(relay, ctx):
    add_source(relay, ctx)
    relay._max_send = lambda token, chat, text, att: (True, "sent")
    posts = [{"id": 1, "post_key": "c/1", "text": "one", "url": "u1"},
             {"id": 2, "post_key": "c/2", "text": "two", "url": "u2"}]
    _ground(relay, posts)
    row = relay._get_source("cats")
    relayed, err = relay._relay_cycle(row)
    assert relayed == 2 and err == ""
    relayed2, _ = relay._relay_cycle(row)
    assert relayed2 == 0  # both marked seen
    relay._tg_scan_public = lambda source: ([
        {"id": 1, "post_key": "c/1", "text": "REPLAY", "url": ""}], "")
    relayed3, _ = relay._relay_cycle(row)
    assert relayed3 == 0  # the replay is still deduped by post_key


def test_relay_failed_post_retries(relay, ctx):
    add_source(relay, ctx)
    calls = []
    relay._max_send = lambda token, chat, text, att: (
        calls.append(text) or (False, "max send: down"))
    _ground(relay, [{"id": 1, "post_key": "c/1", "text": "one", "url": ""}])
    row = relay._get_source("cats")
    relayed, err = relay._relay_cycle(row)
    assert relayed == 0 and "max send" in err
    relay._max_send = lambda token, chat, text, att: (True, "sent")
    relayed2, _ = relay._relay_cycle(row)
    assert relayed2 == 1  # the failed post was retried, not dropped


def test_relay_caps_per_source_and_fleet(relay, ctx):
    add_source(relay, ctx, max_posts_per_day="2")
    relay._max_send = lambda token, chat, text, att: (True, "sent")
    posts = [{"id": i, "post_key": f"c/{i}", "text": f"p{i}", "url": ""}
             for i in range(1, 6)]
    _ground(relay, posts)
    row = relay._get_source("cats")
    relayed, _ = relay._relay_cycle(row)
    assert relayed == 2  # source cap
    with closing(sqlite3.connect(str(ctx.data_path(
            "channel-relay.db")))) as con:
        day = con.execute("SELECT relayed FROM stats").fetchone()[0]
    assert day == 2
    # fleet cap: one post left in the fleet budget
    ctx._cfg["relay_max_posts_per_day"] = "3"
    _ground(relay, [{"id": i, "post_key": f"c/{i}", "text": f"p{i}",
                     "url": ""} for i in range(3, 6)])
    relayed2, _ = relay._relay_cycle(row)
    assert relayed2 == 1


def test_relay_one_text_path_max(relay, ctx):
    add_source(relay, ctx)
    sent = {}
    relay._max_send = lambda token, chat, text, att: (
        sent.update({"chat": chat, "text": text, "att": att}) or (True, "s"))
    post = {"id": 1, "post_key": "c/1", "text": "hello", "url": ""}
    ok, d = relay._relay_one(relay._get_source("cats"), post, "cap")
    assert ok and sent["text"] == "cap"
    assert sent["chat"] == "-100555"


def test_relay_one_tg_copy_uses_file_id(relay, ctx):
    add_source(relay, ctx, target_kind="telegram", target_chat="-100777")
    copied = {}
    relay._tg_copy = lambda token, from_chat, mid, chat, caption: (
        copied.update({"from": from_chat, "mid": mid, "chat": chat,
                       "caption": caption}) or (True, "copied"))
    post = {"id": 502, "post_key": "-1001234:502",
            "text": "cute", "url": "", "media_file_id": "VID1",
            "media_kind": "video"}
    ok, d = relay._relay_one(relay._get_source("cats"), post, "my caption")
    assert ok and "copied" in d
    assert copied == {"from": "-1001234", "mid": 502,
                      "chat": "-100777", "caption": "my caption"}


def test_relay_one_media_disabled_appends_link(relay, ctx):
    ctx._cfg["relay_media"] = "0"
    add_source(relay, ctx, media="0")
    sent = {}
    relay._max_send = lambda token, chat, text, att: (
        sent.update({"text": text}) or (True, "s"))
    post = {"id": 101, "post_key": "c/101", "text": "cat!",
            "url": "https://t.me/daily_cat_clips/101",
            "media_url": "https://cdn2.telesco.pe/file/cat.mp4",
            "media_kind": "video"}
    ok, _ = relay._relay_one(relay._get_source("cats"), post, "")
    assert ok
    assert "t.me/daily_cat_clips/101" in sent["text"]


def test_media_host_allowlist(relay):
    assert relay._media_host_ok("https://cdn2.telesco.pe/file/x.mp4")
    assert relay._media_host_ok("https://cdn.telegram.org/x")
    assert not relay._media_host_ok("https://evil.example/x.mp4")
    assert not relay._media_host_ok("https://telesco.pe.evil.com/x.mp4")


def test_download_refuses_bad_hosts(relay, ctx):
    path, err = relay._download("http://cdn2.telesco.pe/x", "a")
    assert not path and "refused" in err


# ------------------------------------------------------------- actions
def test_actions_scan_repost_status(relay, ctx):
    add_source(relay, ctx)
    _ground(relay, [{"id": 1, "post_key": "c/1", "text": "one",
                     "url": ""}])
    out = {"vars": {}}
    ok, d = relay.action_relay_scan({"source": "cats"}, out)
    assert ok and "1 new post" in d
    assert out["vars"]["relay"]["text"].startswith("1.")
    ok2, d2 = relay.action_relay_scan({"source": "nope"}, {})
    assert not ok2 and "not found" in d2
    ok3, d3 = relay.action_relay_repost({"source": "cats",
                                         "dry_run": "1"}, {})
    assert ok3 and "would relay" in d3
    relay._max_send = lambda token, chat, text, att: (True, "sent")
    ok4, d4 = relay.action_relay_repost({"source": "cats", "limit": "1"}, {})
    assert ok4 and "1 post(s) delivered" in d4
    out2 = {"vars": {}}
    ok5, d5 = relay.action_relay_status({}, out2)
    assert ok5 and "relayed today 1/60" in d5


def test_repost_paused_source_refused(relay, ctx):
    add_source(relay, ctx)
    relay.action_relay_source({"op": "set", "name": "cats",
                               "status": "paused"}, {})
    ok, d = relay.action_relay_repost({"source": "cats"}, {})
    assert not ok and "paused" in d


def test_relay_run_all_auto(relay, ctx):
    add_source(relay, ctx)
    add_source(relay, ctx, name="dogs", mode="manual")
    relay._tg_scan_public = lambda source: ([], "")
    ok, d = relay.action_relay_run({}, {})
    assert ok and "over 1 source" in d  # only auto-mode sources count


def test_conveyor_disabled_by_default(relay, ctx):
    add_source(relay, ctx)
    assert relay._flag("relay_poll_enabled") is False


def test_journal_written(relay, ctx):
    add_source(relay, ctx)
    relay._max_send = lambda token, chat, text, att: (True, "sent")
    _ground(relay, [{"id": 1, "post_key": "c/1", "text": "one", "url": ""}])
    relay._relay_cycle(relay._get_source("cats"))
    lines = ctx.data_path(relay.JOURNAL_FILE).read_text(
        encoding="utf-8").splitlines()
    entry = json.loads(lines[-1])
    assert entry["event"] == "relayed" and entry["source"] == "cats"


def test_media_retention_sweep(relay, ctx):
    media_dir = ctx.data_path(relay.MEDIA_DIR)
    media_dir.mkdir(parents=True, exist_ok=True)
    old = media_dir / "old.mp4"
    old.write_bytes(b"x")
    import os
    stamp = time.time() - (relay.MEDIA_RETENTION_HOURS + 2) * 3600
    os.utime(old, (stamp, stamp))
    fresh = media_dir / "fresh.mp4"
    fresh.write_bytes(b"x")
    relay._media_retention()
    assert not old.exists() and fresh.exists()
