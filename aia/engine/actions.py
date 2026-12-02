"""TarelGo AIA — action registry.

Every action returns (ok: bool, detail: str|dict). Outbound HTTP calls are
hard-locked to the domains whitelisted on the connect (endpoint) the AIKI
holds — an AIKI physically cannot phone a domain outside its own connects.
"""
import json
import re
from urllib.parse import urlparse

import httpx

from .. import crypto, db
from . import providers

TIMEOUT = 20.0
TAG = re.compile(r"<[^>]+>")


class ActionError(Exception):
    pass


REGISTRY = {
    # name: (description, needs_endpoint)
    "http_call": ("Generic HTTP request against a whitelisted connect", False),
    "visit_read": ("Fetch a page and read its text", False),
    "check_replies": ("Fetch a page and look for a marker (new replies)", False),
    "post": ("Publish text via POST to a whitelisted connect", False),
    "comment": ("Publish a comment via POST to a whitelisted connect", False),
    "like": ("Send a like via POST to a whitelisted connect", False),
    "generate_text": ("Draft text through the LLM provider OR-chain", False),
    "notify_admin": ("Drop a message into the admin event bell", False),
}


def exists(name: str) -> bool:
    return name in REGISTRY


def list_actions() -> dict:
    return REGISTRY


def _endpoint_for(ctx: dict):
    ep = ctx.get("endpoint")
    if not ep:
        raise ActionError("no connect bound to this run")
    return ep


def _allowed(ep, url: str) -> None:
    try:
        host = urlparse(url).hostname or ""
    except ValueError as exc:
        raise ActionError(f"bad url: {exc}") from exc
    domains = json.loads(ep["domains"] or "[]")
    if host not in domains:
        raise ActionError(f"domain '{host}' is not whitelisted on connect '{ep['label']}'")


def _base_url(ep) -> str:
    scheme = "https" if int(ep["port"]) == 443 else "http"
    return f"{scheme}://{ep['host']}:{ep['port']}{ep['path']}"


def _headers(ep, extra: dict | None = None) -> dict:
    h = {"User-Agent": "TarelGo-AIA/0.2 (+https://tarelgo.com)"}
    secret = crypto.decrypt(ep["secret_enc"])
    auth = ep["auth_type"]
    if auth == "bearer" and secret:
        h["Authorization"] = f"Bearer {secret}"
    elif auth == "header" and secret:
        h["X-API-Key"] = secret
    if extra:
        h.update(extra)
    return h


def _with_auth_query(ep, url: str) -> str:
    if ep["auth_type"] == "query" and crypto.decrypt(ep["secret_enc"]):
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}key={crypto.decrypt(ep['secret_enc'])}"
    return url


def _http(method: str, url: str, ep, body: str | None = None) -> tuple[bool, str]:
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.request(method, url, headers=_headers(ep), content=body if body else None)
    ok = 200 <= r.status_code < 300
    snippet = r.text[:300].replace("\n", " ")
    return ok, f"HTTP {r.status_code}: {snippet}"


def _read_text(html: str) -> str:
    return re.sub(r"\s+", " ", TAG.sub(" ", html)).strip()


# ------------------------------------------------------------------ actions
def act_http_call(params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = params.get("url") or _base_url(ep)
    method = (params.get("method") or "GET").upper()
    body = None
    if method in ("POST", "PUT", "PATCH"):
        body = (params.get("body") or "").replace("{text}", ctx.get("llm_output", ""))
    return _http(method, url, ep, body)


def act_visit_read(params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = params.get("url") or _base_url(ep)
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.get(url, headers=_headers(ep))
    ok = 200 <= r.status_code < 300
    text = _read_text(r.text)
    ctx["read_text"] = text[:4000]
    return ok and bool(text), f"HTTP {r.status_code}, {len(text)} chars read"


def act_check_replies(params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = params.get("url") or _base_url(ep)
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    marker = params.get("marker", "")
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.get(url, headers=_headers(ep))
    ok = 200 <= r.status_code < 300
    text = _read_text(r.text)
    found = bool(marker) and marker in text
    ctx.setdefault("facts", {})["has_new_replies"] = found
    return ok, f"HTTP {r.status_code}, marker {'found' if found else 'absent'}"


def _act_publish(kind: str, params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = params.get("url") or _base_url(ep)
    method = (params.get("method") or "POST").upper()
    body_tmpl = params.get("body") or json.dumps({"text": "{text}"})
    body = body_tmpl.replace("{text}", ctx.get("llm_output", ""))
    ok, detail = _http(method, url, ep, body)
    if ok:
        db.event("info", kind, f"{ctx.get('agent_name', 'AIKI')} published a {kind} via '{ep['label']}'")
    return ok, detail


def act_post(params: dict, ctx: dict):
    return _act_publish("post", params, ctx)


def act_comment(params: dict, ctx: dict):
    return _act_publish("comment", params, ctx)


def act_like(params: dict, ctx: dict):
    return _act_publish("like", params, ctx)


def act_generate_text(params: dict, ctx: dict):
    persona = ctx.get("persona", "")
    read_part = f"\n\nFreshly read material:\n{ctx.get('read_text', '')[:1500]}" if ctx.get("read_text") else ""
    prompt = params.get("prompt", "Write one short, human-sounding post.")
    text, trace, tokens = providers.ask(prompt + read_part, system=persona)
    ctx["provider_trace"] = trace
    ctx["tokens_used"] = ctx.get("tokens_used", 0) + tokens
    if not text:
        return False, "all providers in the OR-chain failed"
    ctx["llm_output"] = text.strip()
    return True, f"drafted {len(text)} chars"


def act_notify_admin(params: dict, ctx: dict):
    msg = (params.get("message") or "(empty)").replace("{text}", ctx.get("llm_output", ""))[:500]
    db.event("info", "notify", f"[{ctx.get('agent_name', 'AIKI')}] {msg}")
    return True, msg


DISPATCH = {
    "http_call": act_http_call,
    "visit_read": act_visit_read,
    "check_replies": act_check_replies,
    "post": act_post,
    "comment": act_comment,
    "like": act_like,
    "generate_text": act_generate_text,
    "notify_admin": act_notify_admin,
}


def run_action(name: str, params: dict, ctx: dict):
    fn = DISPATCH.get(name)
    if not fn:
        return False, f"unknown action {name}"
    try:
        return fn(params or {}, ctx)
    except ActionError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — a failing action must not kill the run
        return False, f"{type(exc).__name__}: {exc}"[:300]
