# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tarelgo-desk: the agent's coding desk.

The thick plugin an external coding agent (Z.ai) moves into: everything a
session needs to FIND its place, CONTINUE its work and HAND OFF cleanly —

  - the ADDRESS BOOK: every repo, path, service and document the pride
    works with, kept as small stable slugs (``tarelgo-aia`` ->
    github.com/TarelGo/tarelgo-aia @ main + notes). ``desk_book`` CRUD;
    on first load a bundled TarelGo project map is installed (marked
    ``bundled-seed``, admin edits always win).
  - the DEVLOG: a per-project session journal (JSONL, fs jail) — what was
    done, which artifacts appeared, what is next.
  - HANDOFF briefs: ``desk_handoff`` composes entry + recent devlog + a
    closing note + next steps into a brief file; ``desk_recall`` hands the
    latest brief back so a FRESH session starts with full context. This is
    the plugin's whole point: paths preserved, work resumable — the agent
    stops being a goldfish.

Data lives in the kernel-jailed private dir (data/plugins/tarelgo-desk/):
``book.json`` (the address book), ``devlog.jsonl`` (one stream, slug-keyed,
per-slug retention), ``handoffs/<slug>/brief-<stamp>.json`` (+ a
``latest.json`` pointer). Every path goes through ctx.data_path(), which
rejects absolute paths and ``..`` traversal; a second base-in-parents check
keeps writes strictly inside.

