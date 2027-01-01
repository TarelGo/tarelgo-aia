# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — service-onboarder plugin (Plugin API 1.2, free pack).

The onboarding desk for external services. Two halves, one honest rule:

  REGISTRATION IS HUMAN. No plugin may create accounts on anyone's
  behalf — every provider guards signup with captcha, email/2FA
  confirmation and terms of service that forbid automation. There is no
  official "create account" API, and this pack ships nothing without
  one (the house rule: no official API, no adapter). What a tree CAN
  do — and what this plugin does — is:

  1. `onboard_checklist` — render the service's registration checklist:
      the official signup URL, the exact steps, what to bring back
      (the credential shape), where it is pasted in AIA and how the
      result is verified. The human follows it in a browser; the tree
      hands the letter over (notify_send, email, a chat).
  2. `onboard_verify` — BEFORE any publisher trusts a freshly pasted
      token, check it against the service's OFFICIAL whoami endpoint.
      The token is read from the plugin's declared secret (Fernet at
      rest), never echoed, never put into facts or the event bell;
      the detail names the ACCOUNT, not the key.

Verification targets (fixed official hosts, in-code guards — the
mastodon-publisher posture, direct httpx, no ctx.http host list to
maintain): GitHub api.github.com /user, Telegram api.telegram.org
/bot<token>/getMe, Discord discord.com /api/v10/users/@me, Notion
api.notion.com /v1/users, OpenAI api.openai.com /v1/models, Anthropic
api.anthropic.com /v1/models, and any Mastodon instance the admin
explicitly allowlisted (allowed_hosts). Google/SMTP/Bluesky/Discourse
get guides without verification — the honest reason is written in the
checklist itself (their credential is not a single whoami-able token).

