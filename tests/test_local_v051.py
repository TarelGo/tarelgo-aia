"""TarelGo AIA v0.5.1 — Wave B unit suite: the watch/read wave.

Fronts, one suite:

  - email-link v1.0 — the email HITL transport + inbox watcher: pending
    verdicts announced by mail (digest per batch), resolved by REPLY from
    an allowlisted sender (approve / reject / ok / no, subject line
    counts), confirmation mail back, verdicts attributed email:<sender>;
    allowlist enforcement; watch rules (from_contains / subject_contains)
    firing REAL kernel tasks with {{mail_*}} placeholders injected; the
    no-From corner case; HTML-body verdict parsing; inbox journal +
    email_tail / email_approvals readback. SMTP+IMAP run against fake
    transports (the smtplib/imaplib monkeypatch pattern established in
    the v0.5.0 suite).
  - rss-reader v1.0 — RSS 2.0 + Atom parses against a live stub server;
    the poller triggers a REAL task per new item with {{item_*}}
    placeholders injected; the shared seen-store semantics (one item, one
    report — poller or tree, whoever polls first); rss_poll fresh_only
    both ways; per-feed hourly cap degrading to journal-only; rss_tail.
  - page-watch v1.0 — baseline -> unchanged -> CHANGED -> re-baseline
    flow against a live stub server; the change trigger fires exactly
    once with {{page_url}} / {{page_text}} injected; page_check marks the
    hash and never fires triggers; a moved url re-baselines; page_tail.

Run:  python3 tests/test_local_v051.py     (expect ALL GREEN)
"""
import email as email_mod
import email.message
import http.server
import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def wait_for(fn, timeout=8.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


# ------------------------------------------------------------ stub server
class StubWeb(http.server.BaseHTTPRequestHandler):
    """One tiny web: class-level routes {path: {"status": int, "body": bytes}}."""
    routes: dict = {}
    hits: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        StubWeb.hits.append(path)
        route = StubWeb.routes.get(path)
        if not route:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = route.get("body") or b""
        self.send_response(int(route.get("status") or 200))
        self.send_header("Content-Type",
                         route.get("ctype") or "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


_web_srv = _start(StubWeb)
WEB_PORT = _web_srv.server_address[1]
WEB = f"http://127.0.0.1:{WEB_PORT}"

RSS_XML_2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Stub Feed</title>
<item><title>First release</title>
  <link>https://example.com/posts/1</link>
  <guid>item-1</guid>
  <pubDate>Fri, 11 Dec 2026 09:00:00 +0000</pubDate>
  <description><![CDATA[Shipped <b>the core</b> update &amp; docs]]></description>
</item>
<item><title>Second release</title>
  <link>https://example.com/posts/2</link>
  <guid>item-2</guid>
  <description>Plain summary text</description>
</item>
</channel></rss>"""

RSS_XML_3 = RSS_XML_2.replace(b"</channel>", b"""
<item><title>Third release</title>
  <link>https://example.com/posts/3</link>
  <guid>item-3</guid>
  <description>The third one arrives</description>
</item>
</channel>""")

RSS_XML_4 = RSS_XML_3.replace(b"</channel>", b"""
<item><title>Fourth release</title>
  <link>https://example.com/posts/4</link>
  <guid>item-4</guid>
  <description>The fourth one arrives</description>
</item>
</channel>""")

ATOM_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Stub</title>
  <entry><title>Atom entry one</title>
    <link rel="alternate" href="https://example.org/a/1"/>
    <id>urn:a:1</id>
    <updated>2026-12-11T10:00:00Z</updated>
    <summary>Atom summary one</summary></entry>
  <entry><title>Atom entry two</title>
    <link href="https://example.org/a/2"/>
    <id>urn:a:2</id>
    <updated>2026-12-11T11:00:00Z</updated>
    <summary>Atom summary two</summary></entry>
</feed>"""

PAGE_HTML_V1 = b"""<html><head><title>Pricing Plans</title>
<style>body { margin: 0 }</style></head>
<body><h1>Plans</h1><p>Basic $9, Pro $29.</p>
<script>alert("noise")</script><p>Contact: hello@example.com</p></body></html>"""

PAGE_HTML_V2 = PAGE_HTML_V1.replace(b"Pro $29", b"Pro $49")

PAGE_HTML_V3 = b"""<html><head><title>Moved Page</title></head>
<body><p>Totally different content now lives here.</p></body></html>"""

StubWeb.routes = {
    "/feed.xml":  {"body": RSS_XML_2, "ctype": "application/rss+xml"},
    "/feed2.xml": {"body": RSS_XML_2, "ctype": "application/rss+xml"},
    "/atom.xml":  {"body": ATOM_XML,  "ctype": "application/atom+xml"},
    "/page.html": {"body": PAGE_HTML_V1, "ctype": "text/html"},
    "/page2.html": {"body": PAGE_HTML_V1, "ctype": "text/html"},
    "/page3.html": {"body": PAGE_HTML_V3, "ctype": "text/html"},
}

# ---- kernel env (pinned BEFORE the kernel imports) ----
os_env_needed = pathlib.Path("/tmp/aia-v051-unit")
os.environ["AIA_DATA_DIR"] = "/tmp/aia-v051-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-b"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
shutil.rmtree("/tmp/aia-v051-unit", ignore_errors=True)
os_env_needed.mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

# ------------------------------------------------------------- boot kernel
print("v0.5.1 Wave B — unit suite")

from aia import config, db, crypto  # noqa: E402
from aia.engine import actions  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.plugins.context import PluginContext  # noqa: E402

check("config: VERSION is 0.5.1", config.VERSION == "0.5.1", config.VERSION)

print("discovery & load")
manager.startup()
discovered = manager.discover()
check("discover: 16 bundled manifests found", len(discovered) == 16,
      ", ".join(sorted(r["name"] for r in discovered)))
WAVE_B = ["email-link", "rss-reader", "page-watch"]
for name in WAVE_B:
    ok, msg = manager.enable(name)
    check(f"enable: {name}", ok, msg)
check("registry: email actions dispatched",
      all(a in actions.DISPATCH for a in ("email_approvals", "email_tail")), "")
check("registry: rss actions dispatched",
      all(a in actions.DISPATCH for a in ("rss_poll", "rss_tail")), "")
check("registry: page actions dispatched",
      all(a in actions.DISPATCH for a in ("page_check", "page_tail")), "")

EMAIL = manager._loaded["email-link"].module
RSSR = manager._loaded["rss-reader"].module
PW = manager._loaded["page-watch"].module

db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) "
      "VALUES(?,?,?,?,?)",
      ["Wave-B-Aiki", "aiki", "active", 200, "v0.5.1 unit agent"])
