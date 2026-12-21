# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — dlp-redaction v1.1 (Plugin API 2.0, default ON).

The data-loss-prevention layer of the security wave (Wave S2).
Vulnerability class: credentials and personal data flowing THROUGH the
agent — untrusted web/README/API content carrying live tokens into the
model, the model echoing them into publish actions, tool results
(a read .env) flowing back into context (OWASP LLM02 sensitive-data
plane; complements prompt-injection-guard, which guards instructions).

Four screening surfaces, one policy:

  before_llm_call   — the outgoing prompt + kernel-marked untrusted
                      chunks; `protect` redacts secrets inside the
                      untrusted chunks (external data is almost never
                      legitimately carrying live credentials), the
                      admin-authored prompt is only scanned — redacting
                      it could break legitimate "write about AWS" tasks,
                      `strict` may redact the prompt too.
  after_llm_call    — the model draft before it flows into publish
                      actions; redacted (protect/strict) or flagged.
  before_tool_call  — the RENDERED params of every action (the dangerous
                      path: a poisoned {text} carrying a secret into
                      publish); string values are walked and masked.
  after_tool_call   — the result detail (e.g. files-io reading a .env)
                      before it flows further down the tree.

Families (high precision first — a DLP that cries wolf gets disabled):
  secrets: private_key, aws_key, api_key_sk, github_token, slack_token,
           google_api_key, telegram_bot_token, jwt, auth_header,
           password_field
  pii (opt-in via `families: secrets,pii`): email, credit_card
           (Luhn-verified, so random digit groups stay clean)

Modes (`mode` config):
  observe (default) — find, mark meta.security.dlp, emit
                      custom.dlp.finding, change nothing: full
                      compatibility out of the box, admin flips one key
                      when ready.
  protect           — redact SECRETS in untrusted input / LLM output /
                      tool params / results; PII is flagged only.
  strict            — redact secrets+PII on every surface (the prompt too
                      in before_llm_call) and BLOCK any payload carrying
                      >= block_threshold findings — that is a dump, not a
                      leak.

PER-SIGIL POLICIES (v1.1 — the sigil ecosystem): Temple 3.1 lets a writer
DECLARE its NULL1 on temple_store / temple_put (params.sigil, anti-spoofed
by Temple) — dlp-redaction keys a PER-NULL1 policy on that declaration.
`sigil_policies` config is a JSON object mapping a NULL1 to an override:

  {"NULL1-K7M2Q-...": {"mode": "strict", "families": "secrets,pii",
                       "block_threshold": "3"}}

When a tool call carries a valid declaration, its policy replaces the
global mode for THAT call (a stricter floor applies on top of `mode`
precedence: strict > protect > observe). A malformed declaration falls
through to the global policy with a loud "invalid NULL1" warning — Temple
refuses it anyway. Findings, meta marks and custom.dlp.finding events
carry the `sigil` field (the NULL1 value) when known — the NULL1
convention of the pack: the machine field is `sigil`, the human sees
NULL1.

Deliberate limits (honest scope for v1.0):
  - Regex + Luhn, not entropy analysis: a high-entropy custom token with
    no recognizable prefix is out of reach. false positives are priced
    higher than false negatives here — every mask is reversible by the
    admin's own data, the agent never sees the original.
  - The system prompt is never modified (kernel/guard territory).