Loopback `api_overrides` exist for tests and GitHub Enterprise; plain
http is refused everywhere except loopback, live tokens always go to
the official host. No background threads, no open ports, no fs jail,
nothing to clean up — disable and the desk is simply closed.
"""
import json
import re

import httpx

CTX = None

TIMEOUT_MIN, TIMEOUT_MAX = 3.0, 20.0
BODY_CAP = 20_000
LOOPBACK = {"127.0.0.1", "localhost", "::1"}

ACT_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


def _p(params: dict, key: str) -> str:
    v = params.get(key, "")
    return str(v).strip() if v is not None else ""


def _cfg(key: str) -> str:
    try:
        return CTX.config(key) if CTX else ""
    except Exception:  # noqa: BLE001 — config must never crash an action
        return ""


# --------------------------------------------------------------- catalogue
# signup/docs: OFFICIAL URLs only. verify: the service key in VERIFY.
SERVICES = {
    "github": {
        "title": "GitHub (account + fine-grained PAT)",
        "signup": "https://github.com/signup  ·  PAT: https://github.com/settings/tokens?type=beta",
        "steps": [
            "Create the account (or use an existing one) and turn 2FA on.",
            "Settings -> Developer settings -> Personal access tokens -> "
            "Fine-grained tokens -> Generate new token.",
            "Repository access: only the repositories the token needs.",
            "Permissions: Contents = Read (publishers); add Administration "
            "read+write ONLY on your own seller-side token (invites, deploy keys).",
            "Set an expiration (<= 1 year) and copy the token ONCE (github_pat_...).",
        ],
        "credential": "a fine-grained PAT (github_pat_...; classic ghp_... works too)",
        "paste": "the github_token secret of github-link-pro / github-access-manager, "
                 "or the token field of a GitHub connect (Plugins page)",
        "verify": "github",
        "docs": "https://docs.github.com/rest",
    },
    "telegram-bot": {
        "title": "Telegram bot (BotFather)",
        "signup": "https://t.me/BotFather  (a Telegram chat, not a website)",
        "steps": [
            "Send /newbot to @BotFather, answer with a display name.",
            "Choose a username ending in 'bot'.",
            "Copy the HTTP API token ONCE (123456789:AA...).",
            "Open YOUR bot's chat and press Start — Telegram forbids the first "
            "DM from the bot otherwise (publishers and approval transports need it).",
        ],
        "credential": "the bot token (digits:alphanumerics)",
        "paste": "the token field of telegram-link / telegram-publisher / "
                 "telegram-approval (Plugins page)",
        "verify": "telegram",
        "docs": "https://core.telegram.org/bots/api",
    },
    "discord-bot": {
        "title": "Discord bot (developer application)",
        "signup": "https://discord.com/developers/applications",
        "steps": [
            "New Application -> name it -> Bot tab -> Reset Token -> copy ONCE.",
            "Enable only the intents you need (Message Content Intent for readers).",
            "OAuth2 -> URL Generator: scopes bot + applications.commands, "
            "tick the permissions the bot really needs.",
            "Open the generated URL to invite the bot into YOUR server.",
        ],
        "credential": "the bot token",
        "paste": "the token field of discord-publisher / discord-comments / "
                 "discord-approval (Plugins page)",
        "verify": "discord",
        "docs": "https://discord.com/developers/docs",
    },
    "notion": {
        "title": "Notion internal integration",
        "signup": "https://www.notion.so/profile/integrations",
        "steps": [
            "New integration -> Internal -> pick the workspace.",
            "Copy the Internal Integration Secret ONCE (ntn_...).",
            "In EVERY database the plugin should touch: '...' menu -> "
            "Connections -> connect your integration (Notion never grants "
            "a token access to pages you did not share).",
        ],
        "credential": "the internal integration secret (ntn_...)",
        "paste": "the token secret of notion-pro (Plugins page)",
        "verify": "notion",
        "docs": "https://developers.notion.com",
    },
    "google-cloud": {
        "title": "Google Cloud service account (Sheets / Drive)",
        "signup": "https://console.cloud.google.com",
        "steps": [
            "Create (or pick) a project.",
            "APIs & Services -> Library: enable Google Sheets API "
            "(and Google Drive API for google-drive-pro).",
            "Credentials -> Create credentials -> Service account -> "
            "Keys -> Add key -> JSON -> the file downloads.",
            "Sheets only: share the spreadsheet with the service account's "
            "email (it ends in iam.gserviceaccount.com) — Editor is enough.",
        ],
        "credential": "the service-account JSON file (a private key — treat it like a password)",
        "paste": "the google-sheets-pro / google-drive-pro setup (their READMEs "
                 "walk the OAuth/storage steps; never paste JSON into trees)",
        "verify": "",
        "verify_note": "the JSON holds a JWT exchanged per request — there is no "
                       "single whoami call; both plugins self-test on first use",
        "docs": "https://developers.google.com/sheets/api",
    },
    "smtp": {
        "title": "SMTP app password (email sending)",
        "signup": "your mailbox provider's security/app-password page",
        "steps": [
            "Enable 2FA on the mailbox (providers require it for app passwords).",
            "Create an APP password — never your login password.",
            "Note the host and port of the provider (usually smtp.gmail.com:465, "
            "smtp.yandex.ru:465, smtp-mail.outlook.com:587).",
        ],
        "credential": "the app password (plus host/port/login)",
        "paste": "notify-hub channels_json (the email channel) or the Pro "
                 "smtp-mailer secrets (Plugins page)",
        "verify": "",
        "verify_note": "the only honest SMTP check is a real letter — your first "
                       "notify_send IS the test (notify_status shows the verdict)",
        "docs": "https://support.google.com/accounts/answer/185833",
    },
    "mastodon": {
        "title": "Mastodon application (your instance)",
        "signup": "pick an instance on https://joinmastodon.org and register there",
        "steps": [
            "Preferences -> Development -> New application.",
            "Scopes: read + write (nothing else).",
            "Copy the access token ONCE; note the instance base URL "
            "(https://your.instance).",
        ],
        "credential": "the access token + the instance base URL",
        "paste": "mastodon-publisher: instance_url + allowed_hosts config and the "
                 "access_token secret (Plugins page)",
        "verify": "mastodon",
        "docs": "https://docs.joinmastodon.org/api/",
    },
    "bluesky": {
        "title": "Bluesky app password",
        "signup": "https://bsky.app",
        "steps": [
            "Settings -> Privacy and security -> App passwords.",
            "Add one with a clear name, copy it (xxxx-xxxx-xxxx-xxxx).",
            "The handle is your login (you.bsky.social) — the app password "
            "REPLACES your main password for API access.",
        ],
        "credential": "handle + app password",
        "paste": "bluesky-publisher config + secret (Plugins page)",
        "verify": "",
        "verify_note": "the credential is a handle+password PAIR, not a bearer "
                       "token — the publisher self-tests on its first post",
        "docs": "https://atproto.com",
    },
    "openai": {
        "title": "OpenAI API key",
        "signup": "https://platform.openai.com",
        "steps": [
            "API keys -> Create new secret key (sk-...), copy ONCE.",
            "Check that billing is enabled — an empty balance answers 429.",
            "Give the key a name tied to its job; rotate on schedule.",
        ],
        "credential": "the secret key (sk-...)",
        "paste": "llm-providers-pro / ways-pro key field, provider kind 'openai' "
                 "(Plugins page)",
        "verify": "openai",
        "docs": "https://platform.openai.com/docs",
    },
    "anthropic": {
        "title": "Anthropic API key",
        "signup": "https://console.anthropic.com",
        "steps": [
            "API Keys -> Create Key (sk-ant-...), copy ONCE.",
            "Check the plan/limits page — fresh accounts start with low rate caps.",
        ],
        "credential": "the secret key (sk-ant-...)",
        "paste": "llm-providers-pro / ways-pro key field, provider kind "
                 "'anthropic' (Plugins page)",
        "verify": "anthropic",
        "docs": "https://docs.anthropic.com",
    },
    "discourse": {
        "title": "Discourse API key (your forum)",
        "signup": "the admin panel of YOUR Discourse instance (/admin)",
        "steps": [
            "Admin -> API -> Keys -> New API key.",
            "User: a dedicated bot account (not your admin login); "
            "scope: server-to-server; grant the minimal rights.",
            "Copy the key ONCE; note the forum base URL.",
        ],
        "credential": "the API key + the forum base URL",
        "paste": "the kernel's Discourse connect (admin panel) — the write side "
                 "(discourse_post_topic / discourse_post_reply) and discourse-bridge",
        "verify": "",
        "verify_note": "the key lives in the kernel's Discourse connect — its own "
                       "connection test (endpoint_ok) is the check",
        "docs": "https://docs.discourse.org",
    },
}

# ------------------------------------------------------------ verification
# Each entry: url builder + bearer/header style + an account summarizer.
# Fixed official hosts; nothing here is admin-configurable on purpose.
VERIFY = {
    "github": {
        "secret": "github_token",
        "host": "api.github.com",
        "url": "https://api.github.com/user",
        "headers": lambda t: {"Authorization": f"Bearer {t}",
                              "Accept": "application/vnd.github+json",
                              "X-GitHub-Api-Version": "2022-11-28"},
        "account": lambda j: f"@{j.get('login', '?')}",
    },
    "telegram": {
        "secret": "telegram_bot_token",
        "host": "api.telegram.org",
        "url": "",  # built per token: /bot<token>/getMe
        "url_with_token": lambda t: f"https://api.telegram.org/bot{t}/getMe",
        "headers": lambda t: {},
        "account": lambda j: (f"@{(j.get('result') or {}).get('username', '?')}"
                              f" (id {(j.get('result') or {}).get('id', '?')})"),
        "json_ok": lambda j: j.get("ok") is True,
        "json_error": lambda j: str((j.get("description") or "refused"))[:120],
    },
    "discord": {
        "secret": "discord_bot_token",
        "host": "discord.com",
        "url": "https://discord.com/api/v10/users/@me",
        "headers": lambda t: {"Authorization": f"Bot {t}"},
        "account": lambda j: f"@{j.get('username', '?')} (id {j.get('id', '?')})",
    },
    "notion": {
        "secret": "notion_token",
        "host": "api.notion.com",
        "url": "https://api.notion.com/v1/users",
        "headers": lambda t: {"Authorization": f"Bearer {t}",
                              "Notion-Version": "2022-06-28"},
        "account": lambda j: _notion_bot_name(j),
    },
    "openai": {
        "secret": "openai_api_key",
        "host": "api.openai.com",
        "url": "https://api.openai.com/v1/models",
        "headers": lambda t: {"Authorization": f"Bearer {t}"},
        "account": lambda j: (f"{len(j.get('data') or [])} model(s) visible "
                              "— the key works"),
    },
    "anthropic": {
        "secret": "anthropic_api_key",
        "host": "api.anthropic.com",
        "url": "https://api.anthropic.com/v1/models",
        "headers": lambda t: {"x-api-key": t, "anthropic-version": "2023-06-01"},
        "account": lambda j: (f"{len(j.get('data') or [])} model(s) visible "
                              "— the key works"),
    },
}


def _notion_bot_name(j: dict) -> str:
    for row in j.get("results") or []:
        if isinstance(row, dict) and row.get("type") == "bot":
            return f"integration '{row.get('name') or '?'}' (id {row.get('id', '?')})"
    return f"{len(j.get('results') or [])} user(s) visible — the token works"


VERIFY["mastodon"] = {
    "secret": "mastodon_access_token",
    "host": "",   # the ADMIN'S instance — guarded by allowed_hosts, not a fixed host
    "url": "",    # built per call: <instance>/api/v1/accounts/verify_credentials
    "headers": lambda t: {"Authorization": f"Bearer {t}"},
    "account": lambda j: (f"@{j.get('acct') or j.get('username', '?')}"
                          + (f" (display {j.get('display_name')})"
                             if j.get("display_name") else "")),
    "needs_instance": True,
}


def _timeout() -> float:
    raw = _cfg("verify_timeout") or "10"
    try:
        return min(max(float(raw), TIMEOUT_MIN), TIMEOUT_MAX)
    except ValueError:
        return 10.0


def _scrub(text: str, token: str) -> str:
    if token and token in text:
        text = text.replace(token, "***")
    return text


def _host_allowed(host: str) -> bool:
    """allowed_hosts with *.example.com wildcards (mastodon-publisher rules)."""
    rules = []
    for rule in _cfg("allowed_hosts").replace(";", ",").split(","):
        rule = rule.strip().lower().lstrip(".")
        if rule:
            rules.append(rule)
    host = (host or "").lower()
    for rule in rules:
        if rule.startswith("*."):
            suffix = rule[1:]  # '.example.com'
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == rule:
            return True
    return False


def _override_base(service: str) -> tuple[str, str]:
    """Loopback-only api base override (tests / GHES).
    Returns (base, error): a CONFIGURED override that is not a loopback
    base is refused LOUDLY — a typo must never send a live token to a
    foreign host, and silence is how that would happen."""
    raw = _cfg("api_overrides").strip()
    if not raw:
        return "", ""
    try:
        table = json.loads(raw)
    except ValueError:
        return "", "api_overrides is not valid JSON — fix it on the Plugins page"
    if not isinstance(table, dict):
        return "", "api_overrides must be a JSON object of service -> base URL"
    base = str(table.get(service) or "").strip().rstrip("/")
    if not base:
        return "", ""
    try:
        parts = httpx.URL(base)
        host = (parts.host or "").lower()
        scheme = parts.scheme.lower()
    except Exception:  # noqa: BLE001 — a bad override is a refusal, not a crash
        return "", f"api_overrides['{service}'] does not parse as a URL"
    if scheme in ("http", "https") and host in LOOPBACK:
        return base, ""
    return "", (f"api_overrides['{service}'] must point at loopback "
                "(tests / GHES) — refusing to send the credential anywhere else")


def _official_url(entry: dict, token: str, base: str) -> str:
    url = entry.get("url_with_token", lambda t: "")(token) \
        if entry.get("url_with_token") else entry.get("url", "")
    if base and url:
        # swap the scheme+host, keep the path (override + official path)
        tail = httpx.URL(url).path
        return base + str(tail)
    return url


def _http_get(url: str, headers: dict, token: str) -> tuple[bool, int, str, str]:
    """One GET, never raises. Returns (ok, status, text, error) — token-scrubbed."""
    try:
        with httpx.Client(timeout=_timeout(), follow_redirects=False) as client:
            r = client.get(url, headers=headers)
        return (200 <= r.status_code < 300, r.status_code,
                r.text[:BODY_CAP], "")
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, 0, "", _scrub(f"{type(exc).__name__}: {exc}", token)


# ------------------------------------------------------------------ hooks
def on_load(ctx):
    global CTX
    CTX = ctx


# ---------------------------------------------------------------- actions
def action_onboard_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`onboard_list`: the catalogue into onboard_list + a short detail."""
    if CTX is None:
        return False, "plugin context is not initialized"
    lines = [
        "TarelGo onboarding — supported services",
        "",
        'Guide:  onboard_checklist service="<name>"  (official signup steps)',
        'Check:  onboard_verify service="<name>"     (official whoami endpoint)',
        "",
    ]
    for key, svc in SERVICES.items():
        mark = f"verify: onboard_verify service=\"{svc['verify']}\"" \
            if svc.get("verify") else ("verify: " + svc.get("verify_note", "—")[:70]
                                       if svc.get("verify_note") else "verify: —")
        lines.append(f"  {key:14s} {svc['title']}")
        lines.append(f"  {'':14s} {mark}")
    text = "\n".join(lines)[:6000]
    run_ctx["onboard_list"] = text
    facts = run_ctx.setdefault("facts", {})
    facts["onboard_services"] = len(SERVICES)
    facts["onboard_verifiable"] = sum(1 for s in SERVICES.values() if s.get("verify"))
    return True, (f"{len(SERVICES)} service guides, "
                  f"{facts['onboard_verifiable']} with live verification")


