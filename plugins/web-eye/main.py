# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — web-eye plugin v1.0.0 (Plugin API 2.x, official TarelGo Development pack).

The eyes and hands of the pride. Consumer actions — booking a table, a cart,
a government form, checking a receipt, comparing prices — rarely have a
public API: they live behind a browser. web-eye gives the agents a universal
way to SEE a page (screenshot -> OCR/Vision) and to TOUCH it (open, click,
fill, extract), without giving them an unconstrained browser.

  SEE    we_ocr / we_describe — the active vision provider reads an image:
         bridge-tesseract (no keys, via the local bridge), google-vision,
         yandex-vision, baidu-ocr — one config key (`we_provider`) switches
         the provider, the kernel stays untouched. Russia and China get
         separate adapters, as per the spec: global ones by default, local ones alongside.

  TOUCH  we_open / we_click / we_fill / we_extract — all browser ops ride a
         LOCAL Playwright bridge sidecar (`python main.py serve`,
         requirements-bridge.txt: fastapi + uvicorn + playwright). The
         plugin never talks to the raw web: the bridge keeps one browser
         session per page_id, takes screenshots, and does the clicking.

  SAFETY (fail-closed everywhere):
    - Domain allowlist (`we_domain_allowlist`, fnmatch globs against the
      URL host) — EMPTY means every browser op is refused. OCR/describe
      are not affected (they read images, not pages).
    - Form SUBMIT is a side effect: with we_hitl_forms=true (the default)
      we_click/we_fill with submit=true defer to a kernel approval and
      execute only on "approve" — the tarelgo-webeye-hitl background
      thread executes the stored op; silence before the TTL is a REJECT.
      Filling fields without submitting never needs the human.
    - Filled values NEVER hit the logs or the audit trail — field names
      and a count only. The bridge receives them in one ctx.http call.
    - Extracts are clipped to we_extract_max_chars with a [TRUNCATED]
      marker; pages do not leak into journals by default.

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO            the brand hub (log tag, event namespace custom.tarelgo.
                     webeye.*, the HITL thread, the JSONL audit trail)
  TARELGO_EYE_STAMP  "tarelgo:web-eye:v1" — the greppable stamp on every
                     deferred-op record and audit line

The intended Trail (see examples/trail.web-eye.json):

    we_open (url) -> we_extract (mode=text) -> [human reviews the page]
    -> wait_approval -> we_fill (fields..., submit=true, HITL gate)
    -> we_ocr (page_id) — the receipt, read back as proof

