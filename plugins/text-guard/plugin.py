# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — text-guard: a local, dependency-free content filter.

The pride's immune system, v1. One action `text_guard` screens a text
(the LLM draft by default) against admin-defined rules BEFORE anything is
published or proposed:

  - banned words/phrases (whole-word, case-insensitive, any language)
  - banned link domains (subdomains included)
  - links disallowed entirely (allow_links=0)
  - shouting: share of UPPERCASE letters above a threshold
  - length cap
  - custom regexes

Verdict: mode=block (default) FAILS the action when dirty — the tree stops
or falls into its XOR fallback (e.g. wait_approval for a human review).
mode=flag passes with a FLAGGED verdict — pair it with require_approval
on the publisher. The full verdict lands in {guard.*}:

    {"verdict": "clean"|"dirty", "reasons": [...],
     "masked_text": "...", "chars": 123}

{guard.masked_text} carries the text with banned words replaced by `***`
and banned links replaced by `[link removed]` — safe to forward further.

Rule sources (later wins): plugin config fields (Plugins page) ->
optional bulk file `data/plugins/text-guard/rules.json` -> per-call params
(rules_json object and/or banned_words / banned_domains / mode / ...).

No network, no third-party dependencies: everything is local regex work.
"""
import ipaddress
import json
import re
from urllib.parse import urlparse

CTX = None

MAX_RULES_JSON_CHARS = 20_000
MAX_MASKED_CHARS = 20_000

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_WWW_RE = re.compile(r"(?<![\w@.])www\.[^\s<>\"')\]]+", re.IGNORECASE)

_BOOL_TRUE = ("1", "true", "yes", "on")


# --------------------------------------------------------------- config
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return CTX.config(key) or default
    except Exception:  # noqa: BLE001
        return default


def _truthy(v) -> bool:
    return str(v).strip().lower() in _BOOL_TRUE


def _as_list(v) -> list[str]:
    """Accept a list or a comma-separated string; strip, drop empties."""
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def _int_or(v, default: int) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _float_or(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _rules_from_file() -> dict:
    """Optional bulk rules file in the plugin's private data dir."""
    if CTX is None:
        return {}
    try:
        p = CTX.data_path("rules.json")
        if not p.exists():
            return {}
        raw = p.read_text(encoding="utf-8")[:MAX_RULES_JSON_CHARS]
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — a broken rules file must not kill runs
        return {}


def _collect_rules(params: dict) -> dict:
    """Config -> rules.json -> per-call params. Later sources win/extend."""
    rj = params.get("rules_json")
    if isinstance(rj, str) and rj.strip():
        try:
            rj = json.loads(rj)
        except ValueError:
            raise ValueError("text_guard: rules_json is not valid JSON")
    if rj is None:
        rj = {}
    if not isinstance(rj, dict):
        raise ValueError("text_guard: rules_json must be a JSON object")

    banned_words = _as_list(_cfg("banned_words", ""))
    banned_domains = [d.lower() for d in _as_list(_cfg("banned_domains", ""))]
    banned_patterns = _as_list(_cfg("banned_patterns", ""))
    allow_links = _truthy(_cfg("allow_links", "1"))
    max_caps = _float_or(_cfg("max_caps_ratio", "0"), 0.0)
    max_length = _int_or(_cfg("max_length", "0"), 0)

    f = _rules_from_file()
    banned_words += _as_list(f.get("banned_words"))
    banned_domains += [d.lower() for d in _as_list(f.get("banned_domains"))]
    banned_patterns += _as_list(f.get("banned_patterns"))
    if "allow_links" in f:
        allow_links = _truthy(f.get("allow_links"))
    if "max_caps_ratio" in f:
        max_caps = _float_or(f.get("max_caps_ratio"), max_caps)
    if "max_length" in f:
        max_length = _int_or(f.get("max_length"), max_length)

    banned_words += _as_list(params.get("banned_words"))
    banned_domains += [d.lower() for d in _as_list(params.get("banned_domains"))]
    banned_patterns += _as_list(params.get("banned_patterns"))
    rj_words = _as_list(rj.get("banned_words"))
    banned_words += rj_words
    banned_domains += [d.lower() for d in _as_list(rj.get("banned_domains"))]
    banned_patterns += _as_list(rj.get("banned_patterns"))
    if "allow_links" in rj:
        allow_links = _truthy(rj.get("allow_links"))
    if "max_caps_ratio" in rj:
        max_caps = _float_or(rj.get("max_caps_ratio"), max_caps)
    if "max_length" in rj:
        max_length = _int_or(rj.get("max_length"), max_length)

    allow_links = _truthy(params.get("allow_links", "1" if allow_links else "0"))
    max_caps = _float_or(params.get("max_caps_ratio", max_caps), max_caps)
    max_length = _int_or(params.get("max_length", max_length), max_length)

    return {
        "banned_words": [w for w in banned_words if w],
        "banned_domains": [d for d in banned_domains if d],
        "banned_patterns": [p for p in banned_patterns if p],
        "allow_links": allow_links,
        "max_caps_ratio": max(0.0, min(max_caps, 1.0)),
        "max_length": max(0, max_length),
    }


# --------------------------------------------------------------- checks
def _word_pattern(word: str) -> re.Pattern:
    """Whole-word match that works for any language (\\b is ASCII-leaning
    for some engines; explicit lookarounds are unicode-safe)."""
    return re.compile(rf"(?<!\w){re.escape(word)}(?!\w)", re.IGNORECASE)


