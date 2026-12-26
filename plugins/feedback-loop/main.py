# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — feedback-loop: the "published -> what came back" loop.

Two levels in one plugin, both read-only toward the world:

LEVEL 1 — trackable links (own redirector, no new open ports):
    utm_make     tag a URL with UTM params (exactly once) and register a
                 short link {public_base_url}/r/<slug>. The redirector is a
                 tiny HTTP server bound to 127.0.0.1 (default port 8792);
                 the admin's nginx fronts it (location /r/). Per-slug
                 hourly quota, optional HMAC on links (link_hmac_secret).
                 Stores {feedback.link} / {feedback.slug}.
    click_stats  aggregates clicks.jsonl (total, per slug, per day, last
                 clicks) into {feedback.clicks_text} / {feedback.clicks}.
    GET /r/<slug>  302 to the target | 404 unknown slug | 403 bad HMAC |
                 429 over quota. Every refusal is audited; clicks store a
                 MASKED ip (first two octets / first three hextets) — the
                 journal is useful, not creepy.

LEVEL 2 — platform stats (official APIs, read-only, admin-configured ids):
    platform_stats   per source (Mastodon favourites/reblogs/replies, Dev.to
                     page views/reactions/comments, Discord reactions,
                     Telegram channel member count) from `sources_json` +
                     this plugin's config only. A source without its token
                     is skipped ("not_configured"); a failing source is
                     marked "error" + custom.feedback.source_failed — the
                     digest degrades, Patrol never falls (diagnostics-station
                     pattern).
    feedback_digest  one glue report: UTM clicks since the previous digest +
                     latest platform metrics + per-source health, into
                     {feedback.text} (markdown) for NEURO and the Chief.
                     Designed for Patrol: schedule a daily task whose tree
                     ends in feedback_digest -> telegram_send.

Docking with broadcast/publishers: pass the per-platform task refs from
{broadcast.refs} (or any "platform:detail" strings) as the digest `refs` —
they become the report's sections. Refs are DATA; the plugin never calls
publishers itself (composition in trees).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_NAME = "feedback-loop"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

STATE_SLUGS = "slugs.jsonl"
STATE_CLICKS = "clicks.jsonl"
STATE_STATS = "stats.jsonl"
STATE_DIGESTS = "digests.jsonl"
STATE_LAST_DIGEST = "last_digest.txt"
SLUG_RE = r"^[a-z0-9][a-z0-9-]{2,47}$"
MAX_SLUGS = 500
LINE_CAP = 4000

CTX = None
_server = None


# ----------------------------------------------------------------- helpers
def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        value = CTX.config(key)
    except Exception:
        value = None
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip()


def _secret(key: str) -> str:
    if CTX is None:
        return ""
    try:
        return (CTX.secret(key) or "").strip()
    except Exception:
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    for key in ("mastodon_token", "devto_api_key", "discord_bot_token",
                "telegram_bot_token", "link_hmac_secret"):
        token = _secret(key)
        if token:
            out = out.replace(token, "***")
    return out[:400]


def _audit(event: str, data: dict) -> None:
    try:
        CTX.event_emit(event, data)
    except Exception:
        pass
    try:
        CTX.log("warn", f"security: {event} "
                        f"{json.dumps(data, ensure_ascii=False)[:200]}")
    except Exception:
        pass


def _store(run_ctx: dict, values: dict) -> None:
    try:
        run_ctx.setdefault("vars", {}).update(values)
    except Exception:
        pass


def _append(path: str, row: dict) -> None:
    try:
        with open(CTX.data_path(path), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False)[:LINE_CAP] + "\n")
    except Exception:
        pass


