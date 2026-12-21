# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — scribe plugin v1.0.0 (Plugin API 2.x, free pack).

The notary of the pride. "Draft a loan self-ban application", "Fix errors
in a document", "Compile the match schedule as a PDF" — documents are how
the world admits the agent did its job. scribe keeps the paper trail:

  doc_generate_pdf   HTML -> PDF. Providers: `bridge` — the local WeasyPrint
                     sidecar (default, no cloud, no keys), `google-docs` and
                     `ms-graph` — templates around your account (create +
                     insert + export). The artifact is saved under the fs
                     jail (data/plugins/scribe/out/) and the PATH is
                     returned — the content rides no journal.
  doc_fill_template  {{var}} substitution (stdlib). Unfilled placeholders
                     are KEPT and warned (legal drafts must not silently
                     lose a field) unless sc_keep_unknown_vars=false.
  doc_edit_diff      unified diff of two versions (stdlib difflib) —
                     the correction card a human reviews before anything
                     is applied. Errors in a document are fixed via the diff,
                     never via a silent replacement.
  doc_export         hand the artifact to a channel (notify / courier) —
                     HITL-gated by default (execute-on-approve, the
                     tarelgo-scribe-hitl thread delivers on "approve",
                     silence before the TTL is a REJECT). channel=none
                     just files the artifact and needs no human.

Privacy, in code: document bodies never hit the logs or the audit trail —
the audit carries names, sizes and paths. Russian government templates
(loan self-ban, Gosuslugi) and Chinese government forms are separate
template folders (sc_template_dirs), not the kernel: one folder — one
template pack, the kernel stays untouched.

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO              the brand hub (log tag, event namespace custom.
                       tarelgo.scribe.*, the HITL thread, the audit)
  TARELGO_DOC_STAMP    "tarelgo:scribe:v1" — the greppable stamp on every
                       deferred export and audit line

The intended Trail (see examples/trail.scribe.json):

    doc_fill_template (the application template) -> doc_generate_pdf
    -> doc_edit_diff (what changed) -> wait_approval -> doc_export (notify)