AGENT = db.one("SELECT id FROM agents WHERE name='Wave-B-Aiki'")["id"]


# -------------------------------------------------- email-link fake transports
class FakeSMTP:
    sent: list = []          # (from_addr, to_addrs, msg_string)
    logins: list = []

    def __init__(self, host, port=0, timeout=None):
        self.host, self.port = host, port

    def starttls(self, context=None):
        self.tls = True

    def login(self, u, p):
        self.creds = (u, p)
        FakeSMTP.logins.append((u, p))

    def sendmail(self, frm, to, msg):
        FakeSMTP.sent.append((frm, to, msg))

    def quit(self):
        pass


class FakeIMAP4_SSL:
    mailbox: list = []       # raw RFC822 bytes; id = index + 1
    seen: set = set()
    selected: list = []
    logins: list = []

    def __init__(self, host, port=993, timeout=None):
        self.host, self.port = host, port

    def login(self, u, p):
        FakeIMAP4_SSL.logins.append((u, p))

    def select(self, folder):
        FakeIMAP4_SSL.selected.append(folder)
        return "OK", [b"1"]

    def search(self, charset, *crit):
        ids = [str(i + 1).encode() for i in range(len(FakeIMAP4_SSL.mailbox))
               if (i + 1) not in FakeIMAP4_SSL.seen]
        return "OK", [b" ".join(ids)]

    def fetch(self, mid, spec):
        raw = FakeIMAP4_SSL.mailbox[int(mid) - 1]
        return "OK", [(f"{mid} (RFC822 {len(raw)}".encode(), raw), b")"]

    def store(self, mid, flags, value):
        FakeIMAP4_SSL.seen.add(int(mid))

    def logout(self):
        pass


