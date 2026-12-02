"""TarelGo AIA — LLM provider OR-chain.

Providers are tried in PROVIDER_ORDER until one answers (OR semantics:
"try until first success"). All three free tiers are supported:
Gemini API, Groq, OpenRouter (:free models). No SDKs, plain httpx.
"""
import time

import httpx

from .. import config

TIMEOUT = 60.0


def _rough_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _call_gemini(key, model, base, system, prompt):
    url = f"{base}/v1beta/models/{model}:generateContent?key={key}"
    contents = [{"parts": [{"text": prompt}], "role": "user"}]
    body = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    with httpx.Client(timeout=TIMEOUT) as c:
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
    with httpx.Client(timeout=TIMEOUT) as c:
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
    with httpx.Client(timeout=TIMEOUT) as c:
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
        p = config.PROVIDERS.get(name)
        if p and p["key"]:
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
        p = config.PROVIDERS[name]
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