Rules: DATA ONLY — no network, no secrets, nothing executed. The book
REFERS to repos; the actual hands stay where they belong (tarelgo-github
for git work, files-io for scratch files). Brand signatures on every audit
line: ``tarelgo:desk:v1``, event namespace ``custom.tarelgo.desk.*``.
"""
import json
import os
import re
import time
from datetime import datetime, timezone

CTX = None

SIGNATURE = "tarelgo:desk:v1"
TAG = "[tarelgo:desk]"

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
TAG_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
KINDS = ("repo", "dir", "service", "doc", "host", "other")

MAX_URL = 300
MAX_PATH = 300
MAX_BRANCH = 100
MAX_NOTES = 1000
MAX_SUMMARY = 2000
MAX_LIST_ITEMS = 20
MAX_ITEM_CHARS = 200
MAX_TAGS = 10
MAX_TAIL = 100
MAX_LOG_QUERY = 120

BOOK_VERSION = 1


# --------------------------------------------------------------- helpers
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S%f")


def _p(params: dict, key: str) -> str:
    return str((params or {}).get(key) or "").strip()


def _as_bool(v, default: bool = False) -> bool:
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _cfg_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        n = int(str(CTX.config(key) or "").strip() or default)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001
        pass


def _jail(rel: str):
    """ctx.data_path() + a second base-in-parents check (files-io rule)."""
    base = CTX.data_path("")
    p = CTX.data_path(rel)
    if base != p and base not in p.parents:
        raise PermissionError(f"path escapes the sandbox: {rel}")
    return p


def _atomic_write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------ storage
def _book_path():
    return _jail("book.json")


def _load_book() -> dict:
    p = _book_path()
    if not p.exists():
        return {"version": BOOK_VERSION, "entries": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": BOOK_VERSION, "entries": {}}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"version": BOOK_VERSION, "entries": {}}
    return data


def _save_book(book: dict) -> None:
    _atomic_write(_book_path(), book)


def _log_path():
    return _jail("devlog.jsonl")


def _load_log() -> list:
    p = _log_path()
    if not p.exists():
        return []
    lines = []
    try:
        for raw in p.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue  # a torn tail line is skipped, never fatal
            if isinstance(rec, dict):
                lines.append(rec)
    except OSError:
        return []
    return lines


def _save_log(lines: list) -> None:
    p = _log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(rec, ensure_ascii=False) for rec in lines)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(body + ("\n" if body else ""), encoding="utf-8")
    os.replace(tmp, p)


def _handoff_dir(slug: str):
    return _jail(f"handoffs/{slug}")


def _latest_pointer(slug: str):
    d = _handoff_dir(slug)
    p = d / "latest.json"
    if not p.exists():
        return None
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        return rec.get("file") if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def _read_brief(slug: str, fname: str | None):
    if not fname:
        return None
    p = _handoff_dir(slug) / fname
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------- validation
def _valid_slug(slug: str) -> str:
    if not SLUG_RE.match(slug or ""):
        return ""
    return slug


def _clean_tags(raw) -> list:
    if isinstance(raw, str):
        raw = [t for t in re.split(r"[,\s]+", raw) if t]
    if not isinstance(raw, list):
        return []
    out = []
    for t in raw[:MAX_TAGS]:
        t = str(t).strip().lower()
        if TAG_RE.match(t):
            out.append(t)
    return out


def _clean_list(raw) -> list:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [_clip(str(x).strip(), MAX_ITEM_CHARS) for x in raw[:MAX_LIST_ITEMS]
            if str(x).strip()]


def _entry_fields(params: dict, partial: bool = False) -> tuple[dict, str]:
    """Extract + validate editable fields. partial=True skips empties
    (update semantics); partial=False fills defaults (add semantics)."""
    out = {}
    kind = _p(params, "kind").lower() or ("" if partial else "other")
    if kind:
        if kind not in KINDS:
            return {}, (f"desk_book: kind '{kind[:40]}' is not one of "
                        f"{', '.join(KINDS)}")
        out["kind"] = kind
    for key, cap in (("url", MAX_URL), ("path", MAX_PATH),
                     ("branch", MAX_BRANCH), ("notes", MAX_NOTES)):
        v = _clip(_p(params, key), cap)
        if v or not partial:
            out[key] = v
    tags = _clean_tags(params.get("tags"))
    if tags or not partial:
        out["tags"] = tags
    return out, ""


# ================================================================ actions
def action_desk_book(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Address book CRUD. op=add|update|get|list|remove."""
    if CTX is None:
        return False, "desk_book: plugin context is not initialized"
    params = params or {}
    op = _p(params, "op").lower() or "list"
    slug = _valid_slug(_p(params, "slug"))
    book = _load_book()
    entries = book.setdefault("entries", {})

    if op in ("add", "update"):
        if not slug:
            return False, ("desk_book: a valid 'slug' is required "
                           "(lowercase letters/digits/hyphens, starts with "
                           "a letter)")
        fields, err = _entry_fields(params, partial=(op == "update"))
        if err:
            return False, err
        if op == "add":
            if slug in entries:
                return False, (f"desk_book: slug '{slug}' already exists — "
                               f"use op=update (or op=remove first)")
            entry = {"slug": slug, "created": _now(), "updated": _now(),
                     "source": str(_p(params, "source")) or "admin"}
            entry.update(fields)
            entries[slug] = entry
            detail = f"added '{slug}' ({entry.get('kind', 'other')})"
        else:
            if slug not in entries:
                return False, (f"desk_book: slug '{slug}' is not in the "
                               f"book (op=list to see what is)")
            entry = entries[slug]
            entry.update(fields)
            entry["updated"] = _now()
            if entry.get("source") == "bundled-seed":
                entry["source"] = "admin"   # an edit un-seeds it
            detail = f"updated '{slug}'"
        _save_book(book)
        CTX.log("info", f"{TAG} book {op}: {slug} ({SIGNATURE})")
        try:
            CTX.event_emit("custom.tarelgo.desk.book.changed",
                           {"op": op, "slug": slug})
        except Exception:  # noqa: BLE001
            pass
        _store(run_ctx, "desk", {"entry": entry})
        return True, f"{detail} -> {{desk.entry}}"

    if op == "get":
        if not slug:
            return False, "desk_book: op=get needs a 'slug'"
        entry = entries.get(slug)
        if not entry:
            return False, (f"desk_book: slug '{slug}' is not in the book "
                           f"(op=list to see what is)")
        _store(run_ctx, "desk", {"entry": entry})
        return True, f"'{slug}' -> {{desk.entry}}"

    if op == "remove":
        if not slug:
            return False, "desk_book: op=remove needs a 'slug'"
        if slug not in entries:
            return False, f"desk_book: slug '{slug}' is not in the book"
        removed = entries.pop(slug)
        _save_book(book)
        CTX.log("info", f"{TAG} book remove: {slug} ({SIGNATURE})")
        try:
            CTX.event_emit("custom.tarelgo.desk.book.changed",
                           {"op": "remove", "slug": slug})
        except Exception:  # noqa: BLE001
            pass
        _store(run_ctx, "desk", {"removed": removed})
        return True, f"removed '{slug}' (devlog and handoffs are kept)"

    # op == list (default)
    kind_f = _p(params, "kind").lower()
    tag_f = _p(params, "tag").lower()
    query = _p(params, "query").lower()[:MAX_LOG_QUERY]
    rows = []
    for s in sorted(entries):
        e = entries[s]
        if kind_f and e.get("kind") != kind_f:
            continue
        if tag_f and tag_f not in (e.get("tags") or []):
            continue
        blob = " ".join([s, e.get("url") or "", e.get("path") or "",
                         e.get("notes") or ""]).lower()
        if query and query not in blob:
            continue
        rows.append(e)
    _store(run_ctx, "desk", {"count": len(rows), "entries": rows})
    names = ", ".join(rows[i]["slug"] for i in range(min(len(rows), 12)))
    more = f" … (+{len(rows) - 12})" if len(rows) > 12 else ""
    return True, (f"{len(rows)} entr(y/ies) in the address book: "
                  f"{names}{more} -> {{desk.entries}}")


