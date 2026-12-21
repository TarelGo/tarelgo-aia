# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — pride-call plugin v1.0.0 (Plugin API 2.x, official TarelGo Development pack).

The voice of the pride. "Call me as soon as you leave the meeting",
"Call and remind me to take the pills" — a phone call is the loudest
notification a Trail can fire, and it is a side effect ON A HUMAN.
pride-call wires
TTS + telephony behind five actions, with the HITL and the fuse in code:

  pc_call    outbound call with a text message (TwiML <Say>) or an
             audio_url (pre-recorded or pc_tts output). By default it
             DEFERS to a kernel approval and the tarelgo-pridecall-hitl
             background thread places the call the moment a human says
             approve — silence before the TTL is a REJECT (the kernel
             fail-safe, echoed here in the plugin). A daily limiter
             (pc_daily_call_limit) caps runaway loops: an agent that
             misunderstood its job must not robo-dial the world.
  pc_tts     synthesize text to an audio file: piper-bridge (local, no
             keys, returns a LAN audio_url), elevenlabs, openai,
             yandex-speechkit (Russia). One config key switches the
             provider, the kernel stays untouched — as per the spec:
             global by default, local via adapters.
  pc_play    play an audio_url on a live call (call_id).
  pc_hangup  hang a live call up (call_id).
  pc_status  calls today vs the limit, pending deferred calls, stats.

Telephony adapters: twilio (full: TwiML Say/Play, hangup, status),
voximplant and zadarma (RFC signature, hashlib) — working templates to
tune for your account, sip-webhook — a universal POST {to, from, message,
audio_url} to your SIP gateway. Phone numbers NEVER hit the audit trail in full —
mask_phone leaves the country code and the last 4 digits.

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO             the brand hub (log tag, event namespace custom.
                      tarelgo.pridecall.*, the HITL thread, the audit)
  TARELGO_CALL_STAMP  "tarelgo:pride-call:v1" — the greppable stamp on
                      every approval card and audit line

The intended Trail (see examples/trail.pride-call.json):

    pc_status (fuse check) -> wait_approval -> pc_call (hitl=true)
    -> the card lands in MAX/WhatsApp/WeChat, approve -> the phone rings

