"""TarelGo AIA — LLM provider OR-chain.

Providers are tried in PROVIDER_ORDER until one answers (OR semantics:
"try until first success"). All three free tiers are supported:
Gemini API, Groq, OpenRouter (:free models). No SDKs, plain httpx.

v0.4.2: the per-provider model and key can be overridden at runtime from
the Settings page (kv store: llm_<name>_model plain, llm_<name>_key
Fernet-encrypted; the override wins over .env, no restart needed). The
call timeout is LLM_TIMEOUT_SEC (default 120s — gemini-flash-latest
regularly thinks for over a minute) with the same Settings-page override.

v0.7.0 (Plugin API 2.1): before walking the built-in OR-chain the kernel
runs the OPTIONAL `provider_select` hook chain. A router plugin (TarelGo
Ways) may MODIFY the payload with a complete dynamic provider spec —
{provider: {name, kind, base_url, model, key, timeout, params},
fallbacks: [...]} — and the kernel serves the call through it first,
fallback specs next, built-in providers last. The spec is validated
defensively (kind allowlist, https everywhere except loopback, clamped
timeout); a failed dynamic provider is just a trace line, the chain
continues. Internal security traffic (meta._internal) bypasses the hook
like every other decision point.

v1.8.2 (dragon-lamp): the chain grew a CN tier — DeepSeek, z.ai (GLM),
Qwen (DashScope), Moonshot (Kimi) — plus OpenAI and a universal CUSTOM
slot (any OpenAI-compatible base URL). Every OpenAI-flavored member is
dispatched by the CHAT_SUFFIX map below; gemini keeps its own flavor.
"""
import time
from urllib.parse import urlparse

import httpx

from .. import config


def _timeout() -> float:
    """Settings-page override (kv llm_timeout_sec, 10..600) wins over the
    .env value; both default to 120 seconds."""
    try:
        from .. import db  # late import: keeps providers importable standalone
        raw = db.kv_get("llm_timeout_sec", "").strip()
        if raw.isdigit():
            return float(max(10, min(600, int(raw))))
    except Exception:  # noqa: BLE001 — config must never crash on kv trouble
        pass
    return float(config.LLM_TIMEOUT_SEC)


def conf_for(name: str) -> dict:
    """Effective provider configuration: .env base + Settings-page overrides
    (model plain, key decrypted, v1.8.1: base URL validated+overridden).
    Returns {} for unknown providers."""
    base = config.PROVIDERS.get(name)
    if not base:
        return {}
    conf = dict(base)
    try:
        from .. import crypto, db  # late import, avoids import cycles
        model = db.kv_get(f"llm_{name}_model", "").strip()
        if model:
            conf["model"] = model[:120]
        enc = db.kv_get(f"llm_{name}_key", "")
        key = crypto.decrypt(enc) if enc else ""
        if key:
            conf["key"] = key
        # v1.8.1: the base URL is editable from the panel too — the welcome
        # tour makes the local host (Ollama / LM Studio / vLLM) the FIRST
        # thing an owner configures, no .env editing required. Validated
        # like every outbound door: https remote, plain http loopback only.
        raw_base = db.kv_get(f"llm_{name}_base", "").strip()
        if raw_base:
            good = valid_base(raw_base)
            if good:
                conf["base"] = good
    except Exception:  # noqa: BLE001 — fall back to the .env values
        pass
    return conf


def timeout() -> float:
    """Public alias — the effective LLM call timeout in seconds."""
    return _timeout()


def _rough_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _call_gemini(key, model, base, system, prompt, timeout=None):
    url = f"{base}/v1beta/models/{model}:generateContent?key={key}"
    contents = [{"parts": [{"text": prompt}], "role": "user"}]
    body = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    with httpx.Client(timeout=timeout if timeout else _timeout()) as c:
        r = c.post(url, json=body)
        r.raise_for_status()
        data = r.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        return text, int(usage.get("totalTokenCount", _rough_tokens(text) * 2))


ANTHROPIC_VERSION = "2023-06-01"

# v1.8.1 — provider base-URL validation (one door, every caller): the
# welcome tour and the Settings page let the owner type a base URL. https
# for anything remote; plain http only for loopback LLM servers; the cloud
# metadata endpoint is refused outright. Returns the cleaned base or None.
META_HOSTS = {"169.254.169.254", "metadata.google.internal"}
MAX_BASE_LEN = 200