EMAIL.smtplib.SMTP = FakeSMTP
EMAIL.smtplib.SMTP_SSL = FakeSMTP
EMAIL.imaplib.IMAP4_SSL = FakeIMAP4_SSL


def make_mail(frm="", subject="", body="", html_body=""):
    m = email_mod.message.EmailMessage()
    if frm:
        m["From"] = frm
    m["Subject"] = subject
    m["Date"] = "Fri, 11 Dec 2026 10:00:00 +0000"
    if html_body and body:
        m.set_content(body)
        m.add_alternative(html_body, subtype="html")
    elif html_body:
        m.set_content(html_body, subtype="html")
    else:
        m.set_content(body or "(empty)")
    return m.as_bytes()


def set_mailbox(*mails):
    """Fresh inbox: replace the mailbox AND clear the seen set (ids are
    positional — a new inbox means new ids)."""
    FakeIMAP4_SSL.mailbox = list(mails)
    FakeIMAP4_SSL.seen = set()


def mail_subject(msg_string: str) -> str:
    return str(email_mod.message_from_string(msg_string).get("Subject") or "")


def mail_body(msg_string: str) -> str:
    """Decoded text body (MIMEText with utf-8 charset travels base64)."""
    m = email_mod.message_from_string(msg_string)
    payload = m.get_payload(decode=True) or b""
    return payload.decode(m.get_content_charset() or "utf-8",
                          errors="replace")


# ------------------------------------------------------------- email-link
print("email-link: config + announce digest")
manager.set_config_values("email-link", {
    "smtp_host": "smtp.example.com", "smtp_port": "587",
    "smtp_mode": "starttls", "smtp_user": "bot@example.com",
    "from_email": "bot@example.com", "announce_to": "admin@example.com",
    "imap_host": "imap.example.com", "imap_user": "reader@example.com",
    "imap_folder": "INBOX", "allowed_senders": "boss@example.com",
})
manager.set_secret("email-link", "smtp_password", "super-secret-pw")
manager.set_secret("email-link", "imap_password", "imap-secret-pw")
check("email: poll interval default 120s", EMAIL._interval() == 120, "")
check("email: allowlist parsed",
      EMAIL._allowed_senders() == {"boss@example.com"},
      str(EMAIL._allowed_senders()))

ok, msg = PluginContext("el-unit", {"tasks": True, "approvals": True}) \
    .tasks_submit(AGENT, "el hitl chain 1",
                  {"op": "THEN", "items": [
                      {"act": "wait_approval",
                       "params": {"prompt": "Publish the digest?",
                                  "timeout_hours": 24}},
                      {"act": "notify_admin",
                       "params": {"message": "approved branch executed"}},
                  ]})
check("email: HITL chain submitted", ok, msg[:80])
hitl1 = int(msg.split("#")[1].split()[0])
wait_for(lambda: db.one("SELECT id FROM runs WHERE task_id=? "
                        "AND status='waiting'", [hitl1]))
pending1 = wait_for(lambda: PluginContext("el-unit",
                                          {"approvals": True})
                    .approvals_pending())
check("email: approval row pending", bool(pending1), "")
apid = pending1[0]["id"]

EMAIL._announce()
ann = wait_for(lambda: FakeSMTP.sent, timeout=4)
check("email: announce mailed", bool(ann),
      str(len(FakeSMTP.sent)))
frm, to, msg_str = FakeSMTP.sent[-1]
# v1.3.1-security1: one mail per NEW approval, the one-time code in the
# subject AND the body — a bare `approve 12` reply no longer resolves.
code1 = ""
m_code = re.search(r"code:\s*([A-Z0-9]{6,8})", mail_subject(msg_str))
if m_code:
    code1 = m_code.group(1)
check("email: announce From/To/subject correct",
      frm == "bot@example.com" and to == ["admin@example.com"]
      and mail_subject(msg_str) == f"[TarelGo] Approve {apid} - code: {code1}"
      and bool(code1),
      f"{frm} -> {to}: {mail_subject(msg_str)}")
check("email: announce carries the reply instruction + code",
      f"approve {apid}" in mail_body(msg_str)
      and "One-time code:" in mail_body(msg_str)
      and "Silence never approves" in mail_body(msg_str),
      mail_body(msg_str)[:160])