def _rows(path: str) -> list[dict]:
    rows = []
    try:
        with open(CTX.data_path(path), "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except Exception:
        pass
    return rows


def _mask_ip(ip: str) -> str:
    """Keep enough for dedupe, drop the rest (privacy-friendly journal)."""
    ip = str(ip or "")
    if "." in ip:                       # IPv4: keep first two octets
        parts = ip.split(".")
        return ".".join(parts[:2] + ["x", "x"]) if len(parts) == 4 else "x"
    if ":" in ip:                       # IPv6: keep first three hextets
        return ":".join(ip.split(":")[:3]) + ":x"
    return "x"


def _http_json(url: str, headers: dict | None = None,
               timeout: float = 12.0) -> dict:
    """Single outbound seam — tests patch this. Uses ctx.http for the fixed
    allowlisted hosts (api.telegram.org, dev.to, discord.com)."""
    try:
        res = CTX.http("GET", url, headers=headers or {}, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "status": 0, "json": None,
                "error": f"{type(exc).__name__}: {exc}"}
    text = res.get("text") or ""
    parsed = None
    if text:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
    return {"ok": bool(res.get("ok")), "status": int(res.get("status") or 0),
            "json": parsed, "error": res.get("error")}


def _urllib_json(base_url: str, path: str, token: str,
                 timeout: float = 12.0) -> dict:
    """Dynamic admin-configured host (Mastodon instance): own stdlib call,
    https enforced, no redirects followed. The host never comes from a tree
    param — same trust model as mcp-bridge / net-doctor."""
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme != "https" or not parts.netloc:
        return {"ok": False, "status": 0, "json": None,
                "error": "mastodon_base_url must be a full https URL"}
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc,
                                   path.rstrip("/"), "", ""))
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "User-Agent": "TarelGo-AIA-feedback-loop",
                                               "Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return {"ok": True, "status": resp.status,
                    "json": json.loads(resp.read().decode("utf-8") or "{}"),
                    "error": ""}
    except urllib.error.HTTPError as err:
        return {"ok": False, "status": err.code, "json": None,
                "error": f"HTTP {err.code}"}
    except Exception as exc:
        return {"ok": False, "status": 0, "json": None,
                "error": f"{type(exc).__name__}: {exc}"}


# ------------------------------------------------- level 1: pure link logic
def build_utm_tags(source: str, medium: str, campaign: str,
                   term: str = "", content: str = "") -> dict:
    tags = {"utm_source": source, "utm_medium": medium,
            "utm_campaign": campaign}
    if term:
        tags["utm_term"] = term
    if content:
        tags["utm_content"] = content
    return {k: urllib.parse.quote(v.strip(), safe="").lower()
            for k, v in tags.items() if v and v.strip()}


