# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — searxng-search: web research via your own SearXNG.

One action `searxng_search` queries a self-hosted SearXNG metasearch
instance (JSON API) and normalizes the answer for the pride:

    vars["search"] = {
        "query":   "...",
        "count":   5,
        "results": [{"title": ..., "url": ..., "snippet": ...,
                     "engine": ...}, ...],
        "text":    "1. Title — https://...\n   snippet\n2. ...",
    }

Templates: {search.results.0.url} (dotted index for arrays), {search.text}
(LLM-ready numbered list for generate_text prompts), {search.count}.

Requirements on the SearXNG side (one-time):
  - settings.yml: `search: formats: [html, json]` — the JSON format is
    disabled by default upstream; without it every search returns HTML.
  - the limiter must accept the AIA server IP (internal deployments usually
    set `limiter: false` or an allowlist; a 403 hint explains it live).
  - optional HTTP basic auth: set the plugin secret `basic_auth` to
    "user:password".

Security posture: the base URL comes from plugin config (admin-set), never
from a tree param; plain http is allowed only to loopback/private hosts,
public hosts must be https. No third parties: queries go to YOUR instance,
which forwards to search engines — no API keys of any vendor are needed.
"""
import ipaddress
import json
from urllib.parse import urlparse

import httpx

CTX = None

MAX_QUERY_CHARS = 300
USER_AGENT = "TarelGo-AIA-searxng-search/1.0.0 (+https://tarelgo.com)"


# --------------------------------------------------------------- helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return CTX.config(key) or default
    except Exception:  # noqa: BLE001
        return default


def _int_or(v, default: int) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _is_internal_host(host: str) -> bool:
    low = (host or "").lower()
    if not low:
        return False
    if low == "localhost" or low.endswith(".localhost") or low.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _base_url() -> tuple[str, str]:
    """-> (base_url.rstrip('/'), error_or_'')."""
    base = _cfg("base_url", "http://127.0.0.1:8888").strip().rstrip("/")
    if not base:
        return "", "base_url config is empty — set your SearXNG root URL"
    if not base.startswith(("http://", "https://")):
        return "", (f"base_url must start with http:// or https:// "
                    f"(got '{base[:60]}')")
    host = (urlparse(base).hostname or "").lower()
    if urlparse(base).scheme.lower() != "https" and not _is_internal_host(host):
        return "", (f"plain http is only allowed for internal hosts "
                    f"(loopback/private) — use https for '{host or '?'}'")
    return base, ""


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------- action
def action_searxng_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    base, err = _base_url()
    if err:
        return False, f"searxng_search: {err}"
    query = str(params.get("query") or "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return False, "searxng_search: 'query' is required"

    limit = max(1, min(_int_or(params.get("limit"),
                               _int_or(_cfg("default_limit", "5"), 5)), 20))
    language = str(params.get("language") or _cfg("language", "")).strip()
    safe = max(0, min(_int_or(params.get("safe_search"),
                              _int_or(_cfg("safe_search", "1"), 1)), 2))
    qs = {"q": query, "format": "json", "safesearch": str(safe)}
    if language:
        qs["language"] = language
    for key in ("categories", "time_range"):
        v = str(params.get(key) or "").strip()
        if v:
            qs[key] = v

    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    auth = None
    if CTX is not None:
        try:
            basic = CTX.secret("basic_auth") or ""
        except Exception:  # noqa: BLE001 — unset secret
            basic = ""
        if basic and ":" in basic:
            user, pwd = basic.split(":", 1)
            auth = (user, pwd)

    try:
        with httpx.Client(timeout=15.0, follow_redirects=False,
                          auth=auth) as client:
            r = client.get(f"{base}/search", params=qs, headers=headers)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, (f"searxng_search: cannot reach SearXNG at {base} — "
                       f"{type(exc).__name__}: {exc}"[:240])

    if r.status_code == 403:
        return False, ("searxng_search: SearXNG refused the request (403). "
                       "The limiter/bot-protection blocked us — allow the AIA "
                       "server IP (internal setups often set limiter: false) "
                       "and check the basic_auth secret")
    if r.status_code == 401:
        return False, ("searxng_search: SearXNG wants HTTP basic auth (401) — "
                       "set the plugin secret basic_auth to user:password")
    if r.status_code == 429:
        return False, ("searxng_search: SearXNG is rate-limiting us (429) — "
                       "slow the binding schedule down or raise the limiter "
                       "budget")
    if r.status_code >= 300:
        return False, f"searxng_search: HTTP {r.status_code} from {base}: {r.text[:160]}"

    try:
        data = json.loads(r.text)
    except ValueError:
        return False, ("searxng_search: SearXNG answered with non-JSON (HTML). "
                       "Enable the JSON API — in settings.yml set "
                       "`search: formats: [html, json]` and restart the "
                       "container")
    if not isinstance(data, dict):
        return False, "searxng_search: unexpected SearXNG answer shape"

    raw = data.get("results") or []
    results = []
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        results.append({
            "title": str(item.get("title") or "")[:200],
            "url": url[:500],
            "snippet": str(item.get("content") or item.get("snippet")
                           or item.get("excerpt") or "")[:400],
            "engine": str(item.get("engine") or "")[:60],
        })
        if len(results) >= limit:
            break

    cap = max(200, min(_int_or(_cfg("result_text_max_chars", "4000"), 4000), 8000))
    lines = []
    for i, res in enumerate(results, 1):
        lines.append(f"{i}. {res['title']} — {res['url']}")
        if res["snippet"]:
            lines.append(f"   {res['snippet']}")
    text = "\n".join(lines)[:cap]

    var_name = str(params.get("var_name") or "search").strip() or "search"
    _store(run_ctx, var_name, {
        "query": query, "count": len(results),
        "results": results, "text": text,
    })
    if results:
        top = results[0]
        return True, (f"{len(results)} result(s) for '{query[:60]}' — top: "
                      f"{top['title'][:60]} ({top['url'][:60]}) -> "
                      f"{{{var_name}.text}}")
    answers = str(data.get("answers") or [])[:2]
    hint = f" (answers: {answers})" if answers and answers != "[]" else ""
    return True, (f"no results for '{query[:60]}'{hint} — the tree continues "
                  f"(empty {{{var_name}.results}})")


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base_url()
    ctx.log("info", f"searxng-search ready — research via {base or '(not configured)'}"
            + (f" — WARNING: {err}" if err else ""))


def on_unload(ctx) -> None:
    ctx.log("info", "searxng-search unloaded")
