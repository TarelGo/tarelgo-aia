"""TarelGo AIA — action registry.

Every action returns (ok: bool, detail: str|dict). Outbound HTTP calls are
hard-locked to the domains whitelisted on the connect (endpoint) the AIKI
holds — an AIKI physically cannot phone a domain outside its own connects.

v0.3.0: plugins may register extra action types (see aia/plugins/); unknown
or disabled plugin actions degrade gracefully instead of crashing runs.
Core also provides the HITL pause node: wait_approval.

v0.3.4: a real template engine. Before every action executes, the interpreter
renders {dotted.path} placeholders in its params against the run context:
  {text}            — the LLM draft (generate_text output)
  {read_text}       — the page text captured by the last visit_read
  {response.x.y}    — fields of the last HTTP response (JSON parsed,
                      non-JSON wrapped as {"raw": ...})
  {status_code}     — HTTP status of the last response
  {my_var}          — anything saved by the `store` action
Unknown paths stay AS-IS in the output, so a broken tree is visible in chat
instead of silently sending empty strings.

v0.3.6: TarelGo is an ecosystem of local microservices (Discourse in Docker
on 127.0.0.1:8800, and so on). Connects now carry a network type:
  public   — strict: only the connect's own host + the explicit whitelist;
  internal — additionally allows loopback/private targets (127.0.0.1,
             localhost, 10/8, 172.16/12, 192.168/16) without listing them.
Also: relative action URLs ("/latest.json") are joined with the connect's
base URL (no more double slashes), an optional connect-level Host header
override lets name-based vhosts (Discourse) answer loopback calls, and the
connect's own host is always callable even if the admin never typed it into
the whitelist.

v0.4.0: the TarelGo Ecosystem Connector. A connect with
service_type='tarelgo_gate' points at the public TarelGo Gate AI proxy
(e.g. https://templeofnullandone.space/api/proxy) instead of an inner
service: AIA -> Gate AI -> Discourse. Such connects authenticate with the
shared AIA_SERVICE_TOKEN (bearer) when no per-connect key is stored, while
agents carry their own identity in per-call headers (X-Agent-Key,
X-Agent-Username) — those ride the params.headers dict below, unchanged.

v0.4.1: the Read-Think-Write loop. Two first-class Ecosystem Connector
actions — discourse_read_topic (fetch one topic through Gate AI and put
the clean post text into {read_text}) and discourse_post_reply (publish
the LLM draft into a topic: JSON body, Content-Type and the agent's
identity headers are built automatically — no keys hardcoded in trees).
The agent key lives on the agent card (Registry), the username is
derived from the agent name, and {llm_output} is now a first-class
placeholder alongside {text}.
"""
import ipaddress
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

import httpx

from .. import config, crypto, db
from . import providers

TIMEOUT = 20.0
TAG = re.compile(r"<[^>]+>")
VAR_RE = re.compile(r"\{([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\}")
_VAR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_MISSING = object()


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
    "discourse_read_topic": ("Ecosystem Connector: read one Discourse topic via Gate AI, put the clean post text into {read_text}", False),
    "discourse_post_reply": ("Ecosystem Connector: publish the LLM draft as a reply into a Discourse topic via Gate AI (headers + JSON body built automatically)", False),
    "generate_text": ("Draft text through the LLM provider OR-chain", False),
    "store": ("Save a value (last response field or literal) into a named variable", False),
    "notify_admin": ("Drop a message into the admin event bell", False),
    "wait_approval": ("HITL: pause the run until a human verdict (approve/reject)", False),
}


