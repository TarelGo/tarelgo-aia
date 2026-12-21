# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — linkedin-publisher: feed posts via the LinkedIn versioned
REST API (Plugin API 1.2).

One documented call does the whole job: `POST /rest/posts` (the versioned
Posts API) with a member access token. The adapter builds the exact
documented payload — author URN, commentary, visibility, MAIN_FEED
distribution, PUBLISHED lifecycle — and adds what the house adds
everywhere: a `{text}` draft substitution, a 3000-char guard, honest
refusals when the token lacks the product.

Security posture:

- the member access token lives in the `access_token` secret
  (Fernet-encrypted at rest, decrypted only at call time, scrubbed from
  every error) — the account password never enters the config;
- the API host is FIXED to api.linkedin.com with a PINNED
  `LinkedIn-Version` header — a prompt-injected tree cannot aim the
  publisher (and therefore the token) at an attacker;
- no drafts on LinkedIn: the draft gate is a `wait_approval` node right
  before this action (the house pattern for platforms without drafts);
- member tokens live ~60 days: the refusal for an expired token says
  exactly that and where to re-mint it.

`{text}` in the commentary is replaced by the run's draft (`llm_output`).
"""
import httpx

CTX = None

API_BASE = "https://api.linkedin.com"
POSTS_URL = f"{API_BASE}/rest/posts"
LINKEDIN_VERSION = "202405"      # pinned monthly version (documented)
RESTLI_PROTOCOL = "2.0.0"        # the documented RestLi protocol header
CHAR_LIMIT = 3000                # commentary cap
CALL_TIMEOUT_S = 20


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    tok = _secret("access_token")
    if tok:
        out = out.replace(tok, "***")
    return out[:400]


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this; the action never calls
    the network anywhere else."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ready = bool(_secret("access_token") and _cfg("author_urn"))
    ctx.log("info", "linkedin-publisher loaded — feed posts via the "
                    f"versioned Posts API ({API_BASE}, version "
                    f"{LINKEDIN_VERSION}, fixed host); "
                    + ("token + author URN present" if ready
                       else "not configured: paste the access_token secret "
                            "and the author_urn config"))


def on_unload(ctx) -> None:
    ctx.log("info", "linkedin-publisher unloaded")


# ------------------------------------------------------------- action
def action_linkedin_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `linkedin_post`: {text, title?, visibility?} — one
    feed post via POST /rest/posts."""
    if CTX is None:
        return False, "plugin context is not initialized"
    token = _secret("access_token")
    if not token:
        return False, "access_token secret is not set — add it on the Plugins page"
    author = _cfg("author_urn")
    if not author.startswith("urn:li:person:"):
        return False, ("author_urn config must be the member URN "
                       "(urn:li:person:<id>) — see the plugin README")
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to post: fill 'text' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        text = f"{title}\n\n{text}"   # LinkedIn has no separate title field
    if len(text) > CHAR_LIMIT:
        return False, (f"post too long for LinkedIn: {len(text)} > "
                       f"{CHAR_LIMIT} chars (commentary cap)")
    visibility = (str(params.get("visibility")
                      or _cfg("visibility", "PUBLIC")).strip().upper())
    if visibility not in ("PUBLIC", "CONNECTIONS", "LOGGED_IN"):
        return False, (f"visibility must be PUBLIC, CONNECTIONS or "
                       f"LOGGED_IN (got '{visibility[:20]}')")
    body = {
        "author": author,
        "commentary": text,
        "visibility": visibility,
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "LinkedIn-Version": LINKEDIN_VERSION,
        "X-Restli-Protocol-Version": RESTLI_PROTOCOL,
        "Content-Type": "application/json",
    }
    try:
        resp = _http("POST", POSTS_URL, headers=headers, json_body=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code == 401:
        return False, ("LinkedIn rejected the access token (401) — member "
                       "tokens live about 60 days; re-mint it in the app's "
                       "Auth tab and re-paste the secret")
    if resp.status_code == 403:
        return False, _scrub("LinkedIn refused the post (403): the app "
                             "lacks the 'Share on LinkedIn' product "
                             "(w_member_social scope) or the member never "
                             f"granted it — {resp.text[:120]}")
    if resp.status_code != 201:
        return False, _scrub(f"posts HTTP {resp.status_code}: "
                             f"{resp.text[:150]}")
    post_id = (resp.headers or {}).get("x-restli-id", "").strip()
    if post_id.startswith("urn:li:"):
        url = f"https://www.linkedin.com/feed/update/{post_id}"
        detail = f"posted to LinkedIn: {url}"
    elif post_id:
        detail = f"posted to LinkedIn (post id {post_id[:48]})"
    else:
        detail = "posted to LinkedIn (the API returned no post id header)"
    CTX.log("info", f"linkedin_post -> {post_id[:48]}")
    return True, detail