The plugin ships disabled (default_on: false), needs zero extra
dependencies inside the kernel (all network via ctx.http), and refuses
loudly instead of misbehaving when the renderer is unreachable or the
artifact is too big.
"""
from __future__ import annotations

import base64
import difflib
import json
import re
import threading
import time

PLUGIN_NAME = "scribe"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_DOC_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-]+)\s*\}\}")
PROVIDERS = ("bridge", "google-docs", "ms-graph")
CHANNELS = ("none", "notify", "courier")
HTML_MAX = 200_000
TEXT_MAX = 100_000
DIFF_MAX = 20_000
HITL_POLL_MIN_S = 5
HITL_TTL_MIN_H, HITL_TTL_MAX_H = 1, 168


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


def _safe_name(name: str, suffix: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9_.\-]", "_", str(name or "artifact"))[:80]
    return f"{int(time.time())}-{base}{suffix}"


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """TarelGo brand hub: kernel context, brand constants, the HITL thread,
    the deferred-export store and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.scribe"   # custom.tarelgo.scribe.*
        self.log_tag = f"[{BRAND}:{plugin}]"       # [tarelgo:scribe]
        self.thread_name = f"{BRAND}-scribe-hitl"  # tarelgo-scribe-hitl
        self.stop = threading.Event()
        self.thread = None
        self.ops: dict = {}                        # approval id -> stored export
        self.stats = {"pdf": 0, "filled": 0, "diffs": 0, "deferred": 0,
                      "executed": 0, "rejected": 0, "filed": 0, "errors": 0}

    def bind(self, ctx) -> None:
        self.ctx = ctx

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
        except Exception as exc:  # noqa: BLE001
            raise PermissionError(f"unset secret: {key}") from exc

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_DOC_STAMP, "event": event}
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

    def save_artifact(self, name: str, data: bytes, suffix: str) -> dict:
        max_kb = self.cfg_int("sc_pdf_max_kb", 2048, 8, 65536)
        if len(data) > max_kb * 1024:
            raise RuntimeError(f"artifact bigger than sc_pdf_max_kb ({max_kb} KB)")
        path = self.ctx.data_path(f"out/{_safe_name(name, suffix)}")
        try:
            with open(path, "wb") as fh:
                fh.write(data)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"cannot store the artifact: {exc}") from exc
        return {"path": path, "bytes": len(data), "name": name}


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Deferred exports — execute-on-approve (the pack pattern, again)
# ---------------------------------------------------------------------------
def defer_export(artifact: dict, channel: str) -> tuple:
    try:
        aid = TARELGO.ctx.approval_request(
            f"{TARELGO_DOC_STAMP} doc_export: {artifact['name']} -> {channel}",
            ttl_hours=TARELGO.cfg_int("sc_hitl_ttl_hours", 24,
                                      HITL_TTL_MIN_H, HITL_TTL_MAX_H))
    except Exception as exc:  # noqa: BLE001
        return False, f"kernel refused approval: {type(exc).__name__}: {exc}"
    ttl_h = TARELGO.cfg_int("sc_hitl_ttl_hours", 24, HITL_TTL_MIN_H, HITL_TTL_MAX_H)
    TARELGO.ops[str(aid)] = {"artifact": artifact, "channel": channel,
                             "ts": time.time(), "expires": time.time() + ttl_h * 3600,
                             "stamp": TARELGO_DOC_STAMP}
    TARELGO.save_stores()
    TARELGO.stats["deferred"] += 1
    TARELGO.audit("export.pending", name=artifact["name"], channel=channel,
                  approval=aid)
    TARELGO.emit("export.pending", {"name": artifact["name"], "channel": channel,
                                    "approval": aid})
    return True, {"deferred": True, "approval_id": aid, "channel": channel,
                  "note": (f"HITL: approval #{aid} created — the export delivers "
                           f"only on 'approve' (tarelgo-scribe-hitl); silence "
                           f"before the TTL is a REJECT")}


def _deliver(op: dict) -> dict:
    channel, artifact = op["channel"], op.get("artifact") or {}
    result = {"channel": channel, "name": artifact.get("name"),
              "path": artifact.get("path")}
    fn = getattr(TARELGO.ctx, "action_call", None)
    if callable(fn):
        if channel == "notify":
            fn("notify_send", {"title": "Document ready",
                               "text": f"Artifact: {artifact.get('name')} "
                                       f"({artifact.get('bytes')} B) — {artifact.get('path')}"})
            result["handoff"] = "notify_send"
        elif channel == "courier":
            fn("mail_digest", {"note": "artifact filed — attach manually"})
            result["handoff"] = "courier-noted"
    else:
        result["handoff"] = "event only (no ctx.action_call in this kernel)"
    return result


def _hitl_tick() -> None:
    """One pass of the tarelgo-scribe-hitl thread: deliver approved exports,
    drop rejected and expired ones. Silence before the TTL is a REJECT."""
    now = time.time()
    for aid, op in list(TARELGO.ops.items()):
        try:
            verdict = str(TARELGO.ctx.approval_result(int(aid)) or "").strip().lower()
        except Exception:  # noqa: BLE001
            verdict = ""
        if verdict in ("approved", "approve", "ok"):
            try:
                result = _deliver(op)
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["executed"] += 1
                TARELGO.audit("export.executed", name=op["artifact"].get("name"),
                              channel=op["channel"], approval=aid)
                TARELGO.emit("export.executed", {"name": op["artifact"].get("name"),
                                                 "channel": op["channel"]})
            except Exception as exc:  # noqa: BLE001
                TARELGO.ops.pop(aid, None)
                TARELGO.save_stores()
                TARELGO.stats["errors"] += 1
                TARELGO.audit("export.failed", approval=aid, error=_clip(str(exc), 200))
        elif verdict in ("rejected", "reject", "denied") or \
                (verdict in ("pending", "") and now > op["expires"]):
            TARELGO.ops.pop(aid, None)
            TARELGO.save_stores()
            TARELGO.stats["rejected"] += 1
            by_human = verdict in ("rejected", "reject", "denied")
            reason = "human rejected" if by_human else "TTL silence (fail-safe)"
            TARELGO.audit("deferred.rejected", approval=aid, reason=reason,
                          name=op["artifact"].get("name"))
            TARELGO.emit("export.rejected", {"approval": aid, "reason": reason})


