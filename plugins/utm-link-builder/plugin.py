# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — utm-link-builder: the campaign link builder (Plugin API 1.2).

Every publisher tree ends with a link the world clicks. A link without
UTM tags is a link you cannot attribute: the Pride's own analytics
chapter (and every ads platform) needs `utm_source` / `utm_medium` /
`utm_campaign` on the click. One tree per campaign, one builder for all
of them — this plugin.

Pure computation: it takes a URL and a handful of tags, appends them
exactly once (a URL that already carries `utm_source` is re-tagged
cleanly instead of doubled), validates the scheme, and stores the result
into a named run variable — `{utm.link}` by default — so the next node
in the tree (generate_text, a publisher, an email) can embed it. No
network, no secrets, no config required: the safest possible plugin,
kept in the pack as the reference "adapter" of the zero-side-effect kind.

Contract note (docs/SKILL_CONTRACTS.md): `utm_build` is not a skill
contract itself — it is the little utility the publish trees call BEFORE
`<platform>_post`, so every platform link of one campaign is attributed
identically.
"""
import hashlib
import time
import urllib.parse

CTX = None

ALLOWED_SCHEMES = ("http", "https")
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content")
MAX_URL_LEN = 2000


def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001 — config trouble must not kill the action
        return default


def _store(run_ctx: dict, var: str, value: str) -> None:
    try:
        run_ctx.setdefault("vars", {})[var] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _clean(value: str) -> str:
    value = urllib.parse.quote(str(value or "").strip(), safe="")
    if (_cfg("lowercase_params", "true") or "").lower() in ("1", "true", "yes"):
        value = value.lower()
    return value


def _tagged(url: str, tags: dict) -> tuple[str, str]:
    """(tagged URL, note). Existing UTM params are dropped first — a tree
    run twice must not produce utm_source=...&utm_source=..."""
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k not in UTM_KEYS]
    query += [(k, v) for k, v in tags.items() if v]
    return urllib.parse.urlunsplit((
        parts.scheme, parts.netloc, parts.path,
        urllib.parse.urlencode(query), parts.fragment)), ""


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "utm-link-builder loaded — pure link tagging, no network")


def on_unload(ctx) -> None:
    ctx.log("info", "utm-link-builder unloaded")


# ------------------------------------------------------------- action
def action_utm_build(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `utm_build`:
    {url, source?, medium?, campaign, term?, content?, var?} — tag and store."""
    if CTX is None:
        return False, "plugin context is not initialized"
    url = str(params.get("url") or "").strip()
    if not url:
        return False, "param 'url' is required — the link to tag"
    if len(url) > MAX_URL_LEN:
        return False, f"url too long ({len(url)} > {MAX_URL_LEN})"
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.netloc:
        return False, ("only http(s) URLs can be tagged "
                       f"(got scheme '{(parts.scheme or '?')[:20]}')")
    campaign = str(params.get("campaign") or "").strip()
    if not campaign:
        # a campaign name is the one tag that makes attribution readable
        return False, "param 'campaign' is required — e.g. 'launch-2026-03'"
    source = str(params.get("source") or _cfg("default_source", "aia")).strip()
    medium = str(params.get("medium") or _cfg("default_medium", "social")).strip()
    tags = {
        "utm_source": _clean(source),
        "utm_medium": _clean(medium),
        "utm_campaign": _clean(campaign),
        "utm_term": _clean(params.get("term")),
        "utm_content": _clean(params.get("content")),
    }
    var = (str(params.get("var") or "utm").strip() or "utm")
    link, note = _tagged(url, tags)
    stamp = hashlib.sha1(f"{link}|{time.time()}".encode(),
                  usedforsecurity=False).hexdigest()[:8]
    _store(run_ctx, f"{var}.link", link)
    _store(run_ctx, f"{var}.source", tags["utm_source"])
    _store(run_ctx, f"{var}.campaign", tags["utm_campaign"])
    _store(run_ctx, f"{var}.id", stamp)
    return True, f"{link}{f' ({note})' if note else ''}"
