"""TarelGo AIA — action registry.

Every action returns (ok: bool, detail: str|dict). Outbound HTTP calls are
hard-locked to the domains whitelisted on the connect (endpoint) the AIKI
holds — an AIKI physically cannot phone a domain outside its own connects.

v0.3.0: plugins may register extra action types (see aia/plugins/); unknown
or disabled plugin actions degrade gracefully instead of crashing runs.
Core also provides the HITL pause node: wait_approval.
"""
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

import httpx

from .. import config, crypto, db
from . import providers

TIMEOUT = 20.0
TAG = re.compile(r"<[^>]+>")


class ActionError(Exception):
    pass


class ApprovalNeeded(Exception):
    """Raised by wait_approval: the run must pause until a human verdict.
    The interpreter serializes its stack and the run status becomes 'waiting'."""

    def __init__(self, approval_id: int):
        self.approval_id = approval_id
        super().__init__(f"approval #{approval_id} required")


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
    "wait_approval": ("HITL: pause the run until a human verdict (approve/reject)", False),
}


def exists(name: str) -> bool:
    return name in REGISTRY


# ----------------------------------------------------- plugin registrations
# Action types contributed by plugins. DISPATCH stays the single execution
# table; PLUGIN_OWNERS only remembers who contributed what so that disabled
# or uninstalled plugins degrade gracefully instead of crashing runs.
PLUGIN_OWNERS: dict[str, str] = {}


def register_plugin_action(owner: str, name: str, fn) -> None:
    """Called by the PluginManager on load. Raises on collision."""
    if name in DISPATCH:
        raise ValueError(f"action '{name}' is already provided by the kernel")
    if name in PLUGIN_OWNERS:
        raise ValueError(f"action '{name}' is already registered by plugin '{PLUGIN_OWNERS[name]}'")
    DISPATCH[name] = fn
    PLUGIN_OWNERS[name] = owner


def unregister_plugin_action(owner: str, name: str) -> None:
    if PLUGIN_OWNERS.get(name) == owner:
        DISPATCH.pop(name, None)
        PLUGIN_OWNERS.pop(name, None)


def owner_of(name: str) -> str | None:
    """Plugin that declares this action — loaded or merely discovered."""
    if name in PLUGIN_OWNERS:
        return PLUGIN_OWNERS[name]
    try:
        from ..plugins import manager  # late import, avoids a module cycle
    except Exception:  # noqa: BLE001 — plugin subsystem may be unavailable
        return None
    return manager.known_action(name)


def known(name: str) -> bool:
    """True if the action is core, loaded from a plugin, or declared by a
    discovered plugin manifest (trees stay valid even while it is disabled)."""
    if exists(name) or name in PLUGIN_OWNERS:
        return True
    return owner_of(name) is not None


def availability(name: str) -> tuple[bool, str]:
    """For dry-runs: would this action execute right now, and if not — why."""
    if name in REGISTRY:
        if name == "wait_approval":
            return True, "will pause the run for a human verdict"
        return True, ""
    if name in DISPATCH:
        return True, ""
    owner = owner_of(name)
    if owner:
        return False, f"plugin '{owner}' is not loaded"
    return False, "unknown action"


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
    # v0.3.3: the connect's own protocol column wins; the port-443 heuristic
    # remains only as a fallback for rows/dicts created before v0.3.3.
    protocol = ""
    try:
        protocol = (ep["protocol"] or "").strip().lower()
    except (KeyError, IndexError):  # pre-migration row or a plain dict
        pass
    if protocol not in ("http", "https"):
        protocol = "https" if int(ep["port"]) == 443 else "http"
    return f"{protocol}://{ep['host']}:{ep['port']}{ep['path']}"


def _headers(ep, extra: dict | None = None) -> dict:
    h = {"User-Agent": f"TarelGo-AIA/{config.VERSION} (+https://tarelgo.com)"}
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


def probe(ep) -> tuple[bool, str]:
    """The panel 'Test' button: one real GET request built with exactly the
    same protocol, whitelist and auth rules as scheduled actions — the button
    must test what will actually run, not a weaker anonymous twin.
    Never raises: any failure comes back as (False, reason)."""
    try:
        url = _base_url(ep)
        _allowed(ep, url)
        url = _with_auth_query(ep, url)
        headers = _headers(ep)
        with httpx.Client(timeout=8.0, follow_redirects=True) as c:
            r = c.get(url, headers=headers)
        ok = 200 <= r.status_code < 300
        msg = f"HTTP {r.status_code} from {url}"
        # Tell the admin which credentials actually rode along.
        if ep["auth_type"] == "bearer" and "Authorization" in headers:
            msg += " [Authorization: Bearer]"
        elif ep["auth_type"] == "header" and "X-API-Key" in headers:
            msg += " [X-API-Key]"
        elif ep["auth_type"] == "query" and "key=" in url:
            msg += " [key in query]"
        # httpx drops credentials when a redirect leaves the original host —
        # surface that (the classic nginx http->https trap) instead of hiding it.
        try:
            if r.history and urlparse(str(r.request.url)).hostname != urlparse(url).hostname:
                msg += " (redirected to another host: credentials were NOT re-sent)"
        except Exception:  # noqa: BLE001 — diagnostics must never break the probe
            pass
        return ok, msg
    except ActionError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — a failing probe must not kill the panel
        return False, f"{type(exc).__name__}: {exc}"[:200]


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


def act_wait_approval(params: dict, ctx: dict):
    """Create a pending approval row, then force the run to pause.
    Fail-safe: if nobody answers within the TTL, the verdict counts as REJECT."""
    prompt = (params.get("prompt") or "Approve this action?") \
        .replace("{text}", ctx.get("llm_output", ""))[:500]
    try:
        ttl = max(1, int(params.get("timeout_hours") or config.APPROVAL_TTL_HOURS))
    except (TypeError, ValueError):
        ttl = config.APPROVAL_TTL_HOURS
    expires = (datetime.now() + timedelta(hours=ttl)).strftime("%Y-%m-%d %H:%M:%S")
    aid = db.ex(
        "INSERT INTO approvals(run_id,task_id,agent_id,plugin,prompt,expires_at) "
        "VALUES(?,?,?,?,?,?)",
        [ctx.get("run_id"), ctx.get("task_id"), ctx.get("agent_id"),
         (params.get("via") or "")[:32], prompt, expires],
    )
    raise ApprovalNeeded(aid)


DISPATCH = {
    "http_call": act_http_call,
    "visit_read": act_visit_read,
    "check_replies": act_check_replies,
    "post": act_post,
    "comment": act_comment,
    "like": act_like,
    "generate_text": act_generate_text,
    "notify_admin": act_notify_admin,
    "wait_approval": act_wait_approval,
}


def run_action(name: str, params: dict, ctx: dict):
    fn = DISPATCH.get(name)
    if not fn:
        owner = owner_of(name)
        if owner:
            return False, (f"action '{name}' belongs to plugin '{owner}' "
                           f"which is disabled or failed to load")
        return False, f"unknown action '{name}'"
    try:
        return fn(params or {}, ctx)
    except ApprovalNeeded:
        raise  # the interpreter must see the pause request
    except ActionError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — a failing action must not kill the run
        return False, f"{type(exc).__name__}: {exc}"[:300]