def valid_base(url: str) -> str | None:
    base = (url or "").strip().rstrip("/")
    if not base or len(base) > MAX_BASE_LEN:
        return None
    try:
        parts = urlparse(base)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not host or host in META_HOSTS:
        return None
    if parts.scheme == "https":
        return base
    if parts.scheme == "http" and _loopback(host):
        return base
    return None


def _call_anthropic(key, model, base, system, prompt, timeout=None,
                    extra=None):
    """v0.7.0: the anthropic flavor for dynamic provider specs (the
    built-in OR-chain has no anthropic tier; Ways serves it via this
    path). max_tokens is REQUIRED by the messages API."""
    url = f"{base.rstrip('/')}/v1/messages"
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION,
               "content-type": "application/json"}
    body = {"model": model, "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}]}
    if system:
        body["system"] = system
    if isinstance(extra, dict):
        mt = extra.get("max_tokens")
        if isinstance(mt, (int, float)) and 1 <= int(mt) <= 8192:
            body["max_tokens"] = int(mt)
        for k in ("temperature", "top_p", "top_k"):
            if k in extra and isinstance(extra[k], (int, float)):
                body[k] = extra[k]
    with httpx.Client(timeout=timeout if timeout else _timeout()) as c:
        r = c.post(url, headers=headers, json=body)
        r.raise_for_status()
        data = r.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks
                       if isinstance(b, dict) and b.get("type") == "text")
        usage = data.get("usage", {})
        used = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
        return text, int(used or _rough_tokens(text) * 2)


def _call_openai_compatible(key, model, base, system, prompt, timeout=None,
                            extra=None, suffix="/openai/v1/chat/completions"):
    url = f"{base.rstrip('/')}{suffix}"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    msgs = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    body = {"model": model, "messages": msgs}
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(v, (str, int, float, bool)) and k != "model":
                body[k] = v
    with httpx.Client(timeout=timeout if timeout else _timeout()) as c:
        r = c.post(url, headers=headers, json=body)
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        return text, int(usage.get("total_tokens", _rough_tokens(text) * 2))


def _call_openrouter(key, model, base, system, prompt):
    return _call_openai_compatible(key, model, base, system, prompt,
                                   suffix="/api/v1/chat/completions")


# v1.8.2 — the chat-completions path per chain member. Every CN provider
# and the custom slot speak plain OpenAI (base already carries the version
# segment, so the suffix is just /chat/completions); groq / openrouter /
# local keep their historic shapes. An unknown name falls back to the
# openrouter shape (the v0.x behavior for late additions).
CHAT_SUFFIX = {
    "groq": "/openai/v1/chat/completions",
    "openrouter": "/api/v1/chat/completions",
    "local": "/v1/chat/completions",
    "deepseek": "/chat/completions",
    "zai": "/chat/completions",
    "qwen": "/chat/completions",
    "moonshot": "/chat/completions",
    "openai": "/chat/completions",
    "custom": "/chat/completions",
}


def available_providers():
    """Providers that actually join the OR-chain right now: those with a
    key, plus key-less local servers (Ollama & co) once LOCAL_LLM_BASE_URL
    is set — the base URL is the configuration, no credential needed."""
    out = []
    for name in config.PROVIDER_ORDER:
        conf = conf_for(name)
        if conf.get("key") or (conf.get("no_key_required")
                               and conf.get("base") and conf.get("model")):
            out.append(name)
    return out


# ------------------------------------------------------- dynamic providers
# v0.7.0 (Plugin API 2.1): the provider_select hook may pin a complete
# provider spec for ONE call. The kernel validates it defensively — a bad
# spec is ignored (the built-in chain answers), never trusted blindly.
DYNAMIC_KINDS = ("openai", "gemini", "anthropic")
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _loopback(host: str) -> bool:
    return host.lower().rstrip(".") in LOOPBACK_HOSTS