The plugin ships disabled (default_on: false — it rides with the main
repo's plugins/ folder), needs zero extra dependencies inside the kernel
(all network via ctx.http with the host allowlist), and refuses loudly
instead of misbehaving when the bridge is unreachable or a domain is not
on the allowlist.
"""
from __future__ import annotations

import fnmatch
import json
import threading
import time
from urllib.parse import urlparse

PLUGIN_NAME = "web-eye"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_EYE_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

EXTRACT_MAX = 20000
FIELD_MAX = 5000          # one filled value, clipped before it leaves
B64_WARN_BYTES = 100_000  # warn when the base64 image is huge
HITL_POLL_MIN_S = 5
HITL_TTL_MIN_H, HITL_TTL_MAX_H = 1, 168
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 3, 120

PROVIDERS = ("bridge-tesseract", "google-vision", "yandex-vision", "baidu-ocr")
# providers that can do more than OCR (labels/objects) for we_describe
DESCRIBE_FULL = {"google-vision"}

OCR_HOSTS = {
    "google-vision": "vision.googleapis.com",
    "yandex-vision": "vision.api.cloud.yandex.net",
    "baidu-ocr": "aip.baidubce.com",
}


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


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """Tarelgo brand hub: kernel context, brand constants, the HITL thread,
    the deferred-op store and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.webeye"       # custom.tarelgo.webeye.*
        self.log_tag = f"[{BRAND}:{plugin}]"           # [tarelgo:web-eye]
        self.thread_name = f"{BRAND}-webeye-hitl"      # tarelgo-webeye-hitl
        self.stop = threading.Event()
        self.thread = None
        self.ops: dict = {}                            # approval id -> stored op
        self.degraded = {"bridge": False}
        self.stats = {"open": 0, "click": 0, "fill": 0, "extract": 0,
                      "ocr": 0, "describe": 0, "deferred": 0, "executed": 0,
                      "rejected": 0, "refused": 0, "errors": 0}

    # -- lifecycle ----------------------------------------------------------
    def bind(self, ctx) -> None:
        self.ctx = ctx

    # -- kernel accessors ----------------------------------------------------
    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001 — config must never crash an action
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
                  "stamp": TARELGO_EYE_STAMP, "event": event}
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

    # -- stores ---------------------------------------------------------------
    def load_stores(self) -> None:
        try:
            with open(self.ctx.data_path("ops.json"), encoding="utf-8") as fh:
                self.ops = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            self.ops = {}

    def save_stores(self) -> None:
        try:
            with open(self.ctx.data_path("ops.json"), "w",
                      encoding="utf-8") as fh:
                json.dump(self.ops, fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass

    # -- bridge -----------------------------------------------------------------
    def bridge(self, path: str, payload: dict) -> dict:
        """One POST to the local Playwright bridge. Raises RuntimeError with a
        clean message when the sidecar is down (degraded)."""
        base = self.cfg("we_bridge_url", "http://127.0.0.1:8795").rstrip("/")
        headers = {"Content-Type": "application/json"}
        token = ""
        try:
            token = self.ctx.secret("webeye_bridge_token")
        except Exception:  # noqa: BLE001 — the token is optional for localhost
            token = ""
        if token:
            headers["X-Bridge-Token"] = token
        timeout = self.cfg_int("we_timeout_sec", 15, TIMEOUT_MIN_S, TIMEOUT_MAX_S)
        try:
            resp = self.ctx.http("POST", f"{base}{path}", headers=headers,
                                 body=json.dumps(payload), timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            self.degraded["bridge"] = True
            raise RuntimeError(f"bridge unreachable at {base} ({type(exc).__name__}) "
                               f"— start it: python main.py serve") from exc
        if not resp.get("ok"):
            raise RuntimeError(f"bridge {path} -> HTTP {resp.get('status')} "
                               f"{_clip(resp.get('error') or resp.get('text'), 200)}")
        try:
            return json.loads(resp.get("text") or "{}")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"bridge {path} returned non-JSON") from exc


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# The domain allowlist — fail-closed
# ---------------------------------------------------------------------------
def _allowlisted(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    raw = TARELGO.cfg("we_domain_allowlist", "")
    globs = [g.strip().lower() for g in raw.split(",") if g.strip()]
    if not globs:
        return False  # fail-closed: empty allowlist refuses everything
    return any(fnmatch.fnmatch(host, g) or fnmatch.fnmatch(host, f"*.{g}")
               for g in globs)


def _check_allowlist(url: str) -> None:
    if not _allowlisted(url):
        TARELGO.stats["refused"] += 1
        TARELGO.audit("browser.refused", url=_clip(url, 200),
                      reason="not in we_domain_allowlist (fail-closed)")
        raise PermissionError(
            f"refused: host of {url} is not in we_domain_allowlist — "
            f"add the domain globs to the plugin config (empty = refuse all)")


# ---------------------------------------------------------------------------
# Deferred ops — execute-on-approve (the github-bridge pattern, small)
# ---------------------------------------------------------------------------
def defer_op(kind: str, params: dict, summary: str) -> tuple:
    """Store the op, ask the kernel for an approval, return the deferred card."""
    try:
        aid = TARELGO.ctx.approval_request(
            f"{TARELGO_EYE_STAMP} {kind}: {summary}",
            ttl_hours=TARELGO.cfg_int("we_hitl_ttl_hours", 24,
                                      HITL_TTL_MIN_H, HITL_TTL_MAX_H))
    except Exception as exc:  # noqa: BLE001
        return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
    ttl_h = TARELGO.cfg_int("we_hitl_ttl_hours", 24, HITL_TTL_MIN_H, HITL_TTL_MAX_H)
    TARELGO.ops[str(aid)] = {
        "kind": kind, "params": params, "summary": _clip(summary, 300),
        "ts": time.time(), "expires": time.time() + ttl_h * 3600,
        "stamp": TARELGO_EYE_STAMP,
    }
    TARELGO.save_stores()
    TARELGO.stats["deferred"] += 1
    TARELGO.audit("deferred.pending", op=kind, approval=aid, summary=summary)
    TARELGO.emit("deferred.pending", {"op": kind, "approval": aid,
                                      "summary": _clip(summary, 200)})
    return True, {"deferred": True, "approval_id": aid, "op": kind,
                  "summary": summary,
                  "note": (f"HITL: approval #{aid} created for {kind} — it executes "
                           f"only on 'approve' (tarelgo-webeye-hitl); silence before "
                           f"the TTL is a REJECT")}


def _execute_op(op: dict) -> dict:
    kind, params = op["kind"], op.get("params") or {}
    if kind == "we_click":
        return _bridge_call("/click", {"page_id": params.get("page_id"),
                                       "selector": params.get("selector"),
                                       "text": params.get("text"),
                                       "submit": True})
    if kind == "we_fill":
        return _bridge_call("/fill", {"page_id": params.get("page_id"),
                                      "fields": params.get("fields") or {},
                                      "submit": True})
    raise RuntimeError(f"unknown deferred op {kind}")


def _hitl_tick() -> None:
    """One pass of the tarelgo-webeye-hitl thread: execute approved ops,
    drop rejected and expired ones. Silence before the TTL is a REJECT."""
    now = time.time()
    for aid, op in list(TARELGO.ops.items()):
        verdict = ""
        try:
            verdict = TARELGO.ctx.approval_result(int(aid)) or ""
        except Exception:  # noqa: BLE001
            verdict = ""
        low = str(verdict).strip().lower()
        if low in ("approved", "approve", "ok"):
            try:
                result = _execute_op(op)
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["executed"] += 1
                TARELGO.audit("deferred.executed", op=op["kind"], approval=aid,
                              result=_clip_obj(result, 400))
                TARELGO.emit("deferred.executed", {"op": op["kind"], "approval": aid})
            except Exception as exc:  # noqa: BLE001
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["errors"] += 1
                TARELGO.audit("deferred.failed", op=op["kind"], approval=aid,
                              error=_clip(str(exc), 200))
        elif low in ("rejected", "reject", "denied") or \
                (low in ("pending", "") and now > op["expires"]):
            TARELGO.ops.pop(aid, None)
            TARELGO.save_stores()
            TARELGO.stats["rejected"] += 1
            rejected_by_human = low in ("rejected", "reject", "denied")
            reason = "human rejected" if rejected_by_human else "TTL silence (fail-safe)"
            TARELGO.audit("deferred.rejected", op=op["kind"], approval=aid,
                          reason=reason)
            TARELGO.emit("deferred.rejected", {"op": op["kind"], "approval": aid,
                                               "reason": reason})


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.wait(interval):
        try:
            fn()
        except Exception:  # noqa: BLE001 — the thread must never die
            pass


def _hitl_wanted(params: dict) -> bool:
    return TARELGO.cfg_bool("we_hitl_forms", True) and \
        _as_bool(params.get("hitl"), True)


# ---------------------------------------------------------------------------
# Bridge helpers
# ---------------------------------------------------------------------------
def _bridge_call(path: str, payload: dict) -> dict:
    return TARELGO.bridge(path, payload)


def _require_page(params: dict) -> str:
    page_id = str(params.get("page_id") or "").strip()
    if not page_id:
        raise ValueError("needs params.page_id (from we_open)")
    return page_id


# ---------------------------------------------------------------------------
# Vision providers
# ---------------------------------------------------------------------------
def _provider() -> str:
    prov = TARELGO.cfg("we_provider", "bridge-tesseract")
    return prov if prov in PROVIDERS else "bridge-tesseract"


def _vision_ocr(params: dict) -> dict:
    prov = _provider()
    image_url = str(params.get("image_url") or "").strip()
    image_b64 = str(params.get("image_b64") or "").strip()
    page_id = str(params.get("page_id") or "").strip()
    if prov == "bridge-tesseract" or (not image_url and not image_b64 and page_id):
        payload = {"page_id": page_id} if page_id else {}
        if image_b64:
            if len(image_b64) > B64_WARN_BYTES:
                TARELGO.log("warn", f"image_b64 is large ({len(image_b64)} chars) — "
                                    f"prefer a bridge-side screenshot or image_url")
            payload["image_b64"] = image_b64
        if image_url:
            payload["image_url"] = image_url
        data = _bridge_call("/ocr", payload)
        return {"provider": prov, "text": _clip(data.get("text"), EXTRACT_MAX),
                "confidence": data.get("confidence")}
    if prov == "google-vision":
        key = TARELGO.secret("webeye_google_vision_key")
        body = {"requests": [{"image": ({"source": {"imageUri": image_url}}
                                       if image_url else
                                       {"content": image_b64.split(",")[-1]}),
                              "features": [{"type": "TEXT_DETECTION"}]}]}
        resp = TARELGO.ctx.http("POST", f"https://vision.googleapis.com/v1/images:annotate?key={key}",
                                headers={"Content-Type": "application/json"},
                                body=json.dumps(body),
                                timeout=TARELGO.cfg_int("we_timeout_sec", 15, TIMEOUT_MIN_S, TIMEOUT_MAX_S))
        _ok(resp, "google-vision")
        ann = (json.loads(resp.get("text") or "{}").get("responses") or [{}])[0]
        return {"provider": prov, "text": _clip(ann.get("fullTextAnnotation", {}).get("text", ""), EXTRACT_MAX)}
    if prov == "yandex-vision":
        key = TARELGO.secret("webeye_yandex_vision_key")
        body = {"analyzeSpecs": [{"content": (image_b64.split(",")[-1] if image_b64 else ""),
                                  "features": [{"type": "TEXT_DETECTION",
                                                "textDetectionConfig": {"languageCodes": ["ru", "en"]}}]}]}
        resp = TARELGO.ctx.http("POST", "https://vision.api.cloud.yandex.net/ai/vision/v1/batchAnalyze",
                                headers={"Content-Type": "application/json", "Authorization": f"Api-Key {key}"},
                                body=json.dumps(body),
                                timeout=TARELGO.cfg_int("we_timeout_sec", 15, TIMEOUT_MIN_S, TIMEOUT_MAX_S))
        _ok(resp, "yandex-vision")
        pages = (json.loads(resp.get("text") or "{}").get("results") or [{}])[0].get("results", [{}])
        text = " ".join(p.get("textDetection", {}).get("fullText", "") for p in pages)
        return {"provider": prov, "text": _clip(text, EXTRACT_MAX)}
    if prov == "baidu-ocr":
        ak = TARELGO.secret("webeye_baidu_ocr_api_key")
        sk = TARELGO.secret("webeye_baidu_ocr_secret_key")
        token_resp = TARELGO.ctx.http(
            "POST", f"https://aip.baidubce.com/oauth/2.0/token?grant_type=client_credentials"
                    f"&client_id={ak}&client_secret={sk}", timeout=15)
        _ok(token_resp, "baidu-ocr token")
        access_token = json.loads(token_resp.get("text") or "{}").get("access_token", "")
        image = image_b64.split(",")[-1]
        resp = TARELGO.ctx.http(
            "POST", f"https://aip.baidubce.com/rest/2.0/ocr/v1/general_basic?access_token={access_token}",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="image=" + image, timeout=TARELGO.cfg_int("we_timeout_sec", 15, TIMEOUT_MIN_S, TIMEOUT_MAX_S))
        _ok(resp, "baidu-ocr")
        words = json.loads(resp.get("text") or "{}").get("words_result", [])
        return {"provider": prov, "text": _clip("\n".join(w.get("words", "") for w in words), EXTRACT_MAX)}
    raise RuntimeError(f"unknown provider {prov}")


def _ok(resp: dict, what: str) -> None:
    if not resp.get("ok"):
        TARELGO.stats["errors"] += 1
        raise RuntimeError(f"{what} -> HTTP {resp.get('status')} "
                           f"{_clip(resp.get('error') or resp.get('text'), 200)}")


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def we_open(params, run_ctx=None):
    url = str(params.get("url") or "").strip()
    if not url:
        return False, "we_open needs params.url"
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        _check_allowlist(url)
    except PermissionError as exc:
        return False, str(exc)
    try:
        data = _bridge_call("/open", {"url": url,
                                      "timeout": TARELGO.cfg_int("we_timeout_sec", 15, TIMEOUT_MIN_S, TIMEOUT_MAX_S)})
    except RuntimeError as exc:
        return False, str(exc)
    TARELGO.degraded["bridge"] = False
    TARELGO.stats["open"] += 1
    card = {"page_id": data.get("page_id"), "title": _clip(data.get("title"), 200),
            "url": _clip(data.get("url") or url, 300), "stamp": TARELGO_EYE_STAMP}
    TARELGO.audit("browser.open", url=card["url"], page_id=card["page_id"])
    TARELGO.emit("open", card)
    return True, card


def we_click(params, run_ctx=None):
    page_id = _require_page(params)
    selector = str(params.get("selector") or "").strip()
    text = str(params.get("text") or "").strip()
    if not selector and not text:
        return False, "we_click needs params.selector (css) or params.text (button text)"
    submit = _as_bool(params.get("submit"), False)
    if submit and _hitl_wanted(params):
        target = selector or f"text='{text}'"
        return defer_op("we_click",
                        {"page_id": page_id, "selector": selector, "text": text},
                        f"click+submit on page {page_id}: {target}")
    try:
        data = _bridge_call("/click", {"page_id": page_id, "selector": selector,
                                       "text": text, "submit": submit})
    except RuntimeError as exc:
        return False, str(exc)
    TARELGO.stats["click"] += 1
    TARELGO.audit("browser.click", page_id=page_id, submit=submit)
    return True, {"page_id": page_id, "submit": submit, "clicked": data.get("clicked", True),
                  "navigation": data.get("navigation")}


def we_fill(params, run_ctx=None):
    page_id = _require_page(params)
    fields = params.get("fields")
    if not isinstance(fields, dict) or not fields:
        return False, "we_fill needs params.fields = {css_selector_or_name: value}"
    submit = _as_bool(params.get("submit"), False)
    clean = {str(k)[:200]: str(v)[:FIELD_MAX] for k, v in fields.items()}
    if submit and _hitl_wanted(params):
        names = ", ".join(sorted(clean.keys())[:6])
        more = "" if len(clean) <= 6 else f" (+{len(clean) - 6} more)"
        return defer_op("we_fill",
                        {"page_id": page_id, "fields": clean},
                        f"fill+submit on page {page_id}: fields {names}{more}")
    try:
        data = _bridge_call("/fill", {"page_id": page_id, "fields": clean,
                                      "submit": submit})
    except RuntimeError as exc:
        return False, str(exc)
    TARELGO.stats["fill"] += 1
    # values never hit the logs/audit — names and a count only
    TARELGO.audit("browser.fill", page_id=page_id, fields=len(clean),
                  names=sorted(clean.keys())[:10], submit=submit)
    TARELGO.emit("fill", {"page_id": page_id, "fields": len(clean), "submit": submit})
    return True, {"page_id": page_id, "filled": len(clean), "submit": submit,
                  "submitted": data.get("submitted", False),
                  "note": "values are not echoed back (and never logged)"}


def we_extract(params, run_ctx=None):
    page_id = _require_page(params)
    mode = str(params.get("mode") or "text").strip().lower()
    if mode not in ("text", "links", "table", "html"):
        mode = "text"
    limit = TARELGO.cfg_int("we_extract_max_chars", EXTRACT_MAX, 200, EXTRACT_MAX)
    try:
        data = _bridge_call("/extract", {"page_id": page_id, "mode": mode})
    except RuntimeError as exc:
        return False, str(exc)
    body = data.get("text") or data.get("items") or ""
    TARELGO.stats["extract"] += 1
    if isinstance(body, str) and len(body) > limit:
        body = body[:limit] + " … [TRUNCATED]"
    elif isinstance(body, list):
        body = body[: max(1, limit // 120)]
    TARELGO.audit("browser.extract", page_id=page_id, mode=mode,
                  chars=len(body) if isinstance(body, str) else len(body))
    TARELGO.emit("extract", {"page_id": page_id, "mode": mode})
    return True, {"page_id": page_id, "mode": mode, "result": body,
                  "title": _clip(data.get("title"), 200)}


def we_ocr(params, run_ctx=None):
    try:
        result = _vision_ocr(params)
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except RuntimeError as exc:
        return False, str(exc)
    except ValueError as exc:
        return False, str(exc)
    TARELGO.stats["ocr"] += 1
    TARELGO.audit("vision.ocr", provider=result.get("provider"),
                  chars=len(result.get("text") or ""))
    TARELGO.emit("vision", {"op": "ocr", "provider": result.get("provider")})
    return True, result


def we_describe(params, run_ctx=None):
    try:
        result = _vision_ocr(params)
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except RuntimeError as exc:
        return False, str(exc)
    except ValueError as exc:
        return False, str(exc)
    prov = result.get("provider")
    if prov not in DESCRIBE_FULL:
        result["labels"] = []
        result["note"] = (f"provider {prov} is OCR-only — we_describe returns the "
                          f"extracted text; set we_provider=google-vision for labels")
    TARELGO.stats["describe"] += 1
    TARELGO.audit("vision.describe", provider=prov)
    TARELGO.emit("vision", {"op": "describe", "provider": prov})
    return True, result


# ---------------------------------------------------------------------------
# The local Playwright bridge sidecar (`python main.py serve`)
# One browser session per page_id; the plugin talks to it over ctx.http.
# ---------------------------------------------------------------------------
def serve(host: str = "127.0.0.1", port: int = 8795) -> None:
    try:
        from fastapi import FastAPI
        import uvicorn
    except ImportError:
        raise SystemExit("bridge needs fastapi + uvicorn + playwright — "
                         "pip install -r requirements-bridge.txt && playwright install chromium")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} bridge", version=PLUGIN_VERSION)
    sessions: dict = {}

    def _sess(page_id: str):
        if page_id not in sessions:
            raise SystemError(f"unknown page_id {page_id} (session expired) — we_open again")
        return sessions[page_id]

    @app.get("/health")
    def health():
        return {"ok": True, "plugin": PLUGIN_NAME, "brand": BRAND,
                "sessions": len(sessions)}

    @app.post("/open")
    def open_(payload: dict):
        from playwright.sync_api import sync_playwright
        if not hasattr(open_, "_pw"):
            open_._pw = sync_playwright().start()
            open_._browser = open_._pw.chromium.launch(headless=True)
        page = open_._browser.new_page()
        page.goto(payload.get("url"), timeout=int(payload.get("timeout", 15)) * 1000)
        page_id = f"p{int(time.time() * 1000) % 10_000_000}"
        sessions[page_id] = page
        return {"page_id": page_id, "title": page.title(), "url": page.url}

    @app.post("/click")
    def click(payload: dict):
        page = _sess(payload.get("page_id"))
        sel = payload.get("selector")
        if not sel and payload.get("text"):
            sel = f"text={payload.get('text')}"
        el = page.locator(sel).first
        el.click()
        if payload.get("submit"):
            page.wait_for_load_state("networkidle", timeout=10_000)
        return {"clicked": True, "navigation": {"url": page.url, "title": page.title()}}

    @app.post("/fill")
    def fill(payload: dict):
        page = _sess(payload.get("page_id"))
        for name, value in (payload.get("fields") or {}).items():
            try:
                page.fill(name, str(value))
            except Exception:  # noqa: BLE001 — fall back to a name/label lookup
                page.locator(f"[name='{name}']").first.fill(str(value))
        if payload.get("submit"):
            page.keyboard.press("Enter")
            page.wait_for_load_state("networkidle", timeout=10_000)
        return {"filled": len(payload.get("fields") or {}), "submitted": bool(payload.get("submit")),
                "url": page.url}

    @app.post("/extract")
    def extract(payload: dict):
        page = _sess(payload.get("page_id"))
        mode = payload.get("mode", "text")
        if mode == "html":
            body = page.content()
        elif mode == "links":
            body = page.eval_on_selector_all("a[href]",
                                             "els => els.map(e => ({text: e.innerText.slice(0, 120), href: e.href}))")
        elif mode == "table":
            body = page.eval_on_selector_all("table",
                                             "els => els.map(e => e.innerText.slice(0, 4000))")
        else:
            body = page.inner_text("body")
        return {"title": page.title(), ("items" if isinstance(body, list) else "text"): body}

    @app.post("/ocr")
    def ocr(payload: dict):
        image_b64 = payload.get("image_b64")
        if not image_b64 and payload.get("page_id"):
            page = _sess(payload.get("page_id"))
            image_b64 = page.screenshot() and page.screenshot().hex()
        try:
            import pytesseract
            from PIL import Image
            import io, base64
            raw = base64.b64decode(image_b64)
            text = pytesseract.image_to_string(Image.open(io.BytesIO(raw)))
            return {"text": text, "confidence": None}
        except ImportError:
            raise SystemError("bridge-tesseract needs pytesseract + Pillow on the bridge host")
    uvicorn.run(app, host=host, port=port, log_level="info")


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.load_stores()
    interval = max(HITL_POLL_MIN_S,
                   TARELGO.cfg_int("we_hitl_poll_interval", 20, HITL_POLL_MIN_S, 600))
    TARELGO.thread = threading.Thread(target=_loop, args=(interval, _hitl_tick),
                                      name=TARELGO.thread_name, daemon=True)
    TARELGO.thread.start()
    pending = len(TARELGO.ops)
    allow = TARELGO.cfg("we_domain_allowlist", "")
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — 6 we_* actions active, "
                    f"provider {_provider()}, allowlist "
                    f"{'(' + str(len(allow.split(','))) + ' globs)' if allow else 'EMPTY (browser ops fail-closed)'}, "
                    f"deferred queue {pending} op(s), HITL poll {interval:.0f}s")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