def action_onboard_checklist(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`onboard_checklist`: one service's checklist into onboard_checklist."""
    if CTX is None:
        return False, "plugin context is not initialized"
    service = _p(params, "service").lower()
    if service in ("", "list", "all"):
        return action_onboard_list(params, run_ctx)
    svc = SERVICES.get(service)
    if svc is None:
        return False, (f"unknown service '{service[:40]}' — known: "
                       f"{', '.join(sorted(SERVICES))} (or 'list')")
    purpose = _p(params, "purpose")[:200] or "connect this service to your AIA"
    lines = [
        f"TarelGo onboarding — {svc['title']}",
        f"Purpose: {purpose}",
        "",
        "Create the account YOURSELF in a browser: no plugin may fill signup",
        "forms (captcha, 2FA, the provider's terms). This checklist walks you",
        "through the official path only:", "",
    ]
    n = 0
    lines.append("Where to start:")
    lines.append(f"  {svc['signup']}")
    lines.append("")
    lines.append("Steps:")
    for step in svc["steps"]:
        n += 1
        lines.append(f"  {n}. {step}")
    lines += ["", f"Bring back: {svc['credential']}",
              f"Paste into: {svc['paste']}"]
    if svc.get("verify"):
        lines += [f"Check it:   onboard_verify service=\"{svc['verify']}\"",
                  "            (the official whoami endpoint; the token is never echoed)"]
    elif svc.get("verify_note"):
        lines += [f"Check it:   {svc['verify_note']}"]
    lines += [f"Docs:       {svc['docs']}"]
    text = "\n".join(lines)[:8000]
    run_ctx["onboard_checklist"] = text
    facts = run_ctx.setdefault("facts", {})
    facts["onboard_service"] = service
    facts["onboard_steps"] = n
    facts["onboard_verifiable"] = bool(svc.get("verify"))
    return True, f"checklist for '{service}' ({n} steps) -> {{onboard_checklist}}"


def action_onboard_verify(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`onboard_verify`: one credential against the official whoami endpoint."""
    if CTX is None:
        return False, "plugin context is not initialized"
    service = _p(params, "service").lower()
    entry = VERIFY.get(service)
    if entry is None:
        known = ", ".join(sorted(VERIFY))
        return False, (f"unknown service '{service[:40]}' — verifiable: {known}; "
                       f"guides without verification: onboard_checklist")
    try:
        token = CTX.secret(entry["secret"])
    except Exception as exc:  # noqa: BLE001 — a missing secret is a refusal
        return False, (f"secret '{entry['secret']}' is not readable: "
                       f"{type(exc).__name__} — paste the credential on the "
                       "Plugins page first")
    if not token:
        return False, (f"secret '{entry['secret']}' is empty — paste the "
                       "credential on the Plugins page first")

    base, override_err = _override_base(service)
    if override_err:
        return False, f"{service}: {override_err}"
    if entry.get("needs_instance"):
        instance = _p(params, "instance_url") or _p(params, "base_url") or base
        if not instance:
            return False, ("mastodon verify needs instance_url (the base URL of "
                           "the instance, e.g. https://mastodon.social)")
        try:
            parts = httpx.URL(instance if "://" in instance else f"https://{instance}")
            host, scheme = (parts.host or "").lower(), parts.scheme.lower()
        except Exception:  # noqa: BLE001
            return False, "instance_url does not parse as a URL"
        if scheme not in ("http", "https"):
            return False, "instance_url must be http(s)"
        if scheme == "http" and host not in LOOPBACK:
            return False, "plain http is refused everywhere except loopback"
        if host not in LOOPBACK and not _host_allowed(host):
            return False, (f"instance host '{host[:60]}' is not in allowed_hosts "
                           "— add it on the Plugins page first")
        base = f"{scheme}://{host}" + (f":{parts.port}" if parts.port else "")
        url = base + "/api/v1/accounts/verify_credentials"
    else:
        url = _official_url(entry, token, base)
        if not url:
            return False, "no verify URL for this service (internal error)"

    ok, status, text, err = _http_get(url, entry["headers"](token), token)
    facts = run_ctx.setdefault("facts", {})
    facts["onboard_service"] = service
    if err:
        facts["onboard_verified"] = "no"
        return False, _scrub(f"{service}: request failed — {err}", token)[:250]
    if not ok:
        facts["onboard_verified"] = "no"
        hint = {401: "the credential is wrong or expired",
                403: "the credential is valid but lacks the rights",
                404: "endpoint not found — check the api_overrides value"}.get(
                    status, f"HTTP {status}")
        return False, _scrub(f"{service}: refused (HTTP {status}) — {hint}", token)[:250]
    try:
        payload = json.loads(text)
    except ValueError:
        facts["onboard_verified"] = "no"
        return False, (f"{service}: answered HTTP {status} but the body is not "
                       "JSON — check the api_overrides value")
    if entry.get("json_ok") and not entry["json_ok"](payload):
        reason = entry["json_error"](payload) if entry.get("json_error") else "refused"
        facts["onboard_verified"] = "no"
        return False, _scrub(f"{service}: {reason}", token)[:250]
    try:
        account = entry["account"](payload)
    except Exception:  # noqa: BLE001 — an unexpected shape must not crash
        account = "answered, unexpected payload shape"
    account = _scrub(str(account)[:160], token)
    facts["onboard_verified"] = "yes"
    facts["onboard_account"] = account
    CTX.log("info", f"onboard_verify: {service} credential OK for {account}")
    return True, f"{service}: credential OK — {account}"