check("email: password never travels",
      "super-secret-pw" not in msg_str and "imap-secret-pw" not in msg_str, "")

def tail_rows():
    rctx = {"vars": {}}
    EMAIL.action_email_tail({"n": 50}, rctx)
    return (rctx.get("vars") or {}).get("email", {}).get("events") or []


print("email-link: verdict by reply")
set_mailbox(make_mail("Boss <BOSS@example.com>",
                      "Re: AIA pending approvals",
                      f"approve {apid} {code1}\nthanks"))
n = EMAIL._apply_verdicts()
check("email: one message processed", n == 1, str(n))
resumed = wait_for(lambda: db.one("SELECT status FROM runs WHERE task_id=? "
                                  "AND status='ok'", [hitl1]))
check("email: approve-by-reply resumes the run to ok", bool(resumed), "")
conf = wait_for(lambda: len(FakeSMTP.sent) >= 2)
check("email: confirmation mail sent",
      bool(conf) and f"#{apid} APPROVE" in mail_subject(FakeSMTP.sent[-1][2]),
      mail_subject(FakeSMTP.sent[-1][2])[:90])
check("email: imap login used the imap user + password",
      ("reader@example.com", "imap-secret-pw") in FakeIMAP4_SSL.logins, "")
jrow = wait_for(lambda: [r for r in tail_rows() if r.get("verdict")])
check("email: journal records the verdict",
      bool(jrow) and jrow[0].get("verdict") == f"APPROVE #{apid}"
      and jrow[0].get("allowed") is True,
      json.dumps(jrow[:1])[:120])
check("email: seen flag set before acting (no re-loop)",
      len(FakeIMAP4_SSL.seen & {1}) == 1, str(FakeIMAP4_SSL.seen))

print("email-link: allowlist enforcement")
ok, msg = PluginContext("el-unit", {"tasks": True, "approvals": True}) \
    .tasks_submit(AGENT, "el hitl chain 2",
                  {"op": "THEN", "items": [
                      {"act": "wait_approval",
                       "params": {"prompt": "Delete the old bucket?",
                                  "timeout_hours": 24}},
                      {"act": "notify_admin",
                       "params": {"message": "never executed"}},
                  ]})
hitl2 = int(msg.split("#")[1].split()[0])
wait_for(lambda: db.one("SELECT id FROM runs WHERE task_id=? "
                        "AND status='waiting'", [hitl2]))
pending2 = wait_for(lambda: [a for a in PluginContext(
    "el-unit", {"approvals": True}).approvals_pending()
    if a["id"] != apid])
apid2 = pending2[0]["id"]
# the second approval gets its own one-time code mail (one mail per NEW
# approval since v1.3.1-security1)
EMAIL._announce()
before = len(FakeSMTP.sent)
code2 = ""
code2_mail = ""
for _frm, _to, _msg in reversed(FakeSMTP.sent):
    m2 = re.search(r"code:\s*([A-Z0-9]{6,8})", mail_subject(_msg))
    if m2 and f"Approve {apid2} -" in mail_subject(_msg):
        code2 = m2.group(1)
        code2_mail = _msg
        break
check("email: second approval announces its own code", bool(code2),
      mail_subject(code2_mail)[:90])
set_mailbox(make_mail("intruder@example.com",
                      "urgent", f"reject {apid2}"))
n = EMAIL._apply_verdicts()
rows = tail_rows()
mine = [r for r in rows if r.get("subject") == "urgent"]
check("email: outsider mail processed but NOT honored",
      n == 1 and mine and mine[0].get("allowed") is False
      and not mine[0].get("verdict"),
      json.dumps(mine[:1])[:120])
still = [a for a in PluginContext("el-unit",
                                  {"approvals": True}).approvals_pending()
         if a["id"] == apid2]
check("email: outsider verdict did not resolve the approval",
      bool(still), "")
check("email: outsider mail produced no confirmation",
      len(FakeSMTP.sent) == before, f"{before} -> {len(FakeSMTP.sent)}")

print("email-link: subject-line verdict")
set_mailbox(make_mail("boss@example.com", f"OK {apid2}", f"code: {code2}"))
n = EMAIL._apply_verdicts()
resumed2 = wait_for(lambda: db.one("SELECT status FROM runs WHERE task_id=? "
                                   "AND status='ok'", [hitl2]))