def tag_url(url: str, tags: dict) -> tuple[str, str]:
    """Append UTM tags exactly once (existing ones dropped first)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return "", "only http(s) URLs can be tagged"
    utm_keys = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
                "utm_content"}
    query = [(k, v) for k, v in
             urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k not in utm_keys]
    query += list(tags.items())
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(query),
                                    parts.fragment)), ""


def link_hmac(secret: str, slug: str) -> str:
    return hmac.new(secret.encode(), f"tarelgo-r:{slug}".encode(),
                    hashlib.sha256).hexdigest()[:16]


def check_link_hmac(secret: str, slug: str, provided: str) -> bool:
    if not secret:
        return True                     # feature off — nothing to check
    if not provided:
        return False
    return hmac.compare_digest(str(provided).strip(), link_hmac(secret, slug))


def find_slug(slug: str) -> dict | None:
    row = None
    for r in _rows(STATE_SLUGS):
        if r.get("slug") == slug:
            row = r                     # append-only journal, latest wins
    return row


def _quota_ok(slug: str, cap: int) -> bool:
    bucket = time.strftime("%Y%m%d%H")
    path = CTX.data_path("quota.db")
    with closing(sqlite3.connect(path, timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS clicks("
                    " slug TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(slug, bucket))")
        row = con.execute("SELECT count FROM clicks WHERE slug=? AND bucket=?",
                          [slug, bucket]).fetchone()
        used = int(row[0]) if row else 0
        if used >= cap:
            return False
        con.execute("INSERT INTO clicks(slug, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(slug, bucket) DO UPDATE SET count=count+1",
                    [slug, bucket])
    return True


def public_link(slug: str) -> str:
    base = _cfg("public_base_url").rstrip("/")
    prefix = (_cfg("redirect_path", "r") or "r").strip("/")
    link = f"{base}/{prefix}/{slug}"
    secret = _secret("link_hmac_secret")
    if secret:
        link += ("&" if "?" in link else "?") + "h=" + link_hmac(secret, slug)
    return link


# ------------------------------------------------- level 1: the redirector
class _RedirectHandler(BaseHTTPRequestHandler):
    server_version = "tarelgo-feedback"
    sys_version = ""

    def log_message(self, fmt, *args):  # noqa: N802 — quiet stdlib logger
        return

    def _bye(self, code: int, event: str | None = None, note: str = "",
             slug: str = "") -> None:
        body = json.dumps({"ok": False, "error": note or "refused"}).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        if event:
            _audit(event, {"slug": slug,
                           "ip": _mask_ip(self.client_address[0]
                                          if self.client_address else ""),
                           "note": note})

    def do_GET(self):  # noqa: N802 — stdlib name
        prefix = (_cfg("redirect_path", "r") or "r").strip("/")
        parts = self.path.split("?")
        segments = parts[0].strip("/").split("/")
        query = dict(urllib.parse.parse_qsl(parts[1], keep_blank_values=True)) \
            if len(parts) > 1 else {}
        if len(segments) != 2 or segments[0] != prefix:
            self._bye(404, note="unknown path")
            return
        slug = segments[1].strip().lower()
        if len(slug) > 64 or not slug.replace("-", "").isalnum():
            self._bye(404, "custom.feedback.slug_refused", "bad slug shape", slug=slug[:40])
            return
        row = find_slug(slug)
        if not row:
            self._bye(404, "custom.feedback.slug_refused", "unknown slug", slug=slug)
            return
        secret = _secret("link_hmac_secret")
        if not check_link_hmac(secret, slug, query.get("h", "")):
            self._bye(403, "custom.feedback.bad_link_hmac", "link HMAC mismatch", slug=slug)
            return
        cap = max(10, min(int(_cfg("per_slug_hour_cap", "600") or 600), 100000))
        if not _quota_ok(slug, cap):
            self._bye(429, "custom.feedback.slug_refused", "hourly cap reached", slug=slug)
            return
        _append(STATE_CLICKS, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "epoch": time.time(), "slug": slug,
            "campaign": row.get("campaign") or "",
            "ip": _mask_ip(self.client_address[0] if self.client_address else "")})
        try:
            self.send_response(302)
            self.send_header("Location", row.get("target") or "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception:
            pass


def _redirector_loop() -> None:
    port = max(1024, min(int(_cfg("redirect_port", "8792") or 8792), 65535))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), _RedirectHandler)
    except Exception as exc:
        CTX.log("error", f"redirector bind failed on 127.0.0.1:{port}: "
                         f"{type(exc).__name__}: {exc}")
        return
    global _server
    _server = server
    prefix = (_cfg("redirect_path", "r") or "r").strip("/")
    CTX.log("info", f"redirector on 127.0.0.1:{port}/{prefix}/<slug> — "
                    "front it with nginx (location /r/), no new open ports")
    try:
        server.serve_forever(poll_interval=0.5)
    except Exception:
        pass


# ---------------------------------------------------------- level 2: stats
def _sources() -> dict:
    raw = _cfg("sources_json")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _collect_mastodon(source: dict) -> list[dict]:
    token = _secret("mastodon_token")
    if not token:
        return [{"source": "mastodon", "status": "not_configured",
                 "note": "set the mastodon_token secret"}]
    base = _cfg("mastodon_base_url", "https://mastodon.social")
    rows = []
    for sid in list(source.get("statuses") or [])[:20]:
        res = _urllib_json(base, f"/api/v1/statuses/{urllib.parse.quote(str(sid))}",
                           token)
        if not res["ok"]:
            rows.append({"source": "mastodon", "ref": f"mastodon:{sid}",
                         "status": "error", "error": res["error"]})
            continue
        data = res["json"] or {}
        rows.append({"source": "mastodon", "ref": f"mastodon:{sid}",
                     "status": "ok",
                     "metrics": {"favourites": data.get("favourites_count"),
                                 "reblogs": data.get("reblogs_count"),
                                 "replies": data.get("replies_count")}})
    return rows


def _collect_devto(source: dict) -> list[dict]:
    key = _secret("devto_api_key")
    if not key:
        return [{"source": "devto", "status": "not_configured",
                 "note": "set the devto_api_key secret"}]
    rows = []
    for aid in list(source.get("articles") or [])[:20]:
        res = _http_json(f"https://dev.to/api/articles/{urllib.parse.quote(str(aid))}",
                         headers={"api-key": key})
        if not res["ok"]:
            rows.append({"source": "devto", "ref": f"devto:{aid}",
                         "status": "error", "error": res["error"]})
            continue
        data = res["json"] or {}
        rows.append({"source": "devto", "ref": f"devto:{aid}", "status": "ok",
                     "metrics": {"page_views": data.get("page_views_count"),
                                 "reactions": data.get("positive_reactions_count"),
                                 "comments": data.get("comments_count")}})
    return rows


def _collect_discord(source: dict) -> list[dict]:
    token = _secret("discord_bot_token")
    if not token:
        return [{"source": "discord", "status": "not_configured",
                 "note": "set the discord_bot_token secret"}]
    channel = str(source.get("channel_id") or "")
    rows = []
    for mid in list(source.get("message_ids") or [])[:20]:
        url = (f"https://discord.com/api/v10/channels/"
               f"{urllib.parse.quote(channel)}/messages/{urllib.parse.quote(str(mid))}")
        res = _http_json(url, headers={"Authorization": f"Bot {token}"})
        if not res["ok"]:
            rows.append({"source": "discord", "ref": f"discord:{mid}",
                         "status": "error", "error": res["error"]})
            continue
        data = res["json"] or {}
        reactions = {}
        for r in data.get("reactions") or []:
            name = ((r.get("emoji") or {}).get("name") or "?")
            reactions[name] = int(r.get("count") or 0)
        rows.append({"source": "discord", "ref": f"discord:{mid}", "status": "ok",
                     "metrics": {"reactions": reactions or {},
                                 "total": sum(reactions.values())}})
    return rows


def _collect_telegram(source: dict) -> list[dict]:
    token = _secret("telegram_bot_token")
    if not token:
        return [{"source": "telegram", "status": "not_configured",
                 "note": "set the telegram_bot_token secret"}]
    channel = str(source.get("channel") or "")
    rows = []
    # Bot API getChat is a POST — the channel member count is the one metric
    # the official Bot API exposes for channels; per-post view counts are
    # NOT available over the Bot API (honest limitation, marked in output).
    try:
        res = CTX.http("POST", f"https://api.telegram.org/bot{token}/getChat",
                       headers={"Content-Type": "application/json"},
                       body=json.dumps({"chat_id": channel}), timeout=10.0)
        parsed = None
        if res.get("text"):
            try:
                parsed = json.loads(res["text"])
            except ValueError:
                parsed = None
        if res.get("ok") and parsed and parsed.get("ok"):
            chat = parsed.get("result") or {}
            rows.append({"source": "telegram", "ref": f"telegram:{channel}",
                         "status": "ok",
                         "metrics": {"members": chat.get("member_count",
                                                      chat.get("active_user_count")),
                                     "title": chat.get("title") or "",
                                     "views_note": "per-post view counts are "
                                                   "not exposed by the Bot API"}})
        else:
            rows.append({"source": "telegram", "ref": f"telegram:{channel}",
                         "status": "error",
                         "error": (parsed or {}).get("description")
                         or res.get("error") or "getChat failed"})
    except Exception as exc:
        rows.append({"source": "telegram", "ref": f"telegram:{channel}",
                     "status": "error", "error": f"{type(exc).__name__}: {exc}"})
    return rows


COLLECTORS = {"mastodon": _collect_mastodon, "devto": _collect_devto,
              "discord": _collect_discord, "telegram": _collect_telegram}


def collect_all() -> list[dict]:
    """Every collector, isolated — one dead source never kills the run."""
    out = []
    for name, fn in COLLECTORS.items():
        source = _sources().get(name) or {}
        if not (source.get("statuses") or source.get("articles")
                or source.get("message_ids") or source.get("channel")):
            continue                    # source not configured — silent skip
        try:
            rows = fn(source)
            # a failed call is an error row, not an exception — mark it loud
            if any(r.get("status") == "error" for r in rows):
                _audit("custom.feedback.source_failed", {
                    "source": name,
                    "error": _clip(next((r.get("error") for r in rows
                                         if r.get("status") == "error"), ""),
                                   150)})
            out.extend(rows)
        except Exception as exc:
            out.append({"source": name, "status": "error",
                        "error": f"{type(exc).__name__}: {exc}"})
            _audit("custom.feedback.source_failed", {"source": name,
                    "error": str(exc)[:150]})
    return out


# ------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    thread = threading.Thread(target=_redirector_loop,
                              name="tarelgo-feedback-redirector", daemon=True)
    thread.start()
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] v{PLUGIN_VERSION} loaded — "
                    "utm short links (127.0.0.1 redirector behind nginx) + "
                    "read-only platform stats (official APIs, admin-configured "
                    "sources only); a dead source degrades the digest, never "
                    "the Patrol")


def on_unload(ctx) -> None:
    global _server
    server, _server = _server, None
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
    ctx.log("info", f"[{BRAND}:{PLUGIN_NAME}] unloaded — redirector stopped, "
                    "click/stats journals kept in the fs jail")


# ------------------------------------------------------------------ actions
def action_utm_make(params, run_ctx) -> tuple[bool, str]:
    """Action node: utm_make — UTM tag + short link on the own redirector."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        url = str(p.get("url") or "").strip()
        if not url:
            return False, "param 'url' is required — the link to tag and track"
        campaign = str(p.get("campaign") or "").strip()
        if not campaign:
            return False, "param 'campaign' is required — e.g. 'launch-2026-03'"
        if not _cfg("public_base_url"):
            return False, ("set the public_base_url config — short links need "
                           "the visible https address of this machine")
        target, err = tag_url(url, build_utm_tags(
            str(p.get("source") or _cfg("default_source", "aia")),
            str(p.get("medium") or _cfg("default_medium", "social")),
            campaign, str(p.get("term") or ""), str(p.get("content") or "")))
        if err:
            return False, err
        slug = str(p.get("slug") or "").strip().lower()
        import re as _re
        if slug:
            if not _re.match(SLUG_RE, slug):
                return False, ("slug must match " + SLUG_RE +
                               " (lowercase letters, digits, dashes)")
        else:
            # deterministic compact slug from the tagged target + time salt
            digest = hashlib.sha1(
                f"{target}|{time.time_ns()}".encode(),
                usedforsecurity=False).hexdigest()[:8]
            slug = f"r{digest}"
        if find_slug(slug):
            existing = find_slug(slug)
            return False, (f"slug '{slug}' already exists -> "
                           f"{existing.get('target')} (pick another slug)")
        if len(_rows(STATE_SLUGS)) >= MAX_SLUGS:
            return False, f"slug registry is full ({MAX_SLUGS}) — clean the journal"
        _append(STATE_SLUGS, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "slug": slug, "target": target,
            "campaign": campaign, "source":
                str(p.get("source") or _cfg("default_source", "aia"))})
        link = public_link(slug)
        _store(run_ctx, {"feedback.link": link, "feedback.slug": slug,
                         "feedback.campaign": campaign,
                         "feedback.target": target})
        CTX.log("info", f"utm_make {slug} -> {campaign} ({len(target)} chars)")
        return True, f"{link} -> {urllib.parse.urlsplit(target).netloc}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_click_stats(params, run_ctx) -> tuple[bool, str]:
    """Action node: click_stats — click summary from the redirector journal."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        hours = max(1, min(int(p.get("hours") or 168), 24 * 30))
        slug = str(p.get("slug") or "").strip().lower()
        since = time.time() - hours * 3600
        rows = [r for r in _rows(STATE_CLICKS)
                if float(r.get("epoch") or 0) >= since
                and (not slug or r.get("slug") == slug)]
        per_slug: dict[str, int] = {}
        per_day: dict[str, int] = {}
        for r in rows:
            per_slug[r.get("slug") or "?"] = per_slug.get(r.get("slug") or "?", 0) + 1
            day = str(r.get("ts") or "")[:10]
            per_day[day] = per_day.get(day, 0) + 1
        lines = [f"clicks in the last {hours}h: {len(rows)}"]
        for name, count in sorted(per_slug.items(), key=lambda kv: -kv[1])[:15]:
            lines.append(f"- {name}: {count}")
        days = ", ".join(f"{d}: {c}" for d, c in sorted(per_day.items())[-14:])
        if days:
            lines.append(f"per day: {days}")
        text = "\n".join(lines) if rows else \
            f"no clicks in the last {hours}h (share the {prefix_or_default()} links first)"
        _store(run_ctx, {"feedback.clicks_text": text,
                         "feedback.clicks": {"total": len(rows),
                                             "per_slug": per_slug,
                                             "per_day": per_day}})
        return True, text
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def prefix_or_default() -> str:
    return f"/{_cfg('redirect_path', 'r')}/"


def action_platform_stats(params, run_ctx) -> tuple[bool, str]:
    """Action node: platform_stats — read-only metrics, per-source health."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        rows = collect_all()
        if not rows:
            text = ("no sources configured — fill sources_json "
                    "(mastodon/devto/discord/telegram ids) and the tokens")
            _store(run_ctx, {"feedback.stats_text": text, "feedback.stats": []})
            return True, text
        _append(STATE_STATS, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "rows": rows[:60]})
        lines, failed = [], 0
        for row in rows:
            if row.get("status") == "ok":
                metrics = ", ".join(f"{k}={v}" for k, v
                                    in (row.get("metrics") or {}).items()
                                    if k != "views_note")
                lines.append(f"- {row.get('ref')}: {metrics or 'no metrics yet'}")
            elif row.get("status") == "not_configured":
                lines.append(f"- {row.get('source')}: not configured "
                             f"({row.get('note')})")
            else:
                failed += 1
                lines.append(f"- {row.get('ref') or row.get('source')}: ERROR "
                             f"({_clip(row.get('error') or '', 80)})")
        head = f"platform stats: {len(rows)} row(s), {failed} failed source(s)"
        text = head + "\n" + "\n".join(lines)
        _store(run_ctx, {"feedback.stats_text": text, "feedback.stats": rows})
        return True, text
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def action_feedback_digest(params, run_ctx) -> tuple[bool, str]:
    """Action node: feedback_digest — one glue report into {feedback.text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        p = dict(params or {})
        refs = [s.strip() for s in str(p.get("refs") or "").split(",") if s.strip()]
        hours = max(1, min(int(p.get("hours") or _cfg("digest_hours", "24")), 168))
        since = time.time() - hours * 3600
        try:
            since = float(open(CTX.data_path(STATE_LAST_DIGEST)
                               .read_text().strip() or since) or since)
        except Exception:
            pass

        click_rows = [r for r in _rows(STATE_CLICKS)
                      if float(r.get("epoch") or 0) >= since]
        per_slug: dict[str, int] = {}
        for r in click_rows:
            per_slug[r.get("slug") or "?"] = per_slug.get(r.get("slug") or "?", 0) + 1

        stat_rows = collect_all()
        latest: dict[str, dict] = {}
        for row in stat_rows:
            ref = row.get("ref") or f"{row.get('source')}:?"
            latest[ref] = row
        health = [f"{name}: {'ERROR' if any(r.get('source') == name and r.get('status') == 'error' for r in stat_rows) else 'ok'}"
                  for name in COLLECTORS.keys()
                  if any(r.get("source") == name for r in stat_rows)]

        lines = [f"## Feedback digest ({time.strftime('%Y-%m-%d %H:%M')})",
                 f"window: since {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}"]
        if refs:
            lines.append("")
            lines.append("### Publications")
            for ref in refs[:12]:
                match = latest.get(ref)
                if match and match.get("status") == "ok":
                    metrics = ", ".join(f"{k}={v}" for k, v
                                        in (match.get("metrics") or {}).items()
                                        if k != "views_note")
                    lines.append(f"- {ref}: {metrics or 'no metrics yet'}")
                elif match:
                    lines.append(f"- {ref}: source {_clip(match.get('error') or match.get('status') or 'unavailable', 60)}")
                else:
                    lines.append(f"- {ref}: no stats row yet")
        lines.append("")
        lines.append("### Short-link clicks")
        if per_slug:
            for name, count in sorted(per_slug.items(), key=lambda kv: -kv[1])[:10]:
                lines.append(f"- {prefix_or_default()}{name}: {count}")
        else:
            lines.append("- none yet")
        lines.append("")
        lines.append("### Source health")
        lines += [f"- {h}" for h in health] or ["- no sources configured"]
        md = "\n".join(lines)[:6000]

        _append(STATE_DIGESTS, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "refs": refs, "clicks": sum(per_slug.values()),
            "sources_failed": sum(1 for r in stat_rows if r.get("status") == "error")})
        try:
            with open(CTX.data_path(STATE_LAST_DIGEST), "w", encoding="utf-8") as fh:
                fh.write(str(time.time()))
        except Exception:
            pass
        _store(run_ctx, {"feedback.text": md, "feedback.digest_md": md,
                         "feedback.digest_json": {
                             "clicks": sum(per_slug.values()),
                             "per_slug": per_slug,
                             "stats": stat_rows,
                             "refs": refs}})
        CTX.log("info", f"feedback digest: {sum(per_slug.values())} clicks, "
                        f"{len(stat_rows)} stat row(s)")
        return True, md.split("\n")[0] + f" (+{md.count(chr(10))} lines)"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
