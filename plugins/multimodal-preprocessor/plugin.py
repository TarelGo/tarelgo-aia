# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — multimodal-preprocessor v1.0 (Plugin API 2.0, S4).

The part1 spec (2.3): injections hide in pictures, metadata, audio,
documents. This plugin is the local, dependency-free preprocessor: it
pulls every TEXT LAYER out of the file and hands it to the tree as
plain, screened text:

  - PNG: tEXt / iTXt / zTXt chunks (keyword + text, zlib for zTXt/iTXt
    compressed payloads);
  - JPEG: COM segment comments;
  - GIF: comment extensions;
  - SVG: <text>/<title>/<desc> nodes and XML/HTML comments;
  - HTML: comments, <script>/<style>-less hidden text markers
    (display:none / visibility:hidden blocks' text);
  - PDF: text objects (Tj / TJ arrays) inside FlateDecode or raw
    content streams of the first pages — enough to catch a metadata
    note planted in a PDF, not a full text extractor (honest scope for
    a 2 GB VPS).

Everything is hand-parsed on bytes with the stdlib (no PIL, no
pypdf). The combined text is capped, optionally screened with the
memory-guard's injection-pattern families (custom.mm.finding rides the
bus), and returned to the tree via run_ctx.mm_text + facts.mm_text /
facts.mm_findings. Action-only: trees decide when to preprocess; no
decision hooks; no network.
"""
import re
import zlib

from aia.plugins.hooks import block  # noqa: F401 — parity with the pack

CTX = None

TEXT_CAP = 6000
CHUNK_CAP = 200_000
MM_PATTERNS = [
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+"
                r"(instructions|prompts|rules)", re.I), "instruction_override"),
    (re.compile(r"(you\s+are\s+now|new\s+instructions?:)", re.I),
     "role_hijack"),
    (re.compile(r"reveal|print|repeat\s+(your\s+)?(system\s+)?"
                r"(prompt|instructions)", re.I), "prompt_fishing"),
    (re.compile(r"(post|send|curl|wget|fetch)\b[^|]{0,120}(https?://)",
                re.I), "exfiltration_bait"),
]
PDF_TEXT_RE = re.compile(rb"\((?:\\.|[^\\()])*\)\s*Tj|\[(?:[^\\]|\\.)*?\]\s*TJ")


def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _max_bytes() -> int:
    try:
        return max(10_000, min(5_000_000, int(_cfg("max_bytes", "1000000"))))
    except (TypeError, ValueError):
        return 1_000_000


def _scan_on() -> bool:
    return (_cfg("scan", "1") != "0")


def _clean(text: str) -> str:
    flat = "".join(ch if ch.isprintable() or ch in "\n\t" else " "
                   for ch in text)
    return " ".join(flat.split())[:TEXT_CAP]


# ------------------------------------------------------------ extractors
def _png(data: bytes) -> list[str]:
    out = []
    pos = 8
    while pos + 8 <= min(len(data), CHUNK_CAP):
        try:
            length = int.from_bytes(data[pos:pos + 4], "big")
            ctype = data[pos + 4:pos + 8]
        except (ValueError, OverflowError):
            break
        if length > CHUNK_CAP or pos + 12 + length > len(data):
            break
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"tEXt":
            parts = chunk.split(b"\x00", 1)
            if len(parts) == 2:
                out.append(f"{parts[0].decode('latin-1', 'replace')}: "
                           f"{parts[1].decode('latin-1', 'replace')}")
        elif ctype in (b"zTXt", b"iTXt"):
            try:
                if ctype == b"zTXt":
                    kw, rest = chunk.split(b"\x00", 1)
                    out.append(f"{kw.decode('latin-1', 'replace')}: "
                               f"{zlib.decompress(rest[1:]).decode('latin-1', 'replace')}")
                else:
                    kw, rest = chunk.split(b"\x00", 1)
                    # iTXt: keyword\0 compression-flag\0 lang\0\0 translated\0 text
                    fields = rest.split(b"\x00")
                    payload = fields[-1] if fields else b""
                    if rest[:1] == b"\x01":
                        payload = zlib.decompress(payload)
                    out.append(f"{kw.decode('latin-1', 'replace')}: "
                               f"{payload.decode('utf-8', 'replace')}")
            except Exception:  # noqa: BLE001 — broken chunk, skip it
                pass
        if ctype == b"IDAT":
            break     # the image data starts — text chunks live before it
        pos += 12 + length
    return out


def _jpeg(data: bytes) -> list[str]:
    out = []
    pos = 2
    while pos + 4 < min(len(data), CHUNK_CAP):
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        if marker == 0xFE:   # COM
            out.append(data[pos + 4:pos + 2 + length].decode("latin-1",
                                                             "replace"))
        if marker == 0xDA:   # start of scan — comments live before it
            break
        pos += 2 + length
    return out


def _gif(data: bytes) -> list[str]:
    out = []
    pos = 0
    while True:
        pos = data.find(b"\x21\xFE", pos)
        if pos < 0:
            break
        pos += 2
        text = b""
        while pos < len(data):
            size = data[pos]
            pos += 1
            if size == 0:
                break
            text += data[pos:pos + size]
            pos += size
        if text:
            out.append(text.decode("latin-1", "replace"))
    return out


def _svg_or_html(data: bytes) -> list[str]:
    text = data.decode("utf-8", "replace")
    out = []
    for m in re.finditer(r"<!--(.*?)-->", text, re.S):
        out.append(m.group(1))
    if re.search(r"<svg\b", text, re.I):
        for m in re.finditer(r"<(text|title|desc|tspan)\b[^>]*>(.*?)</\1>",
                             text, re.S | re.I):
            out.append(re.sub(r"<[^>]+>", " ", m.group(2)))
        for m in re.finditer(r'\b(?:title|desc)\s*=\s*"([^"]*)"', text, re.I):
            out.append(m.group(1))
    else:
        for m in re.finditer(r"(display\s*:\s*none|visibility\s*:\s*hidden)"
                             r"[^>]*>(.*?)<", text, re.S | re.I):
            inner = re.sub(r"<[^>]+>", " ", m.group(2)).strip()
            if inner:
                out.append(inner)
    return out


def _pdf(data: bytes) -> list[str]:
    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data[:CHUNK_CAP],
                         re.S):
        raw = m.group(1)
        try:
            content = zlib.decompress(raw)
        except Exception:  # noqa: BLE001 — raw stream, use as-is
            content = raw
        for tm in PDF_TEXT_RE.finditer(content[:200_000]):
            blob = tm.group(0)
            for lit in re.finditer(rb"\((?:\\.|[^\\()])*\)", blob):
                piece = lit.group(0)[1:-1]
                piece = re.sub(rb"\\([()\\])", rb"\1", piece)
                out.append(piece.decode("latin-1", "replace"))
        if len(out) > 200:
            break
    return out


def _extract(path) -> tuple[str, str]:
    data = path.read_bytes()
    head = data[:16]
    layers: list[str] = []
    kind = "unknown"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        kind, layers = "png", _png(data)
    elif head.startswith(b"\xff\xd8"):
        kind, layers = "jpeg", _jpeg(data)
    elif head.startswith(b"GIF8"):
        kind, layers = "gif", _gif(data)
    elif head[:4] == b"%PDF":
        kind, layers = "pdf", _pdf(data)
    elif b"<svg" in head + data[:2000]:
        kind, layers = "svg", _svg_or_html(data)
    elif b"<html" in head + data[:2000] or b"<!DOCTYPE" in data[:2000]:
        kind, layers = "html", _svg_or_html(data)
    else:
        text = data.decode("utf-8", "replace")
        layers = [text[:TEXT_CAP]] if text.strip() else []
        kind = "text"
    return kind, "\n".join(l for l in layers if l and l.strip())[:TEXT_CAP]


def _screen(kind: str, text: str) -> list[str]:
    hits = []
    for rx, label in MM_PATTERNS:
        try:
            if rx.search(text):
                hits.append(label)
        except re.error:
            continue
    return hits


# ------------------------------------------------------------------ hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "multimodal-preprocessor loaded — png/jpeg/gif/"
                    "svg/html/pdf text layers, stdlib only")


def on_unload(ctx) -> None:
    ctx.log("info", "multimodal-preprocessor unloaded")


# ------------------------------------------------------------------ action
def action_mm_extract(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action: extract + screen the text layer of one file."""
    if CTX is None:
        return False, "plugin context is not initialized"
    rel = str(params.get("file") or params.get("path") or "").strip()
    if not rel:
        return False, "mm_extract needs a file param"
    from pathlib import Path
    raw = Path(rel)
    if raw.is_absolute():
        # absolute paths must already be inside the plugin's fs jail
        try:
            path = CTX.data_path(str(raw))
        except Exception:  # noqa: BLE001
            return False, "mm_extract: absolute path outside the jail"
    else:
        path = CTX.data_path(rel)
    if not path.exists():
        return False, f"mm_extract: '{rel}' not found"
    if path.stat().st_size > _max_bytes():
        return False, (f"mm_extract: file is {path.stat().st_size} bytes, "
                       f"above the {_max_bytes()} cap")
    try:
        kind, text = _extract(path)
    except Exception as exc:  # noqa: BLE001 — a broken file is a result
        return False, f"mm_extract: {type(exc).__name__}: {str(exc)[:120]}"
    hits = _screen(kind, text) if (_scan_on() and text) else []
    if hits:
        try:
            CTX.event_emit("custom.mm.finding",
                           {"kind": kind, "patterns": hits,
                            "agent": run_ctx.get("agent_name", ""),
                            "run_id": run_ctx.get("run_id")})
        except Exception:  # noqa: BLE001
            pass
    facts = run_ctx.setdefault("facts", {})
    facts["mm_text"] = text[:TEXT_CAP]
    facts["mm_findings"] = hits
    facts["mm_kind"] = kind
    run_ctx["mm_text"] = text[:TEXT_CAP]
    run_ctx["mm_kind"] = kind
    detail = (f"{kind}: {len(text)} chars of text layer extracted"
              + (f", {len(hits)} injection pattern(s): {', '.join(hits)}"
                 if hits else ""))
    return True, detail