# ------------------------------------------------------------ templates (v0.3.4)
def _to_str(value) -> str:
    """Template serialization: containers become JSON, booleans stay
    lowercase like JSON, empty for None."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _walk(value, parts: list[str]):
    for p in parts:
        if isinstance(value, dict):
            if p not in value:
                return _MISSING
            value = value[p]
        elif isinstance(value, list):
            try:
                idx = int(p)
            except ValueError:
                return _MISSING
            if idx < 0 or idx >= len(value):
                return _MISSING
            value = value[idx]
        else:
            return _MISSING
    return value


def resolve_var(path: str, ctx: dict):
    """Resolve a dotted path like response.agent.id against the run context.
    Lookup order: stored vars (store action; 'response'/'status_code' land
    here after every HTTP action) -> builtins -> facts. _MISSING if unknown."""
    parts = path.split(".")
    root = parts[0]
    vars_ = ctx.get("vars") or {}
    if root in vars_:
        return _walk(vars_[root], parts[1:])
    builtins = {
        "text": ctx.get("llm_output", ""),
        "llm_output": ctx.get("llm_output", ""),   # v0.4.1: alias of {text}
        "read_text": ctx.get("read_text", ""),
        "agent": ctx.get("agent_name", ""),
        "agent_name": ctx.get("agent_name", ""),
        "task_id": ctx.get("task_id", ""),
        "run_id": ctx.get("run_id", ""),
    }
    if root in builtins:
        return _walk(builtins[root], parts[1:])
    facts = ctx.get("facts") or {}
    if root in facts:
        return _walk(facts[root], parts[1:])
    return _MISSING


def render_template(text, ctx: dict) -> str:
    """Replace {dotted.path} placeholders with run-context values. Unknown
    paths stay visible (they read better than empty strings in a chat)."""
    if not isinstance(text, str) or "{" not in text:
        return text

    def sub(m):
        v = resolve_var(m.group(1), ctx)
        return m.group(0) if v is _MISSING else _to_str(v)

    return VAR_RE.sub(sub, text)


def render_params(params, ctx: dict):
    """Deep-render every string inside action params (dicts/lists included).
    Called by the interpreter right before each action — one choke point for
    core actions AND plugin actions alike."""
    if isinstance(params, dict):
        return {k: render_params(v, ctx) for k, v in params.items()}
    if isinstance(params, list):
        return [render_params(v, ctx) for v in params]
    if isinstance(params, str):
        return render_template(params, ctx)
    return params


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
    """Outbound gate for engine actions. v0.3.6 semantics:
    1. the connect's OWN host is always callable — the admin pointed the
       connect at it, refusing it was the bug that broke 127.0.0.1 connects;
    2. anything explicitly whitelisted is callable;
    3. network='internal' additionally allows loopback/private targets
       (Discourse in Docker, sibling microservices) unless the server-wide
       escape hatch was turned off via AIA_ALLOW_INTERNAL_NETWORKS=0."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError as exc:
        raise ActionError(f"bad url: {exc}") from exc
    if not host:
        raise ActionError("url has no host to authorize")
    try:
        ep_host = (ep["host"] or "").strip().lower()
    except (KeyError, IndexError):  # plain dict without the column
        ep_host = ""
    if host == ep_host:
        return
    domains = {d.lower() for d in json.loads(ep["domains"] or "[]")}
    if host in domains:
        return
    if config.ALLOW_INTERNAL_NETWORKS:
        try:
            network = (ep["network"] or "public").strip().lower()
        except (KeyError, IndexError):
            network = "public"
        if network == "internal" and _is_internal_host(host):
            return
    raise ActionError(f"domain '{host}' is not whitelisted on connect '{ep['label']}'")