check("email: subject-line ok verdict resolves", bool(resumed2) and n == 1, "")

print("email-link: watch rules -> REAL tasks")
manager.set_secret("email-link", "watch_json", json.dumps({"rules": [
    {"name": "invoices", "from_contains": "billing@",
     "trigger": {"agent_id": AGENT, "task_name": "Invoice arrived",
                 "tree": {"act": "notify_admin",
                          "params": {"message": "invoice {{mail_subject}} "
                                              "from {{mail_from}}"}}}},
]}))
set_mailbox(make_mail("billing@vendor.com", "Invoice #42",
                      "attached, pay in 14 days"))
n = EMAIL._apply_verdicts()
task = wait_for(lambda: db.one("SELECT id, tree FROM tasks WHERE name="
                               "'Invoice arrived' ORDER BY id DESC LIMIT 1"))
check("email: watch rule fired a REAL task", bool(task) and n == 1, "")
tree_str = task["tree"] if task else ""
check("email: placeholders injected into the trigger tree",
      "Invoice #42" in tree_str and "billing@vendor.com" in tree_str
      and "{{" not in tree_str, tree_str[:120])

set_mailbox(make_mail("random@example.com", "lunch?", "hi"))
n = EMAIL._apply_verdicts()
tasks_after = db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                     "'Invoice arrived'")["c"]
rows = tail_rows()
mine = [r for r in rows if r.get("subject") == "lunch?"]
check("email: non-matching mail stays journal-only",
      n == 1 and mine and not mine[0].get("trigger")
      and int(tasks_after) == 1, json.dumps(mine[:1])[:120])

set_mailbox(b"Subject: headless\r\n\r\nbody without headers")
n = EMAIL._apply_verdicts()
rows = tail_rows()
check("email: mail with no From tolerated + journaled",
      n == 1 and rows and rows[-1].get("from") == "", str(rows[-1])[:100])

rctx = {"vars": {}}
ok, msg = EMAIL.action_email_approvals({}, rctx)
check("email: email_approvals action returns the pending text",
      ok and "resting quietly" in msg, msg[:70])
rctx = {"vars": {}}
ok, msg = EMAIL.action_email_tail({"n": 5}, rctx)
ev = (rctx.get("vars") or {}).get("email", {}).get("events") or []
check("email: email_tail returns journal rows", ok and len(ev) >= 4,
      f"{len(ev)} rows")
parsed = EMAIL._parse_message(make_mail(
    "boss@example.com", "x", "",
    html_body="<b>urgent</b> <script>noise()</script> thing"))
check("email: html-only body stripped for verdict parsing",
      "urgent" in parsed["text"] and "noise()" not in parsed["text"],
      parsed["text"][:80])
parsed = EMAIL._parse_message(make_mail(
    "boss@example.com", "x", "plain wins",
    html_body="<p>tagged &amp; clean</p>"))
check("email: multipart prefers the plain part",
      parsed["text"] == "plain wins", parsed["text"][:60])

# ------------------------------------------------------------- rss-reader
print("rss-reader: poller triggers + seen-store")
manager.set_secret("rss-reader", "feeds_json", json.dumps({
    "tst": {"url": WEB + "/feed.xml",
            "trigger": {"agent_id": AGENT, "task_name": "News digest",
                        "tree": {"act": "notify_admin",
                                 "params": {"message": "{{item_title}} "
                                                    "{{item_link}}"}}}},
    "cap": {"url": WEB + "/feed2.xml", "max_per_hour": 1,
            "trigger": {"agent_id": AGENT, "task_name": "Capped feed",
                        "tree": {"act": "notify_admin",
                                 "params": {"message": "{{item_title}}"}}}},
}))
feeds = RSSR._feeds()
check("rss: feeds_json parsed (2 feeds)", len(feeds) == 2, str(list(feeds)))
tasks_before = db.one("SELECT COUNT(*) AS c FROM tasks")["c"]
RSSR._poll_feed("tst", feeds["tst"])
task = wait_for(lambda: db.one("SELECT id, tree FROM tasks WHERE name="
                               "'News digest' LIMIT 1"))