The plugin ships disabled (default_on: false), needs zero extra
dependencies inside the kernel (all network via ctx.http), and refuses
loudly instead of dialing when the human has not approved, the day's
limit is spent, or the provider secrets are missing.
"""
from __future__ import annotations

import base64
import hashlib
import re
import json
import threading
import time

PLUGIN_NAME = "pride-call"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_CALL_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

TEL_PROVIDERS = ("twilio", "voximplant", "zadarma", "sip-webhook")
TTS_PROVIDERS = ("none", "piper-bridge", "elevenlabs", "openai", "yandex-speechkit")
MESSAGE_MAX = 1200
AUDIO_B64_MAX = 8_000_000
HITL_POLL_MIN_S = 5
HITL_TTL_MIN_H, HITL_TTL_MAX_H = 1, 168
DAY_KEY = "%Y-%m-%d"  # UTC day for the limiter


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _as_bool(value, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def mask_phone(phone: str) -> str:
    """+74951234567 -> +7•••4567 — the audit trail never sees a full number."""
    p = str(phone or "").strip()
    if len(p) <= 4:
        return p
    tail = p[-4:]
    head = p[0] if p.startswith("+") else ""
    return f"{head}{p[1:3]}•••{tail}" if head else f"•••{tail}"


def _mask_message(msg: str) -> str:
    return _clip(msg, 120)


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """TarelGo brand hub: kernel context, brand constants, the HITL thread,
    the daily-call fuse, the deferred-call store and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.pridecall"   # custom.tarelgo.pridecall.*
        self.log_tag = f"[{BRAND}:{plugin}]"          # [tarelgo:pride-call]
        self.thread_name = f"{BRAND}-pridecall-hitl"  # tarelgo-pridecall-hitl
        self.stop = threading.Event()
        self.thread = None
        self.ops: dict = {}                           # approval id -> stored call
        self.stats = {"placed": 0, "deferred": 0, "executed": 0, "rejected": 0,
                      "tts": 0, "hangup": 0, "play": 0, "refused": 0, "errors": 0}

    # -- lifecycle -----------------------------------------------------------
    def bind(self, ctx) -> None:
        self.ctx = ctx

    # -- kernel accessors ------------------------------------------------------
    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_bool(self, key: str, default: bool = False) -> bool:
        return _as_bool(self.cfg(key, "true" if default else ""), default)

    def cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(float(self.cfg(key, str(default))))
        except Exception:  # noqa: BLE001
            value = default
        return max(lo, min(hi, value))

    def secret(self, key: str) -> str:
        try:
            return self.ctx.secret(key)
        except Exception as exc:  # noqa: BLE001 — a missing secret is a clean refusal
            raise PermissionError(f"unset secret: {key}") from exc

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_CALL_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}",
                                    _clip_obj(data, 6000))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass

    # -- stores ------------------------------------------------------------------
    def load_stores(self) -> None:
        self.ops = self._read_json("ops.json", {})
        self.calls = self._read_json("calls.json", {})

    def _read_json(self, name: str, default):
        try:
            with open(self.ctx.data_path(name), encoding="utf-8") as fh:
                return json.load(fh) or default
        except Exception:  # noqa: BLE001
            return default

    def save_stores(self) -> None:
        try:
            with open(self.ctx.data_path("ops.json"), "w", encoding="utf-8") as fh:
                json.dump(self.ops, fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        try:
            with open(self.ctx.data_path("calls.json"), "w", encoding="utf-8") as fh:
                json.dump(self.calls, fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass

    # -- the daily fuse -------------------------------------------------------
    def calls_today(self) -> int:
        return int(self.calls.get(time.strftime(DAY_KEY, time.gmtime()), 0))

    def fuse_check(self) -> None:
        limit = self.cfg_int("pc_daily_call_limit", 10, 0, 500)
        if limit and self.calls_today() >= limit:
            self.stats["refused"] += 1
            self.audit("call.refused", reason="daily limit reached",
                       placed_today=self.calls_today(), limit=limit)
            raise RuntimeError(
                f"daily call limit reached ({self.calls_today()}/{limit}) — "
                f"raise pc_daily_call_limit in the config if this is intended")
        if limit == 0:
            self.log("warn", "pc_daily_call_limit=0 — the fuse is OFF, beware")

    def fuse_fire(self) -> int:
        day = time.strftime(DAY_KEY, time.gmtime())
        self.calls[day] = int(self.calls.get(day, 0)) + 1
        self.save_stores()
        return int(self.calls[day])


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Telephony adapters — one voice, several carriers
# ---------------------------------------------------------------------------
def _twiml_say(message: str, lang: str) -> str:
    safe = (message or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (f"<Response><Say xml:lang='{lang}'>{safe}</Say></Response>")


def _twiml_play(audio_url: str) -> str:
    return f"<Response><Play>{audio_url}</Play><Say>Goodbye.</Say></Response>"


def _twilio_auth() -> str:
    sid = TARELGO.secret("twilio_account_sid")
    token = TARELGO.secret("twilio_auth_token")
    raw = f"{sid}:{token}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def _place_call_twilio(to: str, audio_url: str, message: str) -> dict:
    sid = TARELGO.secret("twilio_account_sid")
    lang = TARELGO.cfg("pc_tts_lang", "ru-RU")
    twiml = _twiml_say(message, lang) if message else _twiml_play(audio_url)
    form = f"To={to}&From={TARELGO.cfg('pc_caller_id')}&Twiml={twiml}"
    resp = TARELGO.ctx.http(
        "POST", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": _twilio_auth()},
        body=form, timeout=20)
    _ok(resp, "twilio")
    data = json.loads(resp.get("text") or "{}")
    return {"call_id": data.get("sid"), "provider": "twilio", "status": data.get("status")}


def _place_call_voximplant(to: str, audio_url: str, message: str) -> dict:
    acc = TARELGO.secret("voximplant_account_id")
    key = TARELGO.secret("voximplant_api_key")
    body = {"account_id": acc, "api_key": key, "rule_id": to,
            "script_text": (f"say('{_clip(message, 400)}');" if message
                            else f"play('{_clip(audio_url, 400)}');")}
    resp = TARELGO.ctx.http(
        "POST", "https://api.voximplant.com/platform_api/StartScenarios",
        headers={"Content-Type": "application/json"},
        body=json.dumps(body), timeout=20)
    _ok(resp, "voximplant")
    return {"call_id": (json.loads(resp.get("text") or "{}") or {}).get("result"),
            "provider": "voximplant", "note": "template adapter — tune rule_id/scenario in your account"}


def _zadarma_sign(params: dict) -> str:
    """Zadarma: header = key:md5(base64(md5(sorted_params_str)))."""
    secret = TARELGO.secret("zadarma_secret")
    key = TARELGO.secret("zadarma_key")
    raw = "".join(f"{k}={v}" for k, v in sorted(params.items()))
    # the Zadarma protocol itself mandates this double-MD5 signature;
    # it is a wire format, not a security primitive
    inner = hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()
    outer = hashlib.md5(base64.b64encode(inner.encode()).decode().encode(),
                        usedforsecurity=False).hexdigest()
    return key, outer


def _place_call_zadarma(to: str, audio_url: str, message: str) -> dict:
    params = {"v": 1, "api_method": "telephony/call", "from": TARELGO.cfg("pc_caller_id"),
              "to": to, "message": _clip(message or audio_url, 300)}
    key, sign = _zadarma_sign(params)
    resp = TARELGO.ctx.http(
        "POST", "https://api.zadarma.com/v1/telephony/call",
        headers={"Content-Type": "application/json", "Authorization": f"{key}:{sign}"},
        body=json.dumps(params), timeout=20)
    _ok(resp, "zadarma")
    return {"call_id": (json.loads(resp.get("text") or "{}") or {}).get("id"),
            "provider": "zadarma", "note": "template adapter — tune the PBX scenario"}


def _place_call_sip(to: str, audio_url: str, message: str) -> dict:
    url = TARELGO.cfg("pc_sip_webhook_url")
    if not url:
        raise RuntimeError("pc_tel_provider=sip-webhook needs pc_sip_webhook_url in the config")
    headers = {"Content-Type": "application/json"}
    try:
        headers["Authorization"] = "Bearer " + TARELGO.secret("sip_webhook_token")
    except PermissionError:
        pass  # the token is optional for a LAN webhook
    body = {"to": to, "from": TARELGO.cfg("pc_caller_id"),
            "message": _clip(message, MESSAGE_MAX), "audio_url": audio_url,
            "lang": TARELGO.cfg("pc_tts_lang", "ru-RU")}
    resp = TARELGO.ctx.http("POST", url, headers=headers,
                            body=json.dumps(body), timeout=20)
    _ok(resp, "sip-webhook")
    data = {}
    try:
        data = json.loads(resp.get("text") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {"call_id": data.get("call_id"), "provider": "sip-webhook"}


def _ok(resp: dict, what: str) -> None:
    if not resp.get("ok"):
        TARELGO.stats["errors"] += 1
        raise RuntimeError(f"{what} -> HTTP {resp.get('status')} "
                           f"{_clip(resp.get('error') or resp.get('text'), 200)}")


def place_call(provider: str, to: str, audio_url: str, message: str) -> dict:
    if provider == "twilio":
        return _place_call_twilio(to, audio_url, message)
    if provider == "voximplant":
        return _place_call_voximplant(to, audio_url, message)
    if provider == "zadarma":
        return _place_call_zadarma(to, audio_url, message)
    if provider == "sip-webhook":
        return _place_call_sip(to, audio_url, message)
    raise RuntimeError(f"unknown telephony provider {provider} "
                       f"(one of: {', '.join(TEL_PROVIDERS)})")


def _twilio_live(call_id: str, twiml: str | None = None, hangup: bool = False) -> dict:
    sid = TARELGO.secret("twilio_account_sid")
    form = f"Status=completed" if hangup else f"Twiml={twiml}"
    resp = TARELGO.ctx.http(
        "POST", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls/{call_id}.json",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": _twilio_auth()},
        body=form, timeout=20)
    _ok(resp, "twilio live-call")
    return json.loads(resp.get("text") or "{}")


# ---------------------------------------------------------------------------
# TTS adapters
# ---------------------------------------------------------------------------
def _tts_piper_bridge(text: str, voice: str) -> dict:
    base = TARELGO.cfg("pc_tts_bridge_url", "http://127.0.0.1:8796").rstrip("/")
    resp = TARELGO.ctx.http("POST", f"{base}/tts", headers={"Content-Type": "application/json"},
                            body=json.dumps({"text": _clip(text, MESSAGE_MAX), "voice": voice,
                                             "lang": TARELGO.cfg("pc_tts_lang", "ru-RU")}),
                            timeout=30)
    _ok(resp, "piper-bridge")
    data = json.loads(resp.get("text") or "{}")
    return {"provider": "piper-bridge", "audio_url": data.get("audio_url"),
            "bytes": data.get("bytes"), "note": "LAN url — the telephony host must reach it"}


def _tts_elevenlabs(text: str, voice: str) -> dict:
    key = TARELGO.secret("elevenlabs_key")
    voice = voice or "21m00Tcm4TlvDq8ikWAM"  # the house default (Rachel)
    resp = TARELGO.ctx.http(
        "POST", f"https://api.elevenlabs.io/v1/text-to-speech/{voice}",
        headers={"Content-Type": "application/json", "xi-api-key": key},
        body=json.dumps({"text": _clip(text, MESSAGE_MAX),
                         "model_id": "eleven_multilingual_v2"}),
        timeout=60)
    _ok(resp, "elevenlabs")
    audio = resp.get("text") or ""
    return _save_audio("elevenlabs", audio)


def _tts_openai(text: str, voice: str) -> dict:
    key = TARELGO.secret("pridecall_openai_key")
    resp = TARELGO.ctx.http(
        "POST", "https://api.openai.com/v1/audio/speech",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        body=json.dumps({"model": "gpt-4o-mini-tts", "voice": voice or "alloy",
                         "input": _clip(text, MESSAGE_MAX)}),
        timeout=60)
    _ok(resp, "openai")
    return _save_audio("openai", resp.get("text") or "")


def _tts_yandex(text: str, voice: str) -> dict:
    key = TARELGO.secret("yandex_speechkit_api_key")
    folder = TARELGO.secret("yandex_folder_id")
    resp = TARELGO.ctx.http(
        "POST", "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize",
        headers={"Authorization": f"Api-Key {key}"},
        body=f"text={_clip(text, MESSAGE_MAX)}&lang={TARELGO.cfg('pc_tts_lang', 'ru-RU')}"
             f"&folderId={folder}&voice={voice or 'filipp'}&format=lpcm&sampleRateHertz=48000",
        timeout=60)
    _ok(resp, "yandex-speechkit")
    return _save_audio("yandex-speechkit", resp.get("text") or "")


def _save_audio(provider: str, audio_b64_or_text: str) -> dict:
    """Provider audio arrives as bytes-in-text (mocked in tests); store it in
    the plugin data dir and hand back the path — the Trail decides what to do."""
    if len(audio_b64_or_text) > AUDIO_B64_MAX:
        raise RuntimeError("audio too large to store — shorten the message")
    path = TARELGO.ctx.data_path(f"audio/{int(time.time())}-{provider}.wav")
    try:
        with open(path, "wb") as fh:
            fh.write(audio_b64_or_text.encode("latin-1", "ignore"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"cannot store audio: {exc}") from exc
    return {"provider": provider, "path": path, "bytes": len(audio_b64_or_text),
            "note": "audio stored in the plugin data dir; feed the path to your telephony host"}


# ---------------------------------------------------------------------------
# Deferred calls — execute-on-approve (the github-bridge pattern, again)
# ---------------------------------------------------------------------------
def defer_call(params: dict, summary: str) -> tuple:
    try:
        aid = TARELGO.ctx.approval_request(
            f"{TARELGO_CALL_STAMP} pc_call: {summary}",
            ttl_hours=TARELGO.cfg_int("pc_hitl_ttl_hours", 24, HITL_TTL_MIN_H, HITL_TTL_MAX_H))
    except Exception as exc:  # noqa: BLE001
        return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
    ttl_h = TARELGO.cfg_int("pc_hitl_ttl_hours", 24, HITL_TTL_MIN_H, HITL_TTL_MAX_H)
    TARELGO.ops[str(aid)] = {"params": params, "summary": _clip(summary, 300),
                             "ts": time.time(), "expires": time.time() + ttl_h * 3600,
                             "stamp": TARELGO_CALL_STAMP}
    TARELGO.save_stores()
    TARELGO.stats["deferred"] += 1
    TARELGO.audit("call.pending", to=mask_phone(params.get("to")),
                  summary=_clip(summary, 120), approval=aid)
    TARELGO.emit("call.pending", {"approval": aid, "to": mask_phone(params.get("to"))})
    return True, {"deferred": True, "approval_id": aid, "summary": summary,
                  "note": (f"HITL: approval #{aid} created — the call places itself on "
                           f"'approve' (tarelgo-pridecall-hitl); silence before the TTL "
                           f"is a REJECT")}


def _execute_call(op: dict) -> dict:
    params = op.get("params") or {}
    provider = TARELGO.cfg("pc_tel_provider", "twilio")
    result = place_call(provider, params.get("to"), params.get("audio_url"),
                        params.get("message"))
    TARELGO.fuse_fire()
    return result


def _hitl_tick() -> None:
    """One pass of the tarelgo-pridecall-hitl thread: place approved calls,
    drop rejected and expired ones. Silence before the TTL is a REJECT."""
    now = time.time()
    for aid, op in list(TARELGO.ops.items()):
        try:
            verdict = str(TARELGO.ctx.approval_result(int(aid)) or "").strip().lower()
        except Exception:  # noqa: BLE001
            verdict = ""
        if verdict in ("approved", "approve", "ok"):
            try:
                result = _execute_call(op)
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["executed"] += 1
                TARELGO.stats["placed"] += 1
                TARELGO.audit("call.executed", to=mask_phone(op["params"].get("to")),
                              approval=aid, call_id=result.get("call_id"))
                TARELGO.emit("call.executed", {"approval": aid,
                                               "call_id": result.get("call_id")})
            except Exception as exc:  # noqa: BLE001
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["errors"] += 1
                TARELGO.audit("call.failed", approval=aid, error=_clip(str(exc), 200))
        elif verdict in ("rejected", "reject", "denied") or \
                (verdict in ("pending", "") and now > op["expires"]):
            TARELGO.ops.pop(aid, None)
            TARELGO.save_stores()
            TARELGO.stats["rejected"] += 1
            by_human = verdict in ("rejected", "reject", "denied")
            reason = "human rejected" if by_human else "TTL silence (fail-safe)"
            TARELGO.audit("deferred.rejected", approval=aid, reason=reason,
                          to=mask_phone(op["params"].get("to")))
            TARELGO.emit("call.rejected", {"approval": aid, "reason": reason})


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.wait(interval):
        try:
            fn()
        except Exception:  # noqa: BLE001 — the thread must never die
            pass


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def pc_call(params, run_ctx=None):
    to = str(params.get("to") or "").strip()
    message = str(params.get("message") or "").strip()
    audio_url = str(params.get("audio_url") or "").strip()
    if not to:
        return False, "pc_call needs params.to (E.164 phone number)"
    if not message and not audio_url:
        return False, "pc_call needs params.message (text) or params.audio_url"
    if len(message) > MESSAGE_MAX:
        return False, f"message longer than {MESSAGE_MAX} chars — split the call or use pc_tts"
    try:
        TARELGO.fuse_check()
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    if TARELGO.cfg_bool("pc_hitl_calls", True) and _as_bool(params.get("hitl"), True):
        return defer_call({"to": to, "message": message, "audio_url": audio_url},
                          f"call {mask_phone(to)}: {_mask_message(message or audio_url)}")
    try:
        result = _execute_call({"params": {"to": to, "message": message, "audio_url": audio_url}})
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["placed"] += 1
    TARELGO.audit("call.placed", to=mask_phone(to), call_id=result.get("call_id"),
                  provider=result.get("provider"))
    return True, result


def pc_tts(params, run_ctx=None):
    text = str(params.get("text") or "").strip()
    if not text:
        return False, "pc_tts needs params.text"
    provider = TARELGO.cfg("pc_tts_provider", "none")
    if provider == "none":
        return False, ("pc_tts_provider=none — pick a TTS provider "
                       "(piper-bridge | elevenlabs | openai | yandex-speechkit)")
    if len(text) > MESSAGE_MAX:
        return False, f"text longer than {MESSAGE_MAX} chars — split it"
    voice = TARELGO.cfg("pc_tts_voice")
    try:
        if provider == "piper-bridge":
            result = _tts_piper_bridge(text, voice)
        elif provider == "elevenlabs":
            result = _tts_elevenlabs(text, voice)
        elif provider == "openai":
            result = _tts_openai(text, voice)
        elif provider == "yandex-speechkit":
            result = _tts_yandex(text, voice)
        else:
            return False, f"unknown TTS provider {provider}"
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["tts"] += 1
    TARELGO.audit("tts.done", provider=provider, chars=len(text))
    TARELGO.emit("tts", {"provider": provider, "chars": len(text)})
    return True, result


def pc_play(params, run_ctx=None):
    call_id = str(params.get("call_id") or "").strip()
    audio_url = str(params.get("audio_url") or "").strip()
    if not call_id or not audio_url:
        return False, "pc_play needs params.call_id and params.audio_url"
    provider = TARELGO.cfg("pc_tel_provider", "twilio")
    try:
        if provider == "twilio":
            data = _twilio_live(call_id, twiml=_twiml_play(audio_url))
        elif provider == "sip-webhook":
            url = TARELGO.cfg("pc_sip_webhook_url")
            if not url:
                raise RuntimeError("sip-webhook needs pc_sip_webhook_url in the config")
            resp = TARELGO.ctx.http("POST", url, headers={"Content-Type": "application/json"},
                                    body=json.dumps({"op": "play", "call_id": call_id,
                                                     "audio_url": audio_url}), timeout=20)
            _ok(resp, "sip-webhook play")
            data = {}
        else:
            return False, (f"pc_play is wired for twilio and sip-webhook; for {provider} "
                           f"place a new pc_call with the audio_url")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["play"] += 1
    TARELGO.audit("call.play", call_id=call_id)
    return True, {"call_id": call_id, "playing": audio_url, "status": data.get("status")}


def pc_hangup(params, run_ctx=None):
    call_id = str(params.get("call_id") or "").strip()
    if not call_id:
        return False, "pc_hangup needs params.call_id"
    provider = TARELGO.cfg("pc_tel_provider", "twilio")
    try:
        if provider == "twilio":
            data = _twilio_live(call_id, hangup=True)
        elif provider == "sip-webhook":
            url = TARELGO.cfg("pc_sip_webhook_url")
            if not url:
                raise RuntimeError("sip-webhook needs pc_sip_webhook_url in the config")
            resp = TARELGO.ctx.http("POST", url, headers={"Content-Type": "application/json"},
                                    body=json.dumps({"op": "hangup", "call_id": call_id}),
                                    timeout=20)
            _ok(resp, "sip-webhook hangup")
            data = {}
        else:
            return False, (f"pc_hangup is wired for twilio and sip-webhook; for {provider} "
                           f"hang up from the provider console")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["hangup"] += 1
    TARELGO.audit("call.hangup", call_id=call_id)
    return True, {"call_id": call_id, "status": data.get("status", "completed")}


def pc_status(params, run_ctx=None):
    limit = TARELGO.cfg_int("pc_daily_call_limit", 10, 0, 500)
    today = TARELGO.calls_today()
    pending = [{"approval": aid, "summary": op.get("summary"),
                "expires_in_s": max(0, int(op["expires"] - time.time()))}
               for aid, op in TARELGO.ops.items()]
    card = {
        "provider": TARELGO.cfg("pc_tel_provider", "twilio"),
        "tts_provider": TARELGO.cfg("pc_tts_provider", "none"),
        "calls_today": today,
        "daily_limit": limit or None,
        "calls_left": max(0, limit - today) if limit else None,
        "pending_deferred": pending,
        "stats": TARELGO.stats,
        "stamp": TARELGO_CALL_STAMP,
    }
    TARELGO.audit("status.read")
    return True, card


# ---------------------------------------------------------------------------
# The local Piper TTS sidecar (`python main.py serve-tts`) — optional
# ---------------------------------------------------------------------------
def serve_tts(host: str = "127.0.0.1", port: int = 8796) -> None:
    try:
        from fastapi import FastAPI
        import uvicorn
    except ImportError:
        raise SystemExit("tts bridge needs fastapi + uvicorn + piper-tts — "
                         "pip install -r requirements-bridge.txt")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} tts-bridge", version=PLUGIN_VERSION)

    @app.get("/health")
    def health():
        return {"ok": True, "plugin": PLUGIN_NAME, "brand": BRAND, "tts": "piper"}

    @app.post("/tts")
    def tts(payload: dict):
        import subprocess, tempfile, os
        text = (payload.get("text") or "").strip()
        if not text:
            raise SystemError("text required")
        voice = str(payload.get("voice") or "ru_RU-irina-medium")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", voice):
            raise SystemError("voice must match [A-Za-z0-9._-]{1,64}")
        out = os.path.join(tempfile.gettempdir(), f"tarelgo-tts-{int(time.time())}.wav")
        subprocess.run(["piper", "--model", f"{voice}.onnx", "--output_file", out],
                       input=text.encode(), check=True, timeout=120)
        url = f"http://{host}:{port}/audio/{os.path.basename(out)}"
        return {"audio_url": url, "bytes": os.path.getsize(out)}
    uvicorn.run(app, host=host, port=port, log_level="info")


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.load_stores()
    interval = max(HITL_POLL_MIN_S,
                   TARELGO.cfg_int("pc_hitl_poll_interval", 20, HITL_POLL_MIN_S, 600))
    TARELGO.thread = threading.Thread(target=_loop, args=(interval, _hitl_tick),
                                      name=TARELGO.thread_name, daemon=True)
    TARELGO.thread.start()
    limit = TARELGO.cfg_int("pc_daily_call_limit", 10, 0, 500)
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — tel "
                    f"{TARELGO.cfg('pc_tel_provider', 'twilio')}, tts "
                    f"{TARELGO.cfg('pc_tts_provider', 'none')}, fuse {limit} calls/day, "
                    f"deferred queue {len(TARELGO.ops)} op(s), HITL poll {interval:.0f}s")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