def _loop(interval: float, fn) -> None:
    while not TARELGO.stop.wait(interval):
        try:
            fn()
        except Exception:  # noqa: BLE001 — the thread must never die
            pass


# ---------------------------------------------------------------------------
# Render providers
# ---------------------------------------------------------------------------
def _http_ok(resp: dict, what: str) -> dict:
    if not resp.get("ok"):
        TARELGO.stats["errors"] += 1
        raise RuntimeError(f"{what} -> HTTP {resp.get('status')} "
                           f"{_clip(resp.get('error') or resp.get('text'), 200)}")
    try:
        return json.loads(resp.get("text") or "{}")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{what} returned non-JSON") from exc


def _render_bridge(html: str, name: str) -> dict:
    base = TARELGO.cfg("sc_bridge_url", "http://127.0.0.1:8794").rstrip("/")
    headers = {"Content-Type": "application/json"}
    try:
        headers["X-Bridge-Token"] = TARELGO.secret("scribe_bridge_token")
    except PermissionError:
        pass  # the token is optional on a LAN bridge
    try:
        resp = TARELGO.ctx.http("POST", f"{base}/pdf", headers=headers,
                                body=json.dumps({"html": html, "name": name}),
                                timeout=60)
    except (ConnectionError, TimeoutError) as exc:  # noqa: BLE001
        raise RuntimeError(f"bridge unreachable at {base} ({type(exc).__name__}) "
                           f"— start it: python main.py serve") from exc
    data = _http_ok(resp, "bridge /pdf")
    pdf_b64 = str(data.get("pdf_b64") or "")
    if not pdf_b64:
        raise RuntimeError("bridge returned an empty PDF")
    pdf = base64.b64decode(pdf_b64)
    return TARELGO.save_artifact(name, pdf, ".pdf")


def _render_google_docs(html: str, name: str) -> dict:
    token = TARELGO.secret("scribe_google_docs_token")
    auth = {"Authorization": f"Bearer {token}",
            "Content-Type": "application/json"}
    doc = _http_ok(TARELGO.ctx.http(
        "POST", "https://docs.googleapis.com/v1/documents", headers=auth,
        body=json.dumps({"title": _clip(name, 100)}), timeout=30), "google-docs create")
    doc_id = doc.get("documentId")
    _http_ok(TARELGO.ctx.http(
        "POST", f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
        headers=auth,
        body=json.dumps({"requests": [{"insertText": {"location": {"index": 1},
                                                      "text": _clip(html, 48000)}}]}),
        timeout=30), "google-docs insert")
    pdf_resp = TARELGO.ctx.http(
        "GET", f"https://www.googleapis.com/drive/v3/files/{doc_id}/export"
               f"?mimeType=application/pdf",
        headers={"Authorization": f"Bearer {token}"}, timeout=60)
    if not pdf_resp.get("ok"):
        raise RuntimeError(f"google-docs export -> HTTP {pdf_resp.get('status')}")
    pdf = base64.b64encode((pdf_resp.get("text") or "").encode("latin-1", "ignore")).decode()
    return TARELGO.save_artifact(name, base64.b64decode(pdf), ".pdf")


