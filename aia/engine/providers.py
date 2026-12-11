"""TarelGo AIA — LLM provider OR-chain.

Providers are tried in PROVIDER_ORDER until one answers (OR semantics:
"try until first success"). All three free tiers are supported:
Gemini API, Groq, OpenRouter (:free models). No SDKs, plain httpx.

v0.4.2: the per-provider model and key can be overridden at runtime from
the Settings page (kv store: llm_<name>_model plain, llm_<name>_key
Fernet-encrypted; the override wins over .env, no restart needed). The
call timeout is LLM_TIMEOUT_SEC (default 120s — gemini-flash-latest
regularly thinks for over a minute) with the same Settings-page override.
"""
import time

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
    (model plain, key decrypted). Returns {} for unknown providers."""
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
    except Exception:  # noqa: BLE001 — fall back to the .env values
        pass
    return conf


def timeout() -> float:
    """Public alias — the effective LLM call timeout in seconds."""
    return _timeout()


def _rough_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _call_gemini(key, model, base, system, prompt):
    url = f"{base}/v1beta/models/{model}:generateContent?key={key}"
    contents = [{"parts": [{"text": prompt}], "role": "user"}]
    body = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    with httpx.Client(timeout=_timeout()) as c:
        r = c.post(url, json=body)
        r.raise_for_status()
        data = r.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        return text, int(usage.get("totalTokenCount", _rough_tokens(text) * 2))


def _call_openai_compatible(key, model, base, system, prompt):
    url = f"{base}/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {key}"}
    msgs = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    with httpx.Client(timeout=_timeout()) as c:
        r = c.post(url, headers=headers, json={"model": model, "messages": msgs})
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        return text, int(usage.get("total_tokens", _rough_tokens(text) * 2))


def _call_openrouter(key, model, base, system, prompt):
    url = f"{base}/api/v1/chat/completions"
    headers = {"Authorization": f"Bearer {key}"}
    msgs = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    with httpx.Client(timeout=_timeout()) as c:
        r = c.post(
            url,
            headers=headers,
            json={"model": model, "messages": msgs},
        )
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        return text, int(usage.get("total_tokens", _rough_tokens(text) * 2))


def available_providers():
    out = []
    for name in config.PROVIDER_ORDER:
        if conf_for(name).get("key"):
            out.append(name)
    return out


def ask(prompt: str, system: str = "") -> tuple[str, list, int]:
    """Ask the provider chain. Returns (text, provider_trace, tokens_used).

    Never raises: on total failure returns empty text with a trace of errors
    so the caller can log and degrade gracefully.
    """
    trace = []
    tokens = 0
    for name in available_providers():
        p = conf_for(name)
        t0 = time.time()
        try:
            if name == "gemini":
                text, used = _call_gemini(p["key"], p["model"], p["base"], system, prompt)
            elif name == "groq":
                text, used = _call_openai_compatible(p["key"], p["model"], p["base"], system, prompt)
            else:
                text, used = _call_openrouter(p["key"], p["model"], p["base"], system, prompt)
            tokens += used
            trace.append({"provider": name, "ok": True, "ms": int((time.time() - t0) * 1000), "tokens": used})
            return text, trace, tokens
        except Exception as exc:  # noqa: BLE001 — chain must survive any provider error
            trace.append({"provider": name, "ok": False, "ms": int((time.time() - t0) * 1000),
                          "error": str(exc)[:200]})
    return "", trace, tokens