check("rss: first new item fired the trigger task", bool(task), "")
tree_str = task["tree"] if task else ""
check("rss: placeholders injected (title + link)",
      "First release" in tree_str
      and "https://example.com/posts/1" in tree_str
      and "{{" not in tree_str, tree_str[:120])
check("rss: html stripped out of summaries",
      "the core update & docs" in json.dumps(RSSR._parse_feed(RSS_XML_2)),
      "")
check("rss: seen marked after the poll",
      RSSR._seen_before("tst", "item-1") and RSSR._seen_before("tst",
                                                               "item-2"), "")
n_tasks = db.one("SELECT COUNT(*) AS c FROM tasks")["c"]
RSSR._poll_feed("tst", feeds["tst"])
check("rss: second poll of the same feed -> no new tasks",
      int(db.one("SELECT COUNT(*) AS c FROM tasks")["c"]) == int(n_tasks), "")

rctx = {"vars": {}}
ok, msg = RSSR.action_rss_poll({"feed": "tst"}, rctx)
check("rss: rss_poll after the poller -> 0 new (one report rule)",
      ok and "0 new item(s)" in msg, msg[:80])

StubWeb.routes["/feed.xml"]["body"] = RSS_XML_3
rctx = {"vars": {}}
ok, msg = RSSR.action_rss_poll({"feed": "tst"}, rctx)
items = (rctx.get("vars") or {}).get("rss", {}).get("items") or []
check("rss: rss_poll reports the fresh item", ok and len(items) == 1
      and items[0]["title"] == "Third release", msg[:80])
RSSR._poll_feed("tst", feeds["tst"])
check("rss: item consumed by the tree is not re-triggered by the poller",
      int(db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                 "'News digest'")["c"]) == 2, "")  # 2 feed items = 2 tasks

StubWeb.routes["/feed.xml"]["body"] = RSS_XML_4
rctx = {"vars": {}}
ok, msg = RSSR.action_rss_poll({"feed": "tst", "fresh_only": 0, "n": 10}, rctx)
items = (rctx.get("vars") or {}).get("rss", {}).get("items") or []
check("rss: fresh_only:false reads the latest without marking",
      ok and len(items) == 4
      and not RSSR._seen_before("tst", "item-4"), msg[:60])
rctx = {"vars": {}}
ok, msg = RSSR.action_rss_poll({"feed": "tst"}, rctx)
check("rss: fresh_only:true still sees item-4 and marks it",
      ok and "1 new item(s)" in msg
      and RSSR._seen_before("tst", "item-4"), msg[:60])

parsed = RSSR._parse_feed(ATOM_XML)
check("rss: Atom parsed (2 entries, href links)",
      len(parsed) == 2 and parsed[0]["link"] == "https://example.org/a/1"
      and parsed[0]["id"] == "urn:a:1",
      json.dumps(parsed)[:120])

RSSR._poll_feed("cap", feeds["cap"])
cap_tasks = db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                   "'Capped feed'")["c"]
cap_rows = [r for r in RSSR._journal_rows(20) if r.get("feed") == "cap"] \
    if hasattr(RSSR, "_journal_rows") else []


def rss_journal(n=20):
    rctx = {"vars": {}}
    RSSR.action_rss_tail({"n": n}, rctx)
    return (rctx.get("vars") or {}).get("rss", {}).get("events") or []


cap_rows = [r for r in rss_journal(30) if r.get("feed") == "cap"]
check("rss: hourly cap 1 -> exactly one trigger task",
      int(cap_tasks) == 1, str(cap_tasks))
check("rss: capped second item journal-only (never lost)",
      len(cap_rows) == 2 and cap_rows[0].get("triggered") is True
      and cap_rows[1].get("triggered") is False,
      json.dumps(cap_rows)[:160])
rctx = {"vars": {}}
ok, msg = RSSR.action_rss_tail({"n": 5}, rctx)
check("rss: rss_tail returns journal rows", ok and "cap" in msg, msg[:80])