def _render_ms_graph(html: str, name: str) -> dict:
    token = TARELGO.secret("scribe_graph_token")
    auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    item = _http_ok(TARELGO.ctx.http(
        "POST", "https://graph.microsoft.com/v1.0/me/drive/root:/tarelgo:/children",
        headers=auth,
        body=json.dumps({"name": f"{_clip(name, 100)}.html", "file": {}}),
        timeout=30), "ms-graph create")
    item_id = item.get("id")
    _http_ok(TARELGO.ctx.http(
        "PUT", f"https://graph.microsoft.com/v1.0/me/drive/items/{item_id}/content",
        headers={"Authorization": f"Bearer {token}"},
        body=html, timeout=30), "ms-graph upload")
    pdf_resp = TARELGO.ctx.http(
        "GET", f"https://graph.microsoft.com/v1.0/me/drive/items/{item_id}"
               f"/content?format=pdf", headers={"Authorization": f"Bearer {token}"},
        timeout=60)
    if not pdf_resp.get("ok"):
        raise RuntimeError(f"ms-graph export -> HTTP {pdf_resp.get('status')}")
    pdf = base64.b64encode((pdf_resp.get("text") or "").encode("latin-1", "ignore")).decode()
    return TARELGO.save_artifact(name, base64.b64decode(pdf), ".pdf")


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def doc_generate_pdf(params, run_ctx=None):
    html = str(params.get("html") or "").strip()
    name = str(params.get("name") or "document").strip()
    if not html:
        return False, "doc_generate_pdf needs params.html (the template body)"
    if len(html) > HTML_MAX:
        return False, f"html longer than {HTML_MAX} chars — split the document"
    provider = TARELGO.cfg("sc_provider", "bridge")
    if provider not in PROVIDERS:
        return False, f"unknown provider {provider} (one of: {', '.join(PROVIDERS)})"
    try:
        if provider == "bridge":
            artifact = _render_bridge(html, name)
        elif provider == "google-docs":
            artifact = _render_google_docs(html, name)
        else:
            artifact = _render_ms_graph(html, name)
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.stats["pdf"] += 1
    TARELGO.audit("doc.pdf", provider=provider, name=artifact["name"],
                  bytes=artifact["bytes"])  # the body never lands here
    TARELGO.emit("pdf", {"provider": provider, "name": artifact["name"],
                         "bytes": artifact["bytes"]})
    return True, {"provider": provider, **artifact, "stamp": TARELGO_DOC_STAMP}


def doc_fill_template(params, run_ctx=None):
    template = str(params.get("template") or "")
    if not template:
        return False, "doc_fill_template needs params.template (text with {{var}})"
    if len(template) > TEXT_MAX:
        return False, f"template longer than {TEXT_MAX} chars"
    variables = params.get("vars") if isinstance(params.get("vars"), dict) else {}
    keep = TARELGO.cfg_bool("sc_keep_unknown_vars", True)
    warnings, filled = [], []

    def sub(match):
        key = match.group(1)
        if key in variables:
            filled.append(key)
            return str(variables[key])[:5000]
        warnings.append(key)
        return match.group(0) if keep else ""

    result = VAR_RE.sub(sub, template)
    TARELGO.stats["filled"] += 1
    TARELGO.audit("doc.filled", filled=sorted(set(filled))[:20],
                  missing=sorted(set(warnings))[:20])  # names, not values
    return True, {"text": result, "filled": sorted(set(filled)),
                  "missing": sorted(set(warnings)),
                  "note": ("missing {{var}} kept — set sc_keep_unknown_vars=false "
                           "to blank them" if warnings and keep else None),
                  "stamp": TARELGO_DOC_STAMP}