def dynamic_spec(payload_provider) -> dict | None:
    """Validate one provider spec from the provider_select payload.
    Returns a cleaned spec or None (garbage in = spec ignored)."""
    if not isinstance(payload_provider, dict):
        return None
    kind = payload_provider.get("kind")
    if kind not in DYNAMIC_KINDS:
        return None
    base = str(payload_provider.get("base_url") or "").strip().rstrip("/")
    try:
        parts = urlparse(base)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and _loopback(host):
        pass   # local LLM servers (Ollama / vLLM / LM Studio) stay plain http
    else:
        return None
    if not host or host == "169.254.169.254":
        return None   # cloud metadata endpoint — never
    model = str(payload_provider.get("model") or "").strip()
    if not model or len(model) > 120:
        return None
    try:
        timeout = float(payload_provider.get("timeout") or 0)
    except (TypeError, ValueError):
        timeout = 0
    timeout = min(max(timeout, 5.0), 300.0) if timeout else None
    params = payload_provider.get("params")
    clean_params = {}
    if isinstance(params, dict):
        for k, v in list(params.items())[:20]:
            # "model" is owned by the spec itself — a params smuggle is dropped
            if isinstance(k, str) and len(k) <= 40 and k != "model" and \
                    isinstance(v, (str, int, float, bool)):
                clean_params[str(k)] = v
    return {"name": str(payload_provider.get("name") or "dynamic")[:60],
            "kind": kind, "base": base, "model": model,
            "key": str(payload_provider.get("key") or "")[:2000],
            "timeout": timeout, "params": clean_params}


def dynamic_specs(payload: dict) -> list[dict]:
    """Cleaned (spec, *fallbacks) from one provider_select outcome payload.
    Max 4 attempts total (1 pinned + 3 fallbacks) — a router cannot turn
    one LLM call into a port scan."""
    if not isinstance(payload, dict):
        return []
    out = []
    first = dynamic_spec(payload.get("provider"))
    if first:
        out.append(first)
    fbs = payload.get("fallbacks")
    if isinstance(fbs, list):
        for fb in fbs[:3]:
            spec = dynamic_spec(fb)
            if spec and all(spec["base"] != s["base"] or
                            spec["model"] != s["model"] for s in out):
                out.append(spec)
    return out


def _call_dynamic(spec: dict, system: str, prompt: str) -> tuple[str, int]:
    if spec["kind"] == "gemini":
        return _call_gemini(spec["key"], spec["model"], spec["base"],
                            system, prompt, timeout=spec["timeout"])
    if spec["kind"] == "anthropic":
        return _call_anthropic(spec["key"], spec["model"], spec["base"],
                               system, prompt, timeout=spec["timeout"],
                               extra=spec["params"])
    return _call_openai_compatible(spec["key"], spec["model"], spec["base"],
                                   system, prompt, timeout=spec["timeout"],
                                   extra=spec["params"],
                                   suffix="/chat/completions")


