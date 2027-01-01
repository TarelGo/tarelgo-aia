# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — email-link: the email HITL transport + inbox watcher.

The transport trio for the free pack is complete: Telegram (telegram-link),
Discord (discord-approval) and now plain old email — the channel every
business already has and every phone already checks. Two jobs, nothing more:

  1. HITL transport. Pending human verdicts are announced by email (one
     compact mail per pending approval, subject carries the code) and
     resolved by REPLY — but a bare "approve 12" is NOT enough anymore:

     THE VERDICT IS BOUND TO A ONE-TIME CODE. When a new approval appears,
     the plugin generates a cryptographically random 8-character code
     (`secrets`, no ambiguous glyphs: no I/L/O/0/1), stores it in its
     fs-jailed state (approval id + code + TTL) and puts it into the
     subject AND the body of the request mail:

         Subject: [TarelGo] Approve 12 - code: A7K2QX7M

     A reply is honored only when ALL of this holds:
       - the sender is in `allowed_senders`;
       - the reply carries the code issued for THAT approval id;
       - the code is still inside its TTL and has never been used.
     A forged `From:` header can write "approve 12" all day — without the
     code the verdict is silently refused and the attempt is written to
     the security-audit journal (custom.email.verdict_rejected_no_code /
     _bad_code). The code is single-use: after a successful verdict it is
     invalidated; replaying the same mail is refused. Codes are never
     logged in full — the journal and the audit trail carry a masked hint
     (first two glyphs + asterisks). Silence never approves: unanswered
     approvals still expire as REJECT, exactly like every other transport.

  2. Inbox watcher. The poller reads unseen mail from the configured IMAP
     folder, journals every message into the fs jail (`inbox.jsonl`) and —
     when a rule in `watch_json` matches — fires a REAL reaction task
     through ctx.tasks_submit() with {{mail_from}} / {{mail_subject}} /
     {{mail_snippet}} / {{mail_date}} injected into the tree. An invoice
     arrives -> the pride reacts. No trigger configured -> the mail is
     only journaled and logged.

  3. Email authentication (MTA results only). The plugin READS the
     Authentication-Results header that the receiving MTA already wrote —
     it never runs its own SPF/DMARC/ARC checks. Any `spf=fail`,
     `dmarc=fail` or `arc=fail` in those headers blocks the message
     completely (no verdict, no watch trigger) and lands in the audit
     journal (custom.email.auth_fail). When the header is absent (some
     relays do not add it) the message is NOT blocked, but the journal
     row carries the `email_auth_headers_absent` mark so the gap is
     visible. Attachments and links are never fetched, opened or
     followed — the plugin parses plain text and headers only.