def doc_edit_diff(params, run_ctx=None):
    old_text = str(params.get("old_text") or "")
    new_text = str(params.get("new_text") or "")
    if not old_text and not new_text:
        return False, "doc_edit_diff needs params.old_text and params.new_text (or one empty for a pure add)"
    diff = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                     fromfile="old", tofile="new", lineterm=""))
    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
    body = "\n".join(diff)
    clipped = False
    if len(body) > DIFF_MAX:
        body = body[:DIFF_MAX] + " … [TRUNCATED]"
        clipped = True
    TARELGO.stats["diffs"] += 1
    TARELGO.audit("doc.diff", added=added, removed=removed, clipped=clipped)
    TARELGO.emit("diff", {"added": added, "removed": removed})
    return True, {"diff": body, "added": added, "removed": removed,
                  "clipped": clipped, "stamp": TARELGO_DOC_STAMP}


def doc_export(params, run_ctx=None):
    name = str(params.get("name") or "").strip()
    if not name:
        return False, "doc_export needs params.name (artifact name from doc_generate_pdf)"
    channel = str(params.get("channel") or "none").strip().lower()
    if channel not in CHANNELS:
        return False, f"channel must be one of: {', '.join(CHANNELS)}"
    artifact = {"name": name, "path": str(params.get("path") or ""),
                "bytes": int(params.get("bytes") or 0)}
    if channel == "none":
        TARELGO.stats["filed"] += 1
        TARELGO.audit("export.filed", name=name)
        return True, {"filed": True, "name": name,
                      "note": "channel=none — filed under the plugin data dir, no human needed"}
    if TARELGO.cfg_bool("sc_hitl_send", True) and _as_bool(params.get("hitl"), True):
        return defer_export(artifact, channel)
    try:
        result = _deliver({"artifact": artifact, "channel": channel})
    except Exception as exc:  # noqa: BLE001
        return False, f"handoff failed: {type(exc).__name__}: {exc}"
    TARELGO.stats["executed"] += 1
    TARELGO.audit("export.executed", name=name, channel=channel, direct=True)
    return True, result


# ---------------------------------------------------------------------------
# The local WeasyPrint bridge sidecar (`python main.py serve`)
# ---------------------------------------------------------------------------
def serve(host: str = "127.0.0.1", port: int = 8794) -> None:
    try:
        from fastapi import FastAPI
        import uvicorn
    except ImportError:
        raise SystemExit("bridge needs fastapi + uvicorn + weasyprint — "
                         "pip install -r requirements-bridge.txt")
    app = FastAPI(title=f"{BRAND} {PLUGIN_NAME} bridge", version=PLUGIN_VERSION)

    @app.get("/health")
    def health():
        return {"ok": True, "plugin": PLUGIN_NAME, "brand": BRAND, "engine": "weasyprint"}

    @app.post("/pdf")
    def pdf(payload: dict):
        import base64 as b64
        from weasyprint import HTML
        html = payload.get("html") or ""
        rendered = HTML(string=html).write_pdf()
        return {"pdf_b64": b64.b64encode(rendered).decode(), "bytes": len(rendered)}
    uvicorn.run(app, host=host, port=port, log_level="info")


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    TARELGO.stop.clear()
    TARELGO.load_stores()
    interval = max(HITL_POLL_MIN_S,
                   TARELGO.cfg_int("sc_hitl_poll_interval", 20, HITL_POLL_MIN_S, 600))
    TARELGO.thread = threading.Thread(target=_loop, args=(interval, _hitl_tick),
                                      name=TARELGO.thread_name, daemon=True)
    TARELGO.thread.start()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — provider "
                    f"{TARELGO.cfg('sc_provider', 'bridge')}, HITL "
                    f"{'ON' if TARELGO.cfg_bool('sc_hitl_send', True) else 'OFF'}, "
                    f"deferred queue {len(TARELGO.ops)} op(s), HITL poll {interval:.0f}s")


def on_unload(ctx) -> None:
    TARELGO.stop.set()
    thread, TARELGO.thread = TARELGO.thread, None
    if thread and thread.is_alive():
        thread.join(timeout=6)
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