def ask(prompt: str, system: str = "", meta: dict | None = None,
        untrusted: list | None = None) -> tuple[str, list, int]:
    """Ask the provider chain. Returns (text, provider_trace, tokens_used).

    Never raises: on total failure returns empty text with a trace of errors
    so the caller can log and degrade gracefully.

    v0.6.0 (API 2.0): the call is wrapped by the kernel security hook chain.
      - `untrusted` carries external-origin chunks (marked by the kernel, see
        aia/plugins/provenance.py); they are APPENDED to the prompt after the
        before_llm_call chain has had its say — a guard may wrap them into
        spotlighting delimiters (it sets part["wrapped"]=True and embeds the
        wrapped text itself), the raw v0.5.1 behavior is the no-plugin case.
      - `meta` rides the hook payloads (run/agent ids, source).
      - `meta["_internal"]=True` marks the kernel's OWN security traffic
        (e.g. the LLM judge): those calls bypass the chain entirely — a
        guard must never recurse into itself.
    """
    from ..plugins import events, hooks   # late import, cycle guard
    trace = []
    tokens = 0
    meta = dict(meta or {})
    internal = bool(meta.pop("_internal", False))
    untrusted = [dict(p) for p in (untrusted or []) if isinstance(p, dict)]

    if not internal:
        payload = {"prompt": prompt, "system": system,
                   "meta": {k: v for k, v in meta.items()
                            if not str(k).startswith("_")},
                   "untrusted": untrusted}
        res = hooks.run_chain("before_llm_call", payload)
        if res["verdict"] in (hooks.BLOCK, hooks.HALT):
            # an LLM call cannot pause for a human: halt degrades to block
            blocker = res.get("blocker", "")
            reason = res.get("reason", "") or "halt_for_approval"
            trace.append({"provider": "security", "ok": False, "ms": 0,
                          "error": f"{blocker}: {reason}"[:200]})
            return "", trace, 0
        payload = res["payload"]
        prompt = payload.get("prompt", prompt)
        system = payload.get("system", system)
        untrusted = payload.get("untrusted") or untrusted
        events.emit("llm.call.started",
                    {k: v for k, v in meta.items() if not str(k).startswith("_")})

    # assemble the final prompt: the admin-authored part + the untrusted
    # chunks. A guard replaces part["text"] with its wrapped (spotlighted)
    # version; with no guard the raw text lands here — exactly the v0.5.1
    # concatenation, byte for byte.
    final_prompt = prompt
    for part in untrusted:
        final_prompt += f"\n\n{part.get('text', '')}"

    # v0.7.0 (API 2.1): the router hook. A plugin (TarelGo Ways) may pin
    # dynamic provider specs — tried FIRST, built-in OR-chain stays the
    # last-resort fallback. No subscriber, no spec, internal traffic =>
    # this block is a no-op and the behavior is the pre-2.1 chain.
    dyn_specs: list[dict] = []
    if not internal:
        res = hooks.run_chain("provider_select",
                              {"meta": {k: v for k, v in meta.items()
                                        if not str(k).startswith("_")}})
        if res["verdict"] in (hooks.BLOCK, hooks.HALT):
            blocker = res.get("blocker", "")
            reason = res.get("reason", "") or "halt_for_approval"
            trace.append({"provider": "security", "ok": False, "ms": 0,
                          "error": f"{blocker}: {reason}"[:200]})
            return "", trace, 0
        dyn_specs = dynamic_specs(res.get("payload") or {})

    for spec in dyn_specs:
        t0 = time.time()
        try:
            text, used = _call_dynamic(spec, system, final_prompt)
            tokens += used
            trace.append({"provider": spec["name"], "ok": True,
                          "ms": int((time.time() - t0) * 1000),
                          "tokens": used})
            if not internal:
                res = hooks.run_chain("after_llm_call",
                                      {"text": text, "prompt": final_prompt,
                                       "system": system,
                                       "meta": {k: v for k, v in meta.items()
                                                if not str(k).startswith("_")}})
                if res["verdict"] == hooks.BLOCK:
                    blocker = res.get("blocker", "")
                    reason = res.get("reason", "")
                    trace.append({"provider": "security", "ok": False, "ms": 0,
                                  "error": f"{blocker}: {reason}"[:200]})
                    return "", trace, tokens
                text = res["payload"].get("text", text)
                events.emit("llm.call.finished",
                            {"provider": spec["name"], "tokens": used,
                             "ms": int((time.time() - t0) * 1000),
                             **{k: v for k, v in meta.items()
                                if not str(k).startswith("_")}})
            return text, trace, tokens
        except Exception as exc:  # noqa: BLE001 — a failed route is a trace line
            trace.append({"provider": spec["name"], "ok": False,
                          "ms": int((time.time() - t0) * 1000),
                          "error": str(exc)[:200]})

    for name in available_providers():
        p = conf_for(name)
        t0 = time.time()
        try:
            if name == "gemini":
                text, used = _call_gemini(p["key"], p["model"], p["base"], system, final_prompt)
            else:
                # one OpenAI-compatible walk for every other member — the
                # CHAT_SUFFIX map carries the historic per-provider shapes
                # (groq / openrouter / local) and the v1.8.2 CN tier + the
                # universal custom slot all at once.
                text, used = _call_openai_compatible(
                    p["key"], p["model"], p["base"], system, final_prompt,
                    suffix=CHAT_SUFFIX.get(name, "/api/v1/chat/completions"))
            tokens += used
            trace.append({"provider": name, "ok": True, "ms": int((time.time() - t0) * 1000), "tokens": used})
            if not internal:
                res = hooks.run_chain("after_llm_call",
                                      {"text": text, "prompt": final_prompt,
                                       "system": system,
                                       "meta": {k: v for k, v in meta.items()
                                                if not str(k).startswith("_")}})
                if res["verdict"] == hooks.BLOCK:
                    blocker = res.get("blocker", "")
                    reason = res.get("reason", "")
                    trace.append({"provider": "security", "ok": False, "ms": 0,
                                  "error": f"{blocker}: {reason}"[:200]})
                    return "", trace, tokens
                text = res["payload"].get("text", text)
                events.emit("llm.call.finished",
                            {"provider": name, "tokens": used,
                             "ms": int((time.time() - t0) * 1000),
                             **{k: v for k, v in meta.items()
                                if not str(k).startswith("_")}})
            return text, trace, tokens
        except Exception as exc:  # noqa: BLE001 — chain must survive any provider error
            trace.append({"provider": name, "ok": False, "ms": int((time.time() - t0) * 1000),
                          "error": str(exc)[:200]})
    if not internal:
        events.emit("llm.call.failed",
                    {"error": "all providers in the OR-chain failed",
                     **{k: v for k, v in meta.items()
                        if not str(k).startswith("_")}})
    return "", trace, tokens