What this plugin is NOT: it does not send arbitrary mail from trees (that
is Pro smtp-mailer's `email_send`, with HTML, cc/bcc and attachments) and
it does not put inbox facts into run contexts (Pro `email_inbox_check`).
The hub's smtp channel stays the queued notification path. Free here means
transport + watching; writing and acting on mail is the Pro pack's job.

Transport: raw stdlib sockets (smtplib / imaplib) — no dependencies, no
ports opened, no webhook endpoints. Each poll cycle opens a fresh IMAP
connection and logs out (weak-VPS friendly: no stale sockets, no keepalive
threads). Passwords live in the Fernet-encrypted secrets namespace and are
scrubbed from every error string. Only senders in `allowed_senders` can
issue verdicts; every refused sender is logged with its address.
"""
import email as email_mod
import email.header
import html
import imaplib
import json
import os
import re
import secrets
import smtplib
import threading
import time
from email.mime.text import MIMEText
from pathlib import Path

from aia import crypto as _kcrypto

CTX = None

VERDICT_RE = re.compile(
    r"\b(approve|reject|ok|yes|no)\s*#?\s*(\d{1,9})\b", re.IGNORECASE)
# One-time code glyph class: no I/L/O/0/1 (never misread), 6-8 glyphs,
# at least one digit (separates codes from ordinary capitalized words).
CODE_RE = re.compile(r"\b(?=[A-HJ-KM-NP-Z2-9]*\d)[A-HJ-KM-NP-Z2-9]{6,8}\b")
# Authentication-Results mechs we honor (fail => block). Results written
# by the MTA are parsed verbatim; the plugin never runs SPF/DMARC itself.
AUTH_FAIL_RE = re.compile(
    r"\b(spf|dmarc|arc)\s*=\s*fail\b", re.IGNORECASE)
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 8
SNIPPET_CAP = 800          # journal excerpt per message
SNIPPET_INJECT_CAP = 4000  # {{mail_snippet}} cap inside trigger trees
JOURNAL_LINE_CAP = 2500
MAX_RULES = 20
MAX_BODY_BYTES = 512_000   # do not even parse monsters beyond half a MB
TEXT_CAP = 8000            # extracted plain-text cap per message
CODES_FILE = "approval_codes.json"
ANNOUNCE_CAP = 8           # request mails per cycle (spam guard)


# ------------------------------------------------------------- module state
_stop = threading.Event()
_thread = None


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset/broken secret == feature off
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    for k in ("smtp_password", "imap_password"):
        v = _secret(k)
        if v:
            out = out.replace(v, "***")
    return out[:400]


def _allowed_senders() -> set[str]:
    out = set()
    for part in (_cfg("allowed_senders").replace(" ", "")
                 .replace(";", ",").split(",")):
        if "@" in part:
            out.add(part.lower())
    return out


def _rules() -> list[dict]:
    raw = _secret("watch_json")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    rules = data.get("rules") if isinstance(data, dict) else data
    if not isinstance(rules, list):
        return []
    out = []
    for r in rules[:MAX_RULES]:
        if isinstance(r, dict):
            out.append(r)
    return out


# ------------------------------------------------------------- audit trail
def _mask(code: str) -> str:
    """Masked code hint for journals/logs: first two glyphs + asterisks.
    The full code never appears in any persisted line."""
    if not code:
        return ""
    return code[:2] + "*" * max(0, len(code) - 2)


def _audit(event: str, data: dict) -> None:
    """Write one refusal/block into the security-audit journal through the
    event bus. The event names must be declared in plugin.yaml `events`;
    a kernel older than API 2.0 simply skips the emit."""
    try:
        CTX.event_emit(event, data)
    except Exception as exc:  # noqa: BLE001 — audit must never raise
        CTX.log("warn", f"audit event {event} not delivered: "
                        f"{type(exc).__name__}")
    CTX.log("warn", f"security: {event} " +
            json.dumps({k: v for k, v in data.items()
                        if k not in ("code_hint",)}, ensure_ascii=False)[:300])


# ------------------------------------------------------- one-time verdict codes
def _code_ttl_h() -> int:
    try:
        return max(1, min(168, int(_cfg("code_ttl_hours") or 48)))
    except (TypeError, ValueError):
        return 48


def _codes_load() -> dict:
    """Read the fs-jailed code state: {approval_id: {code, created,
    expires, used, hint, mailed}}. Small file, re-read per cycle."""
    try:
        path = CTX.data_path(CODES_FILE)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read())
        return data.get("codes", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _codes_save(codes: dict) -> None:
    """Persist the code state with 0600 permissions (it holds live
    verdict codes — treat like a password file)."""
    path = CTX.data_path(CODES_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"codes": codes}, ensure_ascii=False))


def _gen_code() -> str:
    """Cryptographically random 8-glyph code from `secrets`, no ambiguous
    glyphs (I/L/O/0/1), guaranteed to carry at least one digit and at
    least four letters (so it is readable aloud and typable)."""
    for _ in range(20):
        code = "".join(secrets.choice(CODE_ALPHABET)
                       for _ in range(CODE_LEN))
        digits = sum(c.isdigit() for c in code)
        if 1 <= digits <= 6 and len(code) - digits >= 4:
            return code
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def _code_ensure(aid: int, now: float) -> dict:
    """Return the live code record for one approval id, creating (or
    re-issuing) it when missing/expired. Expired entries are re-issued
    fresh so a slow approver always has a working code while the approval
    itself is still pending."""
    codes = _codes_load()
    # garbage-collect stale entries (expired for more than a TTL, or used)
    ttl = _code_ttl_h() * 3600
    codes = {k: v for k, v in codes.items()
             if now - float(v.get("created") or 0) < ttl * 2}
    rec = codes.get(str(aid))
    if not rec or float(rec.get("expires") or 0) <= now:
        code = _gen_code()
        rec = {"code": code, "created": now, "expires": now + ttl,
               "used": False, "hint": _mask(code), "mailed": False}
        codes[str(aid)] = rec
        _codes_save(codes)
    return rec


def _code_check(aid: int, candidates: list[str], now: float) \
        -> tuple[bool, str, str]:
    """Validate reply candidates against the live code for one approval.
    Returns (ok, reason, hint). reason: no_code / expired / already_used /
    mismatch. Constant-time compares; the code is never returned."""
    codes = _codes_load()
    rec = codes.get(str(aid))
    if not rec:
        return False, "no_code", ""
    hint = str(rec.get("hint") or "")
    if not candidates:
        return False, "no_code", hint
    if float(rec.get("expires") or 0) <= now:
        return False, "expired", hint
    if rec.get("used"):
        return False, "already_used", hint
    expected = str(rec.get("code") or "")
    for cand in candidates:
        if _const_eq(cand, expected):
            return True, "", hint
    return False, "mismatch", hint


def _const_eq(a: str, b: str) -> bool:
    """Constant-time string equality (keeps timing side channels closed)."""
    if len(a) != len(b):
        return False
    result = 0
    for x, y in zip(a.encode(), b.encode()):
        result |= x ^ y
    return result == 0


def _code_mark_used(aid: int) -> None:
    """One-time semantics: after a successful verdict the code is dead.
    A replayed mail answers `already_used` and is refused + audited."""
    codes = _codes_load()
    rec = codes.get(str(aid))
    if rec:
        rec["used"] = True
        rec["used_at"] = time.time()
        rec.pop("code", None)     # the secret itself is destroyed
        _codes_save(codes)


def _code_mark_mailed(aid: int) -> None:
    codes = _codes_load()
    rec = codes.get(str(aid))
    if rec:
        rec["mailed"] = True
        _codes_save(codes)


def _find_code_candidates(text: str) -> list[str]:
    """Uppercased 6-8 glyph tokens that could be the verdict code."""
    return [m.upper() for m in CODE_RE.findall(str(text or ""))]


def _scrub_codes(text: str, candidates: list[str]) -> str:
    """Replace any code-shaped token with its masked form so the journal
    never carries a live (or replayed) verdict code in clear text."""
    out = str(text or "")
    for cand in set(candidates):
        out = out.replace(cand, _mask(cand))
        out = out.replace(cand.lower(), _mask(cand))
    return out


# ------------------------------------------------------------------ journal
def _journal(entry: dict) -> None:
    """Append one processed-mail record to the journal, encrypted at rest.

    Journal rows carry personal data (sender address, subject, body
    snippet), so every line is Fernet-encrypted with the kernel master key
    (data/master.key, 0600) and the file itself is created with 0600
    permissions. Legacy plaintext rows written before v0.9.6 stay readable
    in `email_tail`. Verdict codes are stored masked only (code_hint)."""
    path = Path(CTX.data_path("inbox.jsonl"))
    line = dict(entry)
    line["snippet"] = str(line.get("snippet") or "")[:SNIPPET_CAP]
    payload = json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP]
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(_kcrypto.encrypt(payload) + "\n")


# ------------------------------------------------------------------- mime
def _decode_header(value: str) -> str:
    try:
        parts = email.header.decode_header(str(value or ""))
        out = ""
        for text, enc in parts:
            out += text.decode(enc or "utf-8", errors="replace") \
                if isinstance(text, bytes) else str(text)
        return out
    except Exception:  # noqa: BLE001 — a broken header must not kill a poll
        return str(value or "")


def _extract_text(msg) -> str:
    """Plain text of one parsed email (first text/plain part wins; html
    parts are stripped naively — enough for verdict parsing). Attachments
    are NEVER decoded, saved or executed: non-text parts are skipped."""
    body, html_part = "", ""
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8",
                              errors="replace")
        if ctype == "text/plain" and not body:
            body = text
        elif ctype == "text/html" and not html_part:
            html_part = text
        if len(body) > TEXT_CAP or len(html_part) > TEXT_CAP:
            break
    text = body or html_part
    if "<" in text:
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = html.unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).replace("\r", "").strip()[:TEXT_CAP]


def _auth_results(msg) -> tuple[str, list[str]]:
    """Read the MTA's Authentication-Results verdict — never re-check
    SPF/DMARC locally. Returns (state, failed_mechs):
      state = "fail"   — at least one of spf/dmarc/arc = fail => block;
      state = "absent" — no Authentication-Results header => don't block,
                         mark the row email_auth_headers_absent;
      state = "pass"   — header present, no failing mech."""
    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return "absent", []
    failed: list[str] = []
    for h in headers:
        for m in AUTH_FAIL_RE.finditer(str(h)):
            mech = m.group(1).lower()
            if mech not in failed:
                failed.append(mech)
    return ("fail", failed) if failed else ("pass", [])


def _parse_message(raw: bytes) -> dict:
    msg = email_mod.message_from_bytes(raw[:MAX_BODY_BYTES])
    sender = (email_mod.utils.parseaddr(str(msg.get("From") or ""))[1]
              or "").lower()
    state, failed = _auth_results(msg)
    return {
        "from": sender[:120],
        "subject": _decode_header(msg.get("Subject"))[:200],
        "date": str(msg.get("Date") or "")[:60],
        "text": _extract_text(msg),
        "auth": state,
        "auth_failed": failed,
    }


# ------------------------------------------------------------------- smtp
def _smtp_send(subject: str, body: str) -> tuple[bool, str]:
    host = _cfg("smtp_host")
    to = _cfg("announce_to")
    if not host or not to:
        return False, "smtp_host / announce_to are not configured"
    frm = _cfg("from_email") or _cfg("smtp_user") or to
    msg = MIMEText(body[:8000], "plain", "utf-8")
    msg["Subject"] = subject[:200]
    msg["From"] = frm
    msg["To"] = to
    password = _secret("smtp_password")
    mode = (_cfg("smtp_mode") or "starttls").lower()
    try:
        port = int(_cfg("smtp_port") or 587)
    except ValueError:
        port = 587
    try:
        if mode == "ssl":
            con = smtplib.SMTP_SSL(host, port, timeout=12)
        else:
            con = smtplib.SMTP(host, port, timeout=12)
        try:
            if mode == "starttls":
                con.starttls()
            if mode == "plain":
                CTX.log("warn", "smtp_mode=plain sends credentials and mail "
                                "unencrypted — use only for localhost relays")
            if password:
                con.login(_cfg("smtp_user") or frm, password)
            con.sendmail(frm, [to], msg.as_string())
        finally:
            try:
                con.quit()
            except Exception:  # noqa: BLE001
                pass
        return True, ""
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------------- imap
def _imap_connect():
    host = _cfg("imap_host")
    if not host:
        return None, ""
    try:
        port = int(_cfg("imap_port") or 993)
    except ValueError:
        port = 993
    user = _cfg("imap_user") or _cfg("smtp_user") or _cfg("announce_to")
    password = _secret("imap_password") or _secret("smtp_password")
    mode = (_cfg("imap_mode") or "ssl").lower()
    try:
        if mode == "ssl":
            con = imaplib.IMAP4_SSL(host, port, timeout=12)
        else:
            con = imaplib.IMAP4(host, port, timeout=12)
            if mode == "starttls":
                con.starttls()
    except Exception as exc:  # noqa: BLE001
        return None, _scrub(f"IMAP connect failed: {type(exc).__name__}: {exc}")
    try:
        con.login(user, password)
    except Exception as exc:  # noqa: BLE001
        try:
            con.logout()
        except Exception:  # noqa: BLE001
            pass
        return None, _scrub(f"IMAP login failed: {type(exc).__name__}: {exc}")
    return con, ""


def _fetch_unseen(con) -> tuple[list[dict], str]:
    folder = _cfg("imap_folder") or "INBOX"
    try:
        con.select(folder)
    except Exception as exc:  # noqa: BLE001
        return [], _scrub(f"IMAP select failed: {type(exc).__name__}: {exc}")
    try:
        status, data = con.search(None, "UNSEEN")
        if status != "OK":
            return [], "IMAP search failed"
        ids = (data[0] or b"").split()
    except Exception as exc:  # noqa: BLE001
        return [], _scrub(f"IMAP search failed: {type(exc).__name__}: {exc}")
    out = []
    for mid in ids[-30:]:  # newest 30 per cycle, older mail waits a cycle
        try:
            status, parts = con.fetch(mid, "(RFC822)")
            if status != "OK" or not parts or not parts[0]:
                continue
            raw = parts[0][1] if isinstance(parts[0], tuple) else None
            if not raw:
                continue
            parsed = _parse_message(raw)
            con.store(mid, "+FLAGS", "\\Seen")  # read once, never re-looped
            out.append(parsed)
        except Exception as exc:  # noqa: BLE001 — one bad mail must not kill a poll
            out.append({"from": "", "subject": "", "date": "",
                        "auth": "absent", "auth_failed": [],
                        "text": f"(unparsable mail: "
                                f"{type(exc).__name__}: {_scrub(str(exc))})"})
    return out, ""


# ---------------------------------------------------------------- verdicts
def _find_verdict(text: str) -> tuple[int, bool] | None:
    m = VERDICT_RE.search(str(text or ""))
    if not m:
        return None
    word, num = m.group(1).lower(), int(m.group(2))
    approved = word in ("approve", "ok", "yes")
    return num, approved


def _refuse(entry: dict, m: dict, aid: int, reason: str,
            event: str, hint: str) -> None:
    """One silent refusal: no reply mail, no verdict — the message is
    journaled and the attempt lands in the security-audit journal."""
    label = {"no_code": "no code in reply",
             "expired": "code expired",
             "already_used": "code already used (replay refused)",
             "mismatch": "wrong code"}.get(reason, reason)
    entry["verdict"] = f"REFUSED #{aid}: {label}"
    entry["code_hint"] = hint or ""
    _audit(event, {"transport": "email", "approval_id": aid,
                   "from": m["from"], "reason": reason,
                   "code_hint": hint or ""})
    CTX.log("warn", f"verdict #{aid} refused ({label}) from "
                    f"email:{m['from']} — no code, wrong, expired or "
                    f"replayed")


def _apply_verdicts() -> int:
    """Poll IMAP once; apply verdicts from allowed senders; run watch rules.
    Returns the number of processed messages (0 when IMAP is not set)."""
    if not _cfg("imap_host"):
        return 0
    con, err = _imap_connect()
    if con is None:
        if err:
            CTX.log("warn", err)
        return 0
    try:
        messages, err = _fetch_unseen(con)
    finally:
        try:
            con.logout()
        except Exception:  # noqa: BLE001
            pass
    if err:
        CTX.log("warn", err)
        return 0

    allowed = _allowed_senders()
    rules = _rules()
    now = time.time()
    for m in messages:
        verdict_from = m["from"] if m["from"] in allowed else ""
        # code-shaped tokens of this message: used for the verdict check
        # AND for scrubbing the journal (codes never persist in the clear)
        cands = _find_code_candidates(m["subject"]) + \
            _find_code_candidates(m["text"])
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "from": m["from"],
            "subject": _scrub_codes(m["subject"], cands),
            "date": m["date"],
            "allowed": bool(verdict_from),
            "auth": m.get("auth", "absent"),
            "verdict": None,
            "trigger": None,
        }
        if m.get("auth") == "absent":
            entry["email_auth_headers_absent"] = True
        if not m["from"]:
            entry["snippet"] = _scrub_codes(m["text"], cands)[:200]
            _journal(entry)
            CTX.log("warn", f"mail with no From header skipped: "
                            f"{m['text'][:120]}")
            continue

        # MTA auth results: spf/dmarc/arc = fail blocks EVERYTHING
        # (no verdict, no watch trigger — a spoofed invoice must not be
        # able to fire reaction trees either).
        if m.get("auth") == "fail":
            failed = ", ".join(m.get("auth_failed") or ["auth"])
            entry["verdict"] = f"BLOCKED: mail auth fail ({failed})"
            _audit("custom.email.auth_fail",
                   {"transport": "email", "from": m["from"],
                    "failed": m.get("auth_failed") or [],
                    "subject": m["subject"][:120]})
            CTX.log("warn", f"mail from {m['from']} BLOCKED by MTA "
                            f"auth results: {failed} = fail")
            entry["snippet"] = _scrub_codes(m["text"], cands)[:SNIPPET_CAP]
            _journal(entry)
            continue

        if verdict_from:
            verdict = _find_verdict(m["subject"]) or _find_verdict(m["text"])
            if verdict:
                aid, approved = verdict
                ok_code, reason, hint = _code_check(aid, cands, now)
                if not ok_code:
                    event = ("custom.email.verdict_rejected_no_code"
                             if reason == "no_code"
                             else "custom.email.verdict_rejected_bad_code")
                    _refuse(entry, m, aid, reason, event, hint)
                    entry["snippet"] = _scrub_codes(m["text"], cands)[:SNIPPET_CAP]
                    _journal(entry)
                    continue  # silent refusal: triggers stay off too
                label = "APPROVE" if approved else "REJECT"
                entry["verdict"] = f"{label} #{aid}"
                entry["code_hint"] = hint
                try:
                    ok, detail = CTX.approval_resolve(
                        aid, approved, by=f"email:{m['from'][:60]}")
                    if ok:
                        _code_mark_used(aid)  # one-time: burn the code
                    CTX.log("info" if ok else "warn",
                            f"verdict #{aid} {label} by email:{m['from']}: "
                            f"{detail} (code {hint or 'verified'})")
                    if ok:
                        _smtp_send(f"#{aid} {label} -> {detail[:120]}",
                                   f"Verdict #{aid} {label} applied from your "
                                   f"reply (code verified, now invalidated)."
                                   f"\n\n{detail}")
                except Exception as exc:  # noqa: BLE001
                    CTX.log("error", f"verdict #{aid} failed: "
                                     f"{type(exc).__name__}: {exc}")
        if rules and not entry.get("verdict"):
            haystack_from = m["from"].lower()
            haystack_subj = m["subject"].lower()
            for rule in rules:
                ok_from = (not rule.get("from_contains")
                           or str(rule["from_contains"]).lower()
                           in haystack_from)
                ok_subj = (not rule.get("subject_contains")
                           or str(rule["subject_contains"]).lower()
                           in haystack_subj)
                if not (ok_from and ok_subj):
                    continue
                name = str(rule.get("name") or "rule")[:60]
                entry["trigger"] = name
                trig = rule.get("trigger") or {}
                if trig.get("tree") is not None:
                    tree = json.loads(json.dumps(trig["tree"]))
                    repl = {
                        "{{mail_from}}": m["from"],
                        "{{mail_subject}}": m["subject"][:300],
                        "{{mail_snippet}}": m["text"][:SNIPPET_INJECT_CAP],
                        "{{mail_date}}": m["date"],
                    }

                    def walk(node):
                        if isinstance(node, dict):
                            return {k: walk(v) for k, v in node.items()}
                        if isinstance(node, list):
                            return [walk(x) for x in node]
                        if isinstance(node, str):
                            for k, v in repl.items():
                                if k in node:
                                    node = node.replace(k, v)
                        return node

                    tree = walk(tree)
                    ok, detail = CTX.tasks_submit(
                        trig.get("agent_id"),
                        str(trig.get("task_name") or f"Mail rule '{name}'"),
                        tree)
                    if ok:
                        CTX.log("info", f"mail rule '{name}' ({m['from']}): "
                                        f"{detail}")
                    else:
                        entry["trigger"] = f"{name} refused: {detail[:120]}"
                        CTX.log("warn", f"mail rule '{name}' refused: "
                                        f"{_scrub(detail)}")
                else:
                    CTX.log("info", f"mail matched rule '{name}' "
                                    f"({m['from']}): {m['subject'][:80]}")
                break  # first matching rule wins
        entry["snippet"] = _scrub_codes(m["text"], cands)[:SNIPPET_CAP]
        _journal(entry)
    return len(messages)


# --------------------------------------------------------------- announcer
def _announce() -> None:
    """Announce pending approvals, one mail per NEW approval, with the
    one-time code in the subject AND the body. A forged From: can copy
    the format — it cannot copy the code, so a bare `approve 12` reply
    still refuses."""
    if (_cfg("announce_enabled") or "1").strip() not in ("1", "true", "yes"):
        return
    if not _cfg("smtp_host") or not _cfg("announce_to"):
        return
    rows = CTX.approvals_pending()
    if not rows:
        return
    now = time.time()
    sent = 0
    for ap in rows[:ANNOUNCE_CAP]:
        aid = ap["id"]
        rec = _code_ensure(aid, now)
        if rec.get("mailed") or rec.get("used"):
            continue  # already announced this TTL — no re-send spam
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:800]
        code = rec.get("code", "")
        subject = f"[TarelGo] Approve {aid} - code: {code}"
        body = (
            f"New approval #{aid} needs a human verdict.\n\n"
            f"  agent:  {ap.get('agent_name') or '?'}\n"
            f"  run:    #{ap.get('run_id')}\n"
            f"  task:   {prompt}\n"
            f"  expires: {ap.get('expires_at') or '-'}\n\n"
            f"One-time code: {code}\n\n"
            f"Reply FROM AN ALLOWED SENDER with the code in the body "
            f"(or subject):\n\n"
            f"  approve {aid} {code}\n"
            f"  reject {aid} {code}\n\n"
            f"The code is REQUIRED and ONE-TIME: a reply without it is "
            f"silently refused and recorded in the security audit. After a "
            f"successful verdict the code is invalidated. Treat this mail "
            f"like a password — forwarding it grants the verdict.\n\n"
            f"Silence never approves: unanswered approvals expire as "
            f"REJECT.\n"
            f"Sent by TarelGo AIA (email-link plugin).")
        ok, err = _smtp_send(subject, body)
        if ok:
            _code_mark_mailed(aid)
            sent += 1
            CTX.log("info", f"approval #{aid} mailed with one-time code "
                            f"({_mask(code)}) to {_cfg('announce_to')}")
        else:
            # codes persist; the mail retries on the next poll cycle
            CTX.log("warn", f"approval #{aid} announce failed: {err}")
    if sent:
        CTX.log("info", f"approval requests mailed: {sent} "
                        f"(pending total {len(rows)})")


# ------------------------------------------------------------------ poller
def _interval() -> int:
    try:
        return max(60, min(3600, int(_cfg("poll_interval_s") or 120)))
    except (TypeError, ValueError):
        return 120


def _loop() -> None:
    err_streak = 0
    while not _stop.is_set():
        try:
            _apply_verdicts()
            _announce()  # every cycle: new approvals get their code mail
            err_streak = 0
            _stop.wait(_interval())
        except Exception as exc:  # noqa: BLE001 — the poller never dies
            err_streak += 1
            CTX.log("error", f"poller cycle failed (streak {err_streak}): "
                             f"{type(exc).__name__}: {exc}")
            _stop.wait(min(10 + err_streak * 5, 120))


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread
    CTX = ctx
    _stop = threading.Event()
    _thread = threading.Thread(target=_loop, name="aia-plugin-email-link",
                               daemon=True)
    _thread.start()
    ctx.log("info", "email-link loaded — HITL transport (verdicts bound to "
                    "one-time codes) + inbox watcher, raw stdlib sockets, "
                    "no ports opened")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=3)
    ctx.log("info", "email-link unloaded — poller stopped")


# ------------------------------------------------------------------ actions
def action_email_approvals(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `email_approvals`: pending verdicts as text -> {email.*}.
    Codes are shown MASKED only — the real code travels by email."""
    if CTX is None:
        return False, "plugin context is not initialized"
    rows = CTX.approvals_pending()
    if not rows:
        text = "No pending approvals — the pride is resting quietly."
    else:
        lines = [f"Pending approvals: {len(rows)}"]
        for ap in rows[:10]:
            prompt = (ap.get("prompt") or "").replace("\n", " ")[:160]
            rec = _codes_load().get(str(ap["id"])) or {}
            code_state = ("code mailed" if rec.get("mailed")
                          else "code queued")
            if rec.get("used"):
                code_state = "code used"
            lines.append(f"  #{ap['id']} | {ap.get('agent_name') or '?'} | "
                         f"{prompt} (expires {ap.get('expires_at') or '-'}, "
                         f"{code_state})")
        text = "\n".join(lines)
    try:
        safe_rows = []
        for ap in rows:
            row = dict(ap)
            rec = _codes_load().get(str(ap["id"])) or {}
            row["code_issued"] = bool(rec.get("code")) or bool(rec.get("used"))
            row["code_hint"] = str(rec.get("hint") or "")
            row.pop("code", None)  # never leak the live code into trees
            safe_rows.append(row)
        run_ctx.setdefault("vars", {})["email"] = {"approvals": safe_rows,
                                                   "text": text}
    except Exception:  # noqa: BLE001
        pass
    return True, text


def action_email_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `email_tail`: recent inbox journal rows -> {email.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = []
    try:
        with open(Path(CTX.data_path("inbox.jsonl")), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                line = ln.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))  # legacy plaintext row
                    continue
                except ValueError:
                    pass
                plain = _kcrypto.decrypt(line)     # v0.9.6 encrypted row
                if not plain:
                    continue
                try:
                    rows.append(json.loads(plain))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    rows = rows[-n:]
    lines = [f"{r.get('ts')} [{r.get('from') or '?'}] "
             f"{str(r.get('subject') or '')[:60]}"
             + (f" -> {r.get('verdict')}" if r.get("verdict") else "")
             + (f" (trigger: {r.get('trigger')})" if r.get("trigger") else "")
             for r in rows]
    text = "\n".join(lines) or "no watched mail yet"
    try:
        run_ctx.setdefault("vars", {})["email"] = dict(
            run_ctx.setdefault("vars", {}).get("email") or {},
            events=rows, text=text)
    except Exception:  # noqa: BLE001
        pass
    return True, text