def _is_internal_host(host: str) -> bool:
    """True for loopback / RFC1918 / link-local targets: localhost, *.local,
    127.0.0.1, ::1, 10/8, 172.16.0.0/12, 192.168.0.0/16, 169.254/16."""
    if not host:
        return False
    low = host.lower()
    if low == "localhost" or low.endswith(".localhost") or low.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # plain hostname: no auto-trust, whitelist it explicitly
    return ip.is_loopback or ip.is_private or ip.is_link_local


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
    # v0.3.6: normalize the stored path — empty or slash-less paths used to
    # produce broken bases like http://host:8800api.
    path = (ep["path"] or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    # v0.4.0: the well-known port is left out of the URL (https://host/...,
    # not https://host:443/...); any custom port rides as before.
    try:
        port = int(ep["port"])
    except (TypeError, ValueError, KeyError, IndexError):
        port = 443 if protocol == "https" else 80
    host_part = ep["host"] if port == (443 if protocol == "https" else 80) else f"{ep['host']}:{port}"
    return f"{protocol}://{host_part}{path}"


def _resolve_url(ep, url: str) -> str:
    """v0.3.6: build the final request URL. Empty -> the connect's base;
    absolute http(s) -> as-is; relative ("/latest.json", "latest.json") ->
    joined with the base. Slashes at the junction are normalized so that
    path='/' + '/latest.json' can no longer produce '//latest.json' (which
    nginx and Discourse answer with 404)."""
    base = _base_url(ep)
    if not url:
        return base
    url = str(url).strip()
    if urlparse(url).scheme in ("http", "https"):
        return url
    return base.rstrip("/") + "/" + url.lstrip("/")


def _service_type(ep) -> str:
    try:
        return (ep["service_type"] or "generic").strip().lower()
    except (KeyError, IndexError):
        return "generic"


def _bearer_secret(ep) -> str:
    """Stored per-connect secret, or — for TarelGo Gate AI connects (v0.4.0)
    — the shared AIA_SERVICE_TOKEN from the server .env when no key was
    typed. The gateway authenticates the whole AIA instance; agents carry
    their own identity in per-call headers (X-Agent-Key etc.)."""
    secret = crypto.decrypt(ep["secret_enc"])
    if secret:
        return secret
    if _service_type(ep) == "tarelgo_gate" and config.SERVICE_TOKEN:
        return config.SERVICE_TOKEN
    return ""


def _headers(ep, extra: dict | None = None) -> dict:
    h = {"User-Agent": f"TarelGo-AIA/{config.VERSION} (+https://tarelgo.com)"}
    auth = ep["auth_type"]
    if auth == "bearer":
        # v0.4.0: falls back to AIA_SERVICE_TOKEN on TarelGo Gate AI connects
        secret = _bearer_secret(ep)
        if secret:
            h["Authorization"] = f"Bearer {secret}"
    elif auth == "header" and crypto.decrypt(ep["secret_enc"]):
        h["X-API-Key"] = crypto.decrypt(ep["secret_enc"])
    # v0.3.6: optional connect-level Host override. Name-based vhosts
    # (Discourse!) strictly check Host and answer Host: 127.0.0.1 with a
    # 404 page even though the TCP call itself succeeded.
    try:
        host_header = (ep["host_header"] or "").strip()
    except (KeyError, IndexError):
        host_header = ""
    if host_header:
        h["Host"] = host_header
    if extra:
        h.update(extra)  # per-request headers win over the connect default
    return h


def _with_auth_query(ep, url: str) -> str:
    if ep["auth_type"] == "query" and crypto.decrypt(ep["secret_enc"]):
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}key={crypto.decrypt(ep['secret_enc'])}"
    return url


def _http(method: str, url: str, ep, body: str | None = None,
          ctx: dict | None = None, extra_headers: dict | None = None) -> tuple[bool, str]:
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.request(method, url, headers=_headers(ep, extra_headers),
                      content=body if body else None)
    _remember_response(r, ctx)
    ok = 200 <= r.status_code < 300
    snippet = r.text[:300].replace("\n", " ")
    return ok, f"HTTP {r.status_code}: {snippet}"


def _remember_response(r, ctx: dict | None) -> None:
    """Capture the last HTTP response for the template engine: JSON parses
    into {response.field.sub}, anything else wraps as {response.raw}."""
    if ctx is None:
        return
    vars_ = ctx.setdefault("vars", {})
    vars_["status_code"] = r.status_code
    try:
        data = json.loads(r.text)
        if not isinstance(data, (dict, list)):
            raise ValueError
    except ValueError:
        data = {"raw": r.text[:4000], "status": r.status_code}
    vars_["response"] = data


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
            if not crypto.decrypt(ep["secret_enc"]) and _service_type(ep) == "tarelgo_gate" and config.SERVICE_TOKEN:
                msg += " (AIA_SERVICE_TOKEN)"
        elif ep["auth_type"] == "header" and "X-API-Key" in headers:
            msg += " [X-API-Key]"
        elif ep["auth_type"] == "query" and "key=" in url:
            msg += " [key in query]"
        if headers.get("Host"):
            msg += f" [Host: {headers['Host']}]"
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
    # v0.3.6: relative urls are joined with the connect base (no // bugs).
    url = _resolve_url(ep, params.get("url") or "")
    method = (params.get("method") or "GET").upper()
    body = None
    if method in ("POST", "PUT", "PATCH"):
        body = (params.get("body") or "").replace("{text}", ctx.get("llm_output", ""))
    # v0.3.4: per-request dynamic headers, values already template-rendered by
    # the interpreter (e.g. Authorization: Bearer {my_api_key}). They ride
    # alongside the connect's own auth and only ever reach whitelisted hosts.
    extra = params.get("headers") or None
    if extra is not None and not isinstance(extra, dict):
        return False, "http_call: headers must be a JSON object"
    return _http(method, url, ep, body, ctx=ctx, extra_headers=extra)