# ------------------------------------------------------------- page-watch
print("page-watch: baseline -> changed -> re-baseline")
manager.set_secret("page-watch", "pages_json", json.dumps({
    "docs": {"url": WEB + "/page.html", "interval_min": 5},
    "price": {"url": WEB + "/page2.html", "interval_min": 5,
              "trigger": {"agent_id": AGENT, "task_name": "Pricing changed",
                          "tree": {"act": "notify_admin",
                                   "params": {"message": "{{page_url}} "
                                                      "{{page_title}} "
                                                      "{{page_text}}"}}}},
}))
pages = PW._pages()
check("pw: pages_json parsed (2 pages)", len(pages) == 2,
      str(list(pages)))


def pw_journal(n=30):
    rctx = {"vars": {}}
    PW.action_page_tail({"n": n}, rctx)
    return (rctx.get("vars") or {}).get("page", {}).get("events") or []


j0 = len(pw_journal(50))
PW._poll_page("docs", pages["docs"])
rows = pw_journal(50)
check("pw: first check records a baseline, no alert",
      len(rows) == j0 + 1 and rows[-1].get("event") == "baseline", "")
check("pw: baseline captured the title, script/style skipped",
      rows[-1].get("title") == "Pricing Plans"
      and "noise" not in rows[-1].get("excerpt", "")
      and "margin" not in rows[-1].get("excerpt", ""),
      str(rows[-1])[:140])
j1 = len(pw_journal(50))
PW._poll_page("docs", pages["docs"])
check("pw: unchanged page -> silent", len(pw_journal(50)) == j1, "")

StubWeb.routes["/page.html"]["body"] = PAGE_HTML_V2
PW._poll_page("docs", pages["docs"])
rows = pw_journal(50)
check("pw: content change -> 'changed' journaled",
      rows[-1].get("event") == "changed"
      and "Pro $49" in rows[-1].get("excerpt", ""),
      str(rows[-1])[:140])

PW._poll_page("price", pages["price"])
PW._poll_page("price", pages["price"])  # baseline + still silent
StubWeb.routes["/page2.html"]["body"] = PAGE_HTML_V2
PW._poll_page("price", pages["price"])
task = wait_for(lambda: db.one("SELECT id, tree FROM tasks WHERE name="
                               "'Pricing changed' LIMIT 1"))
check("pw: change trigger fired a REAL task", bool(task), "")
tree_str = task["tree"] if task else ""
check("pw: trigger tree carries url/title/text",
      "/page2.html" in tree_str and "Pricing Plans" in tree_str
      and "Pro $49" in tree_str and "{{" not in tree_str,
      tree_str[:140])
check("pw: trigger fired exactly once",
      int(db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                 "'Pricing changed'")["c"]) == 1, "")

StubWeb.routes["/page2.html"]["body"] = PAGE_HTML_V3
rctx = {"vars": {}}
ok, msg = PW.action_page_check({"page": "price"}, rctx)
check("pw: page_check sees the change (manual check)",
      ok and "CHANGED" in msg, msg[:100])
pw_before = db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                   "'Pricing changed'")["c"]
PW._poll_page("price", pages["price"])
check("pw: page_check marks the hash — the poller stays silent",
      int(db.one("SELECT COUNT(*) AS c FROM tasks WHERE name="
                 "'Pricing changed'")["c"]) == int(pw_before), "")

manager.set_secret("page-watch", "pages_json", json.dumps({
    "docs": {"url": WEB + "/page3.html", "interval_min": 5},
    "price": pages["price"],
}))
pages = PW._pages()
PW._poll_page("docs", pages["docs"])
rows = pw_journal(50)
check("pw: moved url re-baselines instead of faking a diff",
      rows[-1].get("event") == "url-changed",
      str(rows[-1])[:120])
rctx = {"vars": {}}
ok, msg = PW.action_page_check({"page": "nope", "url": WEB + "/page.html"},
                               rctx)
res = (rctx.get("vars") or {}).get("page") or {}
check("pw: page_check accepts a raw url too", ok and res.get("first") is True,
      msg[:80])
rctx = {"vars": {}}
ok, msg = PW.action_page_tail({"n": 5}, rctx)
check("pw: page_tail returns journal rows", ok and "docs" in msg, msg[:80])
check("pw: unreachable page is an honest error, not a fake diff",
      not PW._check_page("gone", WEB + "/missing-page")["ok"], "")

# ---------------------------------------------------------------- wrap-up
print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.5.1 Wave B suite passed")