def action_desk_log(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Devlog. op=append|tail|search (append is the default write)."""
    if CTX is None:
        return False, "desk_log: plugin context is not initialized"
    params = params or {}
    op = _p(params, "op").lower() or "tail"
    slug = _valid_slug(_p(params, "slug"))
    if not slug:
        return False, ("desk_log: a valid 'slug' is required — which project "
                       "is this about? (desk_book op=list)")

    if op == "append":
        summary = _clip(_p(params, "summary"), MAX_SUMMARY)
        if not summary:
            return False, ("desk_log: 'summary' is required — one honest "
                           "sentence about what this session did")
        rec = {"ts": _now(), "slug": slug, "actor": _clip(_p(params, "actor"),
                                                           64) or "desk",
               "summary": summary,
               "artifacts": _clean_list(params.get("artifacts")),
               "next": _clean_list(params.get("next"))}
        lines = _load_log()
        lines.append(rec)
        cap = _cfg_int("log_max", 500, 50, 5000)
        per = [x for x in lines if x.get("slug") == slug]
        if len(per) > cap:
            drop = len(per) - cap
            seen = 0
            keep = []
            for x in lines:                       # oldest of THIS slug out
                if x.get("slug") == slug:
                    seen += 1
                    if seen <= drop:
                        continue
                keep.append(x)
            lines = keep
        _save_log(lines)
        CTX.log("info", f"{TAG} log append: {slug} ({len(summary)} chars, "
                        f"{SIGNATURE})")
        try:
            CTX.event_emit("custom.tarelgo.desk.log.appended",
                           {"slug": slug, "actor": rec["actor"]})
        except Exception:  # noqa: BLE001
            pass
        _store(run_ctx, "desk", {"logged": {"ts": rec["ts"], "slug": slug}})
        return True, (f"devlog '{slug}' <- {rec['ts']} by {rec['actor']}: "
                      f"{_clip(summary, 120)}"
                      + (f" (+{len(rec['next'])} next)" if rec["next"] else ""))

    lines = [x for x in _load_log() if x.get("slug") == slug]
    if op == "search":
        query = _p(params, "query").lower()[:MAX_LOG_QUERY]
        if not query:
            return False, "desk_log: op=search needs a 'query'"
        lines = [x for x in lines
                 if query in json.dumps(x, ensure_ascii=False).lower()]
        try:
            n = int(_p(params, "n") or 30)
        except ValueError:
            n = 30
        n = max(1, min(n, MAX_TAIL))
        rows = lines[-n:]
        _store(run_ctx, "desk", {"count": len(rows), "log": rows})
        return True, (f"devlog '{slug}': {len(rows)} hit(s) for "
                      f"'{query[:60]}' -> {{desk.log}}")

    # op == tail (default read)
    try:
        n = int(_p(params, "n") or 10)
    except ValueError:
        n = 10
    n = max(1, min(n, MAX_TAIL))
    rows = lines[-n:]
    _store(run_ctx, "desk", {"count": len(rows), "log": rows})
    if not rows:
        return True, (f"devlog '{slug}' is empty — the history starts with "
                      f"the first op=append")
    last = rows[-1]
    return True, (f"devlog '{slug}': last {len(rows)} of {len(lines)} — "
                  f"latest {last['ts']} by {last['actor']}: "
                  f"{_clip(last['summary'], 100)} -> {{desk.log}}")


def _compose_brief(slug: str, note: str, next_steps: list) -> dict:
    book = _load_book()
    entry = book.get("entries", {}).get(slug) or {}
    tail = [x for x in _load_log() if x.get("slug") == slug][-8:]
    return {"signature": SIGNATURE, "slug": slug, "ts": _now(),
            "note": _clip(note, MAX_SUMMARY), "next": next_steps,
            "entry": entry, "log_tail": tail}


def action_desk_handoff(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Save game. op=save|show."""
    if CTX is None:
        return False, "desk_handoff: plugin context is not initialized"
    params = params or {}
    op = _p(params, "op").lower() or "show"
    slug = _valid_slug(_p(params, "slug"))
    if not slug:
        return False, "desk_handoff: a valid 'slug' is required"

    if op == "save":
        note = _clip(_p(params, "note"), MAX_SUMMARY)
        next_steps = _clean_list(params.get("next"))
        if not note and not next_steps:
            return False, ("desk_handoff: op=save needs a 'note' and/or "
                           "'next' steps — an empty handoff helps nobody")
        brief = _compose_brief(slug, note, next_steps)
        d = _handoff_dir(slug)
        fname = f"brief-{_stamp()}.json"
        _atomic_write(d / fname, brief)
        _atomic_write(d / "latest.json", {"file": fname, "ts": brief["ts"]})
        keep = _cfg_int("handoffs_kept", 10, 1, 50)
        briefs = sorted(x.name for x in d.glob("brief-*.json"))
        for old in briefs[:-keep] if len(briefs) > keep else []:
            try:
                (d / old).unlink()
            except OSError:
                pass
        CTX.log("info", f"{TAG} handoff saved: {slug} -> {fname} "
                        f"({SIGNATURE})")
        try:
            CTX.event_emit("custom.tarelgo.desk.handoff.saved",
                           {"slug": slug, "file": fname})
        except Exception:  # noqa: BLE001
            pass
        _store(run_ctx, "desk", {"brief": brief})
        return True, (f"handoff for '{slug}' saved ({len(brief['log_tail'])} "
                      f"devlog lines folded in, {len(next_steps)} next) -> "
                      f"{{desk.brief}}")

    # op == show (default)
    brief = _read_brief(slug, _latest_pointer(slug))
    if not brief:
        return False, (f"desk_handoff: no saved brief for '{slug}' yet — "
                       f"op=save one before you stop working")
    _store(run_ctx, "desk", {"brief": brief})
    return True, (f"latest handoff for '{slug}' ({brief.get('ts')}): "
                  f"{_clip(str(brief.get('note') or ''), 120)} -> "
                  f"{{desk.brief}}")


def action_desk_recall(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """The 'new session' loader: book entry + latest brief + recent devlog."""
    if CTX is None:
        return False, "desk_recall: plugin context is not initialized"
    slug = _valid_slug(_p(params or {}, "slug"))
    if not slug:
        return False, ("desk_recall: a valid 'slug' is required — which "
                       "project are we resuming? (desk_book op=list)")
    book = _load_book()
    entry = book.get("entries", {}).get(slug)
    if not entry:
        return False, (f"desk_recall: '{slug}' is not in the address book — "
                       f"add it first (desk_book op=add), the desk only "
                       f"remembers what it was told")
    brief = _read_brief(slug, _latest_pointer(slug))
    tail = [x for x in _load_log() if x.get("slug") == slug][-10:]
    composed = {"signature": SIGNATURE, "slug": slug, "ts": _now(),
                "entry": entry, "handoff": brief, "log_tail": tail}
    _store(run_ctx, "desk", {"brief": composed})
    bits = [f"recalled '{slug}'",
            f"kind={entry.get('kind', 'other')}"]
    if entry.get("url"):
        bits.append(f"url={entry['url'][:60]}")
    if entry.get("branch"):
        bits.append(f"branch={entry['branch']}")
    if brief:
        bits.append(f"handoff {brief.get('ts')}")
    bits.append(f"{len(tail)} devlog lines -> {{desk.brief}}")
    CTX.log("info", f"{TAG} recall: {slug} ({SIGNATURE})")
    return True, " · ".join(bits)


def action_desk_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """One-glance overview: entries + last activity + STALE flags."""
    if CTX is None:
        return False, "desk_status: plugin context is not initialized"
    book = _load_book()
    entries = book.get("entries", {})
    stale_days = _cfg_int("stale_days", 7, 0, 365)
    now_epoch = time.time()
    rows = []
    for s in sorted(entries):
        e = entries[s]
        acts = [x["ts"] for x in _load_log() if x.get("slug") == s]
        last_ts = max(acts) if acts else (e.get("updated") or e.get("created")
                                          or "")
        stale = False
        days = None
        if last_ts:
            try:
                dt = datetime.strptime(last_ts, "%Y-%m-%dT%H:%M:%SZ")
                days = round((now_epoch - dt.timestamp()) / 86400, 1)
                stale = bool(stale_days) and days > stale_days
            except ValueError:
                pass
        rows.append({"slug": s, "kind": e.get("kind", "other"),
                     "last_activity": last_ts, "days_idle": days,
                     "stale": stale, "log_lines": len(acts),
                     "tags": e.get("tags") or []})
    seeded = sum(1 for e in entries.values()
                 if e.get("source") == "bundled-seed")
    out = {"signature": SIGNATURE, "ts": _now(),
           "projects": len(rows), "seeded": seeded, "stale_days": stale_days,
           "entries": rows}
    _store(run_ctx, "desk", {"status": out})
    stale_n = sum(1 for r in rows if r["stale"])
    return True, (f"desk: {len(rows)} project(s), {stale_n} stale "
                  f"(>{stale_days}d), {seeded} still on the bundled seed "
                  f"-> {{desk.status}}")


# ------------------------------------------------------------ lifecycle
def _install_seed() -> int:
    """Install the bundled TarelGo project map into an EMPTY book only."""
    p = _book_path()
    if p.exists():
        return 0
    # the seed ships next to plugin.py — read-only reference data,
    # never written back into the jail
    try:
        here = __file__
        seed = json.loads(open(os.path.join(os.path.dirname(here),
                                            "seed-book.json"),
                               encoding="utf-8").read())
    except (OSError, ValueError):
        return 0
    entries = {}
    for slug, fields in (seed.get("entries") or {}).items():
        if not _valid_slug(slug):
            continue
        entry = {"slug": slug, "created": _now(), "updated": _now(),
                 "source": "bundled-seed"}
        entry.update(fields)
        entry["tags"] = _clean_tags(entry.get("tags"))
        entries[slug] = entry
    if not entries:
        return 0
    _save_book({"version": BOOK_VERSION, "entries": entries})
    return len(entries)


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    try:
        if _as_bool(ctx.config("seed"), True):
            n = _install_seed()
            if n:
                ctx.log("info", f"{TAG} seed installed: {n} project(s) "
                                f"bundled-seed ({SIGNATURE})")
        book = _load_book()
        ctx.log("info", f"{TAG} ready — {len(book.get('entries', {}))} "
                        f"project(s) in the address book ({SIGNATURE})")
    except Exception as exc:  # noqa: BLE001
        ctx.log("warn", f"{TAG} loaded with a rough start: "
                        f"{type(exc).__name__}: {exc}")


def on_unload(ctx) -> None:
    ctx.log("info", f"{TAG} desk unloaded — handoffs stay on disk")