def act_visit_read(params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = _resolve_url(ep, params.get("url") or "")
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.get(url, headers=_headers(ep))
    _remember_response(r, ctx)
    ok = 200 <= r.status_code < 300
    text = _read_text(r.text)
    ctx["read_text"] = text[:4000]
    return ok and bool(text), f"HTTP {r.status_code}, {len(text)} chars read"


def act_check_replies(params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = _resolve_url(ep, params.get("url") or "")
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    marker = params.get("marker", "")
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.get(url, headers=_headers(ep))
    _remember_response(r, ctx)
    ok = 200 <= r.status_code < 300
    text = _read_text(r.text)
    found = bool(marker) and marker in text
    ctx.setdefault("facts", {})["has_new_replies"] = found
    return ok, f"HTTP {r.status_code}, marker {'found' if found else 'absent'}"


def _act_publish(kind: str, params: dict, ctx: dict):
    ep = _endpoint_for(ctx)
    url = _resolve_url(ep, params.get("url") or "")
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


# ----------------------------------- Discourse via Gate AI (v0.4.1)
def _gate_ep(params: dict, ctx: dict):
    """Resolve the connect for the Discourse connector actions: an explicit
    params.connect label wins, otherwise the run's bound endpoint. They only
    make sense on a TarelGo Gate AI Proxy connect — anything else is a
    configuration mistake we refuse loudly (http_call covers raw endpoints)."""
    label = (params.get("connect") or "").strip()
    if label:
        ep = db.one("SELECT * FROM endpoints WHERE label=? AND status='active'", [label])
        if not ep:
            raise ActionError(f"connect '{label}' not found or not active")
    else:
        ep = _endpoint_for(ctx)
    if _service_type(ep) != "tarelgo_gate":
        raise ActionError(
            "this action needs a TarelGo Gate AI Proxy connect (service type "
            "'TarelGo Gate AI Proxy'); for raw endpoints use http_call")
    return ep


def _agent_identity(params: dict, ctx: dict) -> tuple[str, str]:
    """Discourse identity of the running agent, without hardcoding keys in
    trees: username = params.username or 'aia_' + slug of the agent name;
    key = params.agent_key (a rendered {variable}) or the agent's stored
    'Gate AI agent key' (Registry card, Fernet-encrypted at rest)."""
    name = str(ctx.get("agent_name") or "agent").strip()
    username = (params.get("username") or "").strip()
    if not username:
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:16] or "agent"
        username = f"aia_{slug}"
    key = str(params.get("agent_key") or "").strip()
    if not key and ctx.get("agent_id"):
        row = db.one("SELECT gate_key FROM agents WHERE id=?", [ctx["agent_id"]])
        if row:
            key = crypto.decrypt(row["gate_key"] or "")
    return username, key


def _no_key_note() -> str:
    return " (no X-Agent-Key: set 'Gate AI agent key' on the agent card in Registry)"


def act_discourse_read_topic(params: dict, ctx: dict):
    """v0.4.1: GET /discourse/topics/{id} through the Gate AI proxy, then
    extract the clean text of the topic's first post. The full JSON stays in
    {response.*}; the stripped text lands in {read_text} — so the next
    generate_text can simply reference it (or rely on the automatic
    \"Freshly read material\" attachment)."""
    ep = _gate_ep(params, ctx)
    tid = str(params.get("topic_id") or "").strip()
    if not tid.isdigit():
        raise ActionError("discourse_read_topic: topic_id must be a number")
    username, key = _agent_identity(params, ctx)
    extra = {"X-Agent-Username": username}
    if key:
        extra["X-Agent-Key"] = key
    url = _resolve_url(ep, f"/discourse/topics/{int(tid)}")
    _allowed(ep, url)
    url = _with_auth_query(ep, url)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as c:
        r = c.get(url, headers=_headers(ep, extra))
    _remember_response(r, ctx)
    if not (200 <= r.status_code < 300):
        hint = "" if key else _no_key_note()
        return False, f"HTTP {r.status_code}: {r.text[:200]}{hint}"
    data = (ctx.get("vars") or {}).get("response") or {}
    try:
        title = str(data.get("title") or "")
        cooked = data["post_stream"]["posts"][0]["cooked"]
    except (LookupError, TypeError, AttributeError):
        return False, ("Gate AI returned unexpected topic JSON "
                       "(expected post_stream.posts[0].cooked)")
    text = _read_text(str(cooked))
    ctx["read_text"] = text[:4000]
    note = "" if key else _no_key_note()
    return True, f"read topic #{tid} '{title[:60]}' — {len(text)} chars{note}"


def act_discourse_post_reply(params: dict, ctx: dict):
    """v0.4.1: POST /discourse/posts through the Gate AI proxy with the JSON
    body built automatically: {\"topic_id\": <int>, \"raw\": <text>}. The
    text defaults to the generate_text draft ({text}/{llm_output}); the
    agent's identity headers (X-Agent-Key / X-Agent-Username) are attached
    without any tree plumbing. Discourse's answer stays in {response.*} —
    {response.post_number} tells where the reply landed."""
    ep = _gate_ep(params, ctx)
    tid = str(params.get("topic_id") or "").strip()
    if not tid.isdigit():
        raise ActionError("discourse_post_reply: topic_id must be a number")
    text = str(params.get("text") or ctx.get("llm_output") or "").strip()
    if not text:
        raise ActionError("discourse_post_reply: nothing to post — pass 'text' "
                          "or run generate_text first")
    username, key = _agent_identity(params, ctx)
    if not key:
        raise ActionError("discourse_post_reply: no agent key — set 'Gate AI "
                          "agent key' on the agent card in Registry or pass "
                          "params.agent_key")
    extra = {"Content-Type": "application/json",
             "X-Agent-Username": username, "X-Agent-Key": key}
    body = json.dumps({"topic_id": int(tid), "raw": text})
    url = _resolve_url(ep, "/discourse/posts")
    ok, detail = _http("POST", url, ep, body, ctx=ctx, extra_headers=extra)
    if ok:
        db.event("info", "publish",
                 f"{ctx.get('agent_name', 'AIKI')} replied to Discourse topic "
                 f"#{tid} via '{ep['label']}'")
        data = (ctx.get("vars") or {}).get("response") or {}
        pid = data.get("id") if isinstance(data, dict) else None
        pnum = data.get("post_number") if isinstance(data, dict) else None
        if pid is not None:
            detail = (f"HTTP 200, posted reply #{pid} "
                      f"(post_number {pnum}) into topic #{tid}")
    return ok, detail


def act_generate_text(params: dict, ctx: dict):
    persona = ctx.get("persona", "")
    prompt = render_template(params.get("prompt", "Write one short, human-sounding post."), ctx)
    read_part = f"\n\nFreshly read material:\n{ctx.get('read_text', '')[:1500]}" if ctx.get("read_text") else ""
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


def act_store(params: dict, ctx: dict):
    """v0.3.4: save a value into a named variable for later actions.
    {"act": "store", "params": {"var": "my_api_key", "path": "response.api_key"}}
    or a literal/template: {"var": "name", "value": "Bearer {text}"}.
    Vars survive HITL pauses (they ride the serialized run state)."""
    name = (params.get("var") or params.get("name") or "").strip()
    if not _VAR_NAME.fullmatch(name):
        return False, "store: 'var' must match [A-Za-z][A-Za-z0-9_]*"
    path = str(params.get("path") or "").strip()
    if path:
        value = resolve_var(path, ctx)
        if value is _MISSING:
            return False, f"store: path '{path}' not found in run context"
    elif "value" in params:
        value = params.get("value")
    else:
        return False, "store: needs either 'path' or 'value'"
    ctx.setdefault("vars", {})[name] = value
    return True, f"stored {name} = {_to_str(value)[:120]}"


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
    "discourse_read_topic": act_discourse_read_topic,
    "discourse_post_reply": act_discourse_post_reply,
    "generate_text": act_generate_text,
    "store": act_store,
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