def _hosts_in(text: str) -> list[str]:
    """Every hostname mentioned in links (http(s):// and bare www.)."""
    hosts = []
    for url in _URL_RE.findall(text):
        try:
            h = (urlparse(url).hostname or "").lower()
        except ValueError:
            h = ""
        if h:
            hosts.append(h)
    for url in _WWW_RE.findall(text):
        try:
            h = (urlparse(f"http://{url}").hostname or "").lower()
        except ValueError:
            h = ""
        if h:
            hosts.append(h)
    return hosts


def _domain_blocked(host: str, banned: list[str]) -> str | None:
    for d in banned:
        if host == d or host.endswith("." + d):
            return d
    return None


def _caps_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 40:
        return 0.0
    upper = sum(1 for c in letters if c.isupper())
    return upper / len(letters)


def screen(text: str, rules: dict) -> dict:
    """The pure rule engine: -> {verdict, reasons, masked_text, hits}."""
    reasons: list[str] = []
    hits: dict[str, list[str]] = {}
    masked = text

    words_hit = []
    for w in rules["banned_words"][:200]:
        if _word_pattern(w).search(text):
            words_hit.append(w)
    if words_hit:
        hits["words"] = words_hit
        reasons.append("banned word: " + ", ".join(f"'{w}'" for w in words_hit[:5])
                       + (" …" if len(words_hit) > 5 else ""))
        for w in words_hit:
            masked = _word_pattern(w).sub("***", masked)

    hosts = _hosts_in(text)
    domains_hit = sorted({d for h in hosts if (d := _domain_blocked(h, rules["banned_domains"]))})
    if domains_hit:
        hits["domains"] = domains_hit
        reasons.append("link to banned domain: "
                       + ", ".join(domains_hit[:5]) + (" …" if len(domains_hit) > 5 else ""))
        for url in set(_URL_RE.findall(text)) | set(_WWW_RE.findall(text)):
            try:
                h = (urlparse(url if "//" in url else f"http://{url}").hostname or "").lower()
            except ValueError:
                h = ""
            if h and _domain_blocked(h, rules["banned_domains"]):
                masked = masked.replace(url, "[link removed]")

    if not rules["allow_links"] and hosts:
        hits["links"] = sorted(set(hosts))[:20]
        reasons.append(f"links are not allowed here "
                       f"({len(set(hosts))} link(s) found)")

    if rules["banned_patterns"]:
        pats_hit = []
        for p in rules["banned_patterns"][:50]:
            try:
                if re.search(p, text, re.IGNORECASE):
                    pats_hit.append(p)
            except re.error:
                reasons.append(f"BAD REGEX skipped: '{p[:40]}'")
        if pats_hit:
            hits["patterns"] = pats_hit[:10]
            reasons.append(f"matched {len(pats_hit)} banned pattern(s)")

    if rules["max_caps_ratio"] > 0:
        ratio = _caps_ratio(text)
        if ratio > rules["max_caps_ratio"]:
            hits["caps_ratio"] = round(ratio, 2)
            reasons.append(f"shouting: {round(ratio * 100)}% CAPS "
                           f"(limit {round(rules['max_caps_ratio'] * 100)}%)")

    if rules["max_length"] > 0 and len(text) > rules["max_length"]:
        hits["length"] = len(text)
        reasons.append(f"too long: {len(text)} > {rules['max_length']} chars")

    return {
        "verdict": "dirty" if reasons else "clean",
        "reasons": reasons,
        "masked_text": masked[:MAX_MASKED_CHARS],
        "hits": hits,
        "chars": len(text),
    }


# --------------------------------------------------------------- action
def action_text_guard(params: dict, run_ctx: dict) -> tuple[bool, str]:
    text = str(params.get("text") or (run_ctx or {}).get("llm_output") or "").strip()
    if not text:
        return False, "text_guard: nothing to screen — pass 'text' or run generate_text first"
    mode = str(params.get("mode") or "block").strip().lower()
    if mode not in ("block", "flag"):
        mode = "block"
    rules = _collect_rules(params or {})
    verdict = screen(text, rules)
    var_name = str(params.get("var_name") or "guard").strip() or "guard"
    _store(run_ctx, var_name, verdict)
    agent = str((run_ctx or {}).get("agent_name") or "agent")
    if verdict["verdict"] == "clean":
        if CTX is not None:
            CTX.log("info", f"text_guard: {agent}'s text is clean "
                            f"({verdict['chars']} chars)")
        return True, (f"clean — {verdict['chars']} chars, "
                      f"{len(rules['banned_words'])} banned word(s), "
                      f"{len(rules['banned_domains'])} banned domain(s) active; "
                      f"verdict -> {{{var_name}.verdict}}")
    short = "; ".join(verdict["reasons"])[:240]
    if mode == "flag":
        if CTX is not None:
            CTX.log("warn", f"text_guard FLAGGED {agent}'s text: {short}")
        return True, f"FLAGGED: {short} (verdict -> {{{var_name}.verdict}})"
    if CTX is not None:
        CTX.log("warn", f"text_guard BLOCKED {agent}'s text: {short}")
    return False, f"BLOCKED: {short} (clean copy in {{{var_name}.masked_text}})"


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001
        pass


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    rules = _collect_rules({})
    extra = ""
    try:
        if ctx.data_path("rules.json").exists():
            extra = " + rules.json"
    except Exception:  # noqa: BLE001
        pass
    ctx.log("info", f"text-guard ready — {len(rules['banned_words'])} word(s), "
                    f"{len(rules['banned_domains'])} domain(s), "
                    f"{len(rules['banned_patterns'])} pattern(s){extra}")


def on_unload(ctx) -> None:
    ctx.log("info", "text-guard unloaded")