"""
import json
import re

from aia.plugins.hooks import allow, block, modify   # verdict helpers

CTX = None

MODES = ("observe", "protect", "strict")

# ------------------------------------------------- family: secrets
SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(
        r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b"
        r"|\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("slack_token", re.compile(r"\bxox[baprse]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("telegram_bot_token", re.compile(r"\b[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\b")),
    ("jwt", re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}"
        r"\.[A-Za-z0-9_-]{10,}\b")),
    ("auth_header", re.compile(
        r"(?i)\bauthorization[\"']?\s*[:=]\s*[\"']?bearer\s+[A-Za-z0-9._-]{10,}")),
    ("password_field", re.compile(
        r"(?i)[\"']?(?:password|passwd|secret|api[_-]?key|access[_-]?token)"
        r"[\"']?\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']")),
]

# ----------------------------------------------------- family: pii
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
CARD_RE = re.compile(r"\b(?:\d[ -]?){13,16}\b")

_MASK = "[REDACTED:{}]"
_BLOB_CAP = 12000          # per-surface scan cap: bounded work per hook
_SNIPPET_CAP = 160


def _luhn(digits: str) -> bool:
    """Luhn checksum over 13..16 digits — kills version-number false
    positives while keeping real card numbers caught."""
    if not 13 <= len(digits) <= 16 or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _families() -> tuple:
    """Active (family_regex_list, label) sets from config. `secrets` are
    always on; `pii` joins when the admin asks."""
    raw = ""
    try:
        raw = (CTX.config("families") if CTX else "") or ""
    except Exception:  # noqa: BLE001 — config trouble falls back to secrets
        raw = ""
    with_pii = "pii" in raw.lower()
    return ((SECRET_PATTERNS + [("email", EMAIL_RE),
                                ("credit_card", CARD_RE)]) if with_pii
            else SECRET_PATTERNS)


def _scan(text: str) -> list:
    """Findings over one text: [{family, count, snippet}] (the snippet is
    masked — the journal never stores the secret itself)."""
    if not text:
        return []
    raw = str(text)[:_BLOB_CAP]
    findings = []
    for family, rx in _families():
        hits = list(rx.finditer(raw))
        if not hits:
            continue
        if family == "credit_card":
            hits = [h for h in hits
                    if _luhn(re.sub(r"[ -]", "", h.group(0)))]
            if not hits:
                continue
        findings.append({"family": family, "count": len(hits),
                         "snippet": _snippet(hits[0].group(0))})
    return findings


def _redact(text: str) -> tuple:
    """Mask every active-family match. Returns (new_text, findings).
    Secrets and PII both become [REDACTED:<family>] — reversible only by
    the data owner, invisible to the model."""
    raw = str(text or "")
    findings = []
    for family, rx in _families():
        def _sub(m, _f=family):
            hit = m.group(0)
            if _f == "credit_card" and not _luhn(re.sub(r"[ -]", "", hit)):
                return hit
            return _MASK.format(_f)
        new = rx.sub(_sub, raw[:_BLOB_CAP]) + raw[_BLOB_CAP:]
        if new != raw:
            count = len(list(rx.finditer(raw[:_BLOB_CAP])))
            if family == "credit_card":
                count = len([h for h in rx.finditer(raw[:_BLOB_CAP])
                             if _luhn(re.sub(r"[ -]", "", h.group(0)))])
            if count:
                findings.append({"family": family, "count": count,
                                 "snippet": _MASK.format(family)})
        raw = new
    return raw, findings


def _snippet(text: str, cap: int = _SNIPPET_CAP) -> str:
    flat = " ".join(str(text).split())
    return "".join(ch for ch in flat if ch.isprintable())[:cap]


# ------------------------------------------------------------ config
def _cfg(key: str, default: str) -> str:
    try:
        value = (CTX.config(key) if CTX else "") or ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _mode() -> str:
    mode = _cfg("mode", "observe")
    return mode if mode in MODES else "observe"


# ------------------------------------------ per-sigil policies (v1.1)
_NULL1_RE = re.compile(
    r"^NULL1-[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}"
    r"-[0-9A-Z*~$=U]$")


def _sigil_policies() -> dict:
    """The admin's per-NULL1 policy map from config (JSON object). A broken
    or malicious value falls back to {} — never raises."""
    raw = _cfg("sigil_policies", "")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        try:
            CTX.log("warn", "invalid NULL1 sigil_policies config — "
                            "must be a JSON object; using the global policy")
        except Exception:
            pass
        return {}


def _declared_sigil(action: str, params: dict, meta: dict) -> str:
    """The writer's NULL1 declaration on a temple memory call (Temple
    3.1 anti-spoofing carries it in params.sigil). Returns the normalized
    NULL1 value or '' (no declaration / not a memory call)."""
    if action not in ("temple_store", "temple_put"):
        return ""
    raw = str((params or {}).get("sigil") or (meta or {}).get("sigil")
              or "").strip().upper()
    return raw


def _policy(action: str, params: dict, meta: dict) -> tuple:
    """Resolve the active policy for one call. Returns
    (mode, threshold, sigil) — sigil is '' when the call declares no
    NULL1. A malformed NULL1 declaration is logged loudly ("invalid
    NULL1: ...") and falls through to the global policy: Temple refuses
    it anyway, DLP never gates on a broken identifier."""
    mode, threshold, sigil = _mode(), _threshold(), ""
    raw = _declared_sigil(action, params, meta)
    if not raw:
        return mode, threshold, sigil
    if not _NULL1_RE.match(raw):
        try:
            CTX.log("warn", "invalid NULL1 declaration on %s — check the "
                            "NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C format; "
                            "the global policy applies" % action)
        except Exception:
            pass
        return mode, threshold, ""
    sigil = raw
    policy = _sigil_policies().get(sigil)
    if not isinstance(policy, dict):
        return mode, threshold, sigil
    p_mode = str(policy.get("mode") or "").strip().lower()
    if p_mode in MODES and MODES.index(p_mode) > MODES.index(mode):
        mode = p_mode                       # a per-sigil floor only raises
    try:
        threshold = max(1, int(float(policy.get("block_threshold")
                                or threshold)))
    except (TypeError, ValueError):
        pass
    return mode, threshold, sigil


def _threshold() -> int:
    try:
        return max(1, int(float(_cfg("block_threshold", "5"))))
    except (TypeError, ValueError):
        return 5


def _total(findings: list) -> int:
    return sum(f["count"] for f in findings)


def _report(scope: str, findings: list, meta: dict, action: str,
            sigil: str = "") -> None:
    """Emit custom.dlp.finding + a log line. The payload carries families
    and counts, never the matched values; v1.1 adds `sigil` (the writer's
    NULL1 value) when the call declares one."""
    payload = {"scope": scope, "action": action,
               "families": [f["family"] for f in findings],
               "count": _total(findings),
               "run_id": meta.get("run_id"), "agent_id": meta.get("agent_id"),
               "source": meta.get("source")}
    if sigil:
        payload["sigil"] = sigil
    try:
        CTX.event_emit("custom.dlp.finding", payload)
    except Exception:  # noqa: BLE001
        pass
    CTX.log("warn" if action != "flagged" else "info",
            f"dlp {action} in {scope}: "
            f"{', '.join(f['family'] + 'x' + str(f['count']) for f in findings)}"
            [:300])


def _mark(meta: dict, findings: list, action: str, sigil: str = "") -> dict:
    mark = {"families": [f["family"] for f in findings],
            "count": _total(findings), "action": action}
    if sigil:
        mark["sigil"] = sigil          # NULL1 convention: the sigil field
    meta["security"] = {**(meta.get("security") or {}), "dlp": mark}
    return meta


# --------------------------------------------------------------- hooks
def before_llm_call(payload: dict) -> dict:
    """Screen prompt + untrusted chunks. `protect` redacts ONLY the
    untrusted chunks (external data); `strict` redacts the prompt too and
    blocks at/above the threshold. The system prompt is never touched."""
    prompt = str(payload.get("prompt") or "")
    system = payload.get("system")
    untrusted = [dict(p) for p in (payload.get("untrusted") or [])
                 if isinstance(p, dict)]
    meta = dict(payload.get("meta") or {})
    mode = _mode()

    findings = _scan(prompt + "\n" +
                     "\n".join(str(p.get("text", "")) for p in untrusted))
    if not findings:
        return modify(payload)
    _report("llm.input", findings, meta, "scan")

    if mode == "strict" and _total(findings) >= _threshold():
        _report("llm.input", findings, meta, "blocked")
        return block("dlp: payload carries a data dump "
                     f"({_total(findings)} findings: "
                     + ", ".join(f["family"] for f in findings) + ")")

    if mode == "protect":
        for part in untrusted:
            new_text, f = _redact(str(part.get("text", "")))
            part["text"] = new_text
            if f:
                _report("llm.input", f, meta, "redacted")
        meta = _mark(meta, findings, "redacted")
        return modify({"prompt": prompt, "system": system, "meta": meta,
                       "untrusted": untrusted})
    if mode == "strict":
        for part in untrusted:
            part["text"] = _redact(str(part.get("text", "")))[0]
        new_prompt, f = _redact(prompt)
        if f:
            _report("llm.input", f, meta, "redacted")
        meta = _mark(meta, findings, "redacted")
        return modify({"prompt": new_prompt, "system": system, "meta": meta,
                       "untrusted": untrusted})
    # observe: mark and pass through untouched
    meta = _mark(meta, findings, "flagged")
    _report("llm.input", findings, meta, "flagged")
    return modify({"prompt": prompt, "system": system, "meta": meta,
                   "untrusted": untrusted})


def after_llm_call(payload: dict) -> dict:
    """Screen the model draft. protect/strict redact secrets in the text
    (strict also PII, and blocks dumps); observe only flags."""
    text = str(payload.get("text") or "")
    meta = dict(payload.get("meta") or {})
    mode = _mode()
    findings = _scan(text)
    if not findings:
        return allow()
    _report("llm.output", findings, meta, "scan")
    if mode == "observe":
        meta = _mark(meta, findings, "flagged")
        _report("llm.output", findings, meta, "flagged")
        return modify({**payload, "text": text, "meta": meta,
                       "flagged": "dlp_findings"})
    if mode == "strict" and _total(findings) >= _threshold():
        _report("llm.output", findings, meta, "blocked")
        return block("dlp: LLM output is a data dump "
                     f"({_total(findings)} findings)")
    new_text, f = _redact(text)
    action = "redacted" if mode in ("protect", "strict") else "flagged"
    if f:
        _report("llm.output", f, meta, action)
    meta = _mark(meta, findings, action)
    return modify({**payload, "text": new_text, "meta": meta,
                   "flagged": "dlp_findings"})


def before_tool_call(payload: dict) -> dict:
    """Screen RENDERED params (the publish path). String values are
    walked and masked in protect/strict; observe marks. wait_approval is
    skipped — already a human gate; an approved rerun passes. v1.1: a
    temple memory call may DECLARE its NULL1 — the per-sigil policy keys
    on that declaration (mode floor / threshold), findings carry it."""
    action = str(payload.get("action") or "")
    meta = dict(payload.get("meta") or {})
    if action == "wait_approval" or meta.get("_approved"):
        return allow()
    mode, threshold, sigil = _policy(action, payload.get("params") or {},
                                     meta)
    params = payload.get("params") or {}
    try:
        blob = json.dumps(params, ensure_ascii=False, default=str)[:_BLOB_CAP]
    except (TypeError, ValueError):
        blob = str(params)[:_BLOB_CAP]
    findings = _scan(blob)
    if not findings:
        return allow()
    _report(f"tool.{action}", findings, meta, "scan", sigil)
    if mode == "observe":
        meta = _mark(meta, findings, "flagged", sigil)
        _report(f"tool.{action}", findings, meta, "flagged", sigil)
        return modify({**payload, "meta": meta})
    if mode == "strict" and _total(findings) >= threshold:
        _report(f"tool.{action}", findings, meta, "blocked", sigil)
        return block("dlp: action params carry a data dump "
                     f"({_total(findings)} findings)")
    new_params, f = _walk_redact(params)
    if f:
        _report(f"tool.{action}", f, meta, "redacted", sigil)
    meta = _mark(meta, findings, "redacted", sigil)
    return modify({**payload, "params": new_params, "meta": meta})


def after_tool_call(payload: dict) -> dict:
    """Screen the RESULT detail (the read path: files-io pulling a .env
    into context). Same policy; a strict dump is blocked retroactively."""
    detail = str(payload.get("detail") or "")
    meta = dict(payload.get("meta") or {})
    if not detail or meta.get("_approved"):
        return allow()
    mode = _mode()
    findings = _scan(detail)
    if not findings:
        return allow()
    _report("tool.result", findings, meta, "scan")
    if mode == "observe":
        meta = _mark(meta, findings, "flagged")
        _report("tool.result", findings, meta, "flagged")
        return modify({**payload, "meta": meta})
    if mode == "strict" and _total(findings) >= _threshold():
        _report("tool.result", findings, meta, "blocked")
        return block("dlp: tool result is a data dump "
                     f"({_total(findings)} findings)")
    new_detail, f = _redact(detail)
    if f:
        _report("tool.result", f, meta, "redacted")
    meta = _mark(meta, findings, "redacted")
    return modify({**payload, "detail": new_detail[:2000], "meta": meta})


def _walk_redact(value):
    """Deep-redact every string inside params (dict/list/tuple trees);
    non-string leaves pass untouched. Returns (new_value, findings)."""
    findings = []

    def _w(v):
        if isinstance(v, str):
            new, f = _redact(v)
            if f:
                findings.extend(f)
            return new
        if isinstance(v, dict):
            return {k: _w(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [_w(x) for x in v]
        return v

    return _w(value), findings


# ------------------------------------------------------ lifecycle hooks
def on_load(ctx):
    global CTX
    CTX = ctx
    policies = len(_sigil_policies())
    ctx.log("info", f"dlp-redaction active — mode {_mode()}, "
                    f"families {_cfg('families', 'secrets')}, "
                    f"per-NULL1 policies {policies} "
                    "(observe marks only; protect redacts secrets; "
                    "strict redacts + blocks dumps)")


def on_unload(ctx):
    global CTX
    CTX = None
    ctx.log("info", "dlp-redaction unloaded — input/output screening OFF")
