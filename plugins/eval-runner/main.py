# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — eval-runner (Trial) v1.0 (Plugin API 2.1).

The eval harness of the pride. It answers the one question every prompt,
model or plugin change begs: "did it get BETTER or WORSE?" — by replaying
golden cases through the REAL kernel interpreter and comparing two runs.

Design (per the Trial spec, kernel untouched):

  - Golden cases live in the plugin's OWN SQLite store (fs jail:
    data/plugins/eval-runner/evals.db). A case = input (a REAL action tree,
    or a shorthand prompt that becomes THEN[generate_text]) + a judge spec
    (the pass criterion) + weight + side_effect flag.
  - eval.run executes every enabled case through aia.engine.tree.execute
    with aia.engine.actions.run_action — the production interpreter, the
    production hook chain (prompt-injection-guard still screens every
    action), the production provider chain. Nothing is simulated.
    It deliberately does NOT go through ctx.tasks_submit: that door burns
    the agent's daily run limit and exposes no output text (runs.state only)
    — a judge could never see the answer. The runner thread is owned by the
    plugin and accounts its own spend in the separate eval_budget bucket, so
    evals never consume the working agents' quotas.
  - Judges: exact / contains / regex / json_schema (deterministic by
    default) and llm_judge (point-wise only). The judge model is pinned in
    the run snapshot; borderline scores (0.6-0.8) are re-judged up to
    judge_retries attempts and the MEDIAN wins.
  - Every run records a config snapshot (provider chain, model, prompt hash
    of the suite, judge model, temperature, trail version, git sha).
    eval.compare refuses to call a flip a "regression" when the snapshot
    changed — it labels the run "config changed" instead.
  - Fail-closed safety: case inputs and llm_judge rubrics pass an injection
    gate (the loaded prompt-injection-guard detectors when the plugin is
    enabled, a local copy of the critical families otherwise) — a hit means
    the case ends ERROR, nothing reaches the model. side_effect cases
    without dry-run end ERROR (requires_dry_run). Dry-run mode executes
    behind a strict action allowlist (generate_text / store / notify_admin);
    every other action fails closed. A per-case wall-clock timeout abandons
    a hung trail instead of freezing the run.
  - Budget: tokens + estimated RUB cost accrue into eval_budget (per day).
    When the daily cap is hit the run is CANCELLED — never a runaway, and
    never a coin taken from the working agents.
  - Audit: every run start/finish/cancel and every refusal lands in the
    plugin's own JSONL journal (audit.jsonl), in the kernel event bell and
    on the bus (custom.evalrunner.*) — what security-audit records today,
    and whatever audit subscriber arrives tomorrow.

Honest limits (v1.0):
  - tokens_in/tokens_out are estimates (chars/4 + provider usage totals);
    cost is priced from provider_prices_json. The kernel does not expose
    per-call in/out splits to plugins yet.
  - The case trail rides the production provider path, so per-call
    temperature for the TRAIL is whatever the kernel chain uses; the
    snapshot records the configured value, and the plugin's OWN llm_judge
    calls always pin temperature=0.
  - json_schema validation is a dependency-free subset (types, required,
    properties, items, enum) — not a full JSON-Schema implementation.
"""
import hashlib
import json
import pathlib
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout

CTX = None

VERSION = "1.0.0"
TRAIL_VERSION = "tarelgo-trail/1.0"

# Borderline band for llm_judge (Trial spec §4): scores inside it are noisy,
# so the judge is retried and the median wins.
BORDER_LOW = 0.6
BORDER_HIGH = 0.8

# Injection gate threshold: the sum of pattern weights that means "blocked".
INJECTION_THRESHOLD = 3.0

# Dry-run allowlist (Trial spec §9, fail-closed): the ONLY actions a dry-run
# case may execute. Everything else fails with a loud, safe detail.
DRY_RUN_ALLOW = {"generate_text", "store", "notify_admin"}

RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"

_ACTUAL_CAP = 8000      # stored chars of the judged output
_RATIONALE_CAP = 2000   # stored chars of the judge rationale
_ERROR_CAP = 300        # stored chars of error details
_MD_PREVIEW_CAP = 4000  # md preview returned by eval_report in the detail

_CANCEL = set()         # run ids requested to be cancelled
_CANCEL_LOCK = threading.Lock()
_THREADS: dict = {}     # run_id -> worker Thread (alive check for cancel)

_AUDIT_MAX_MB = 10
_AUDIT_KEEP = 3


# ================================================================= config
def _cfg(key: str, default: str = "") -> str:
    """Read one declared config key (plain string from the Plugins page)."""
    try:
        value = (CTX.config(key) if CTX else "") or ""
        return value.strip() or default
    except Exception:  # noqa: BLE001 — config trouble falls back to defaults
        return default


def _cfg_int(key: str, default: int, lo: int = 0, hi: int = 10 ** 9) -> int:
    try:
        return max(lo, min(hi, int(float(_cfg(key, str(default))))))
    except (TypeError, ValueError):
        return default


def _cfg_float(key: str, default: float, lo: float = 0.0,
               hi: float = 10 ** 9) -> float:
    try:
        return max(lo, min(hi, float(_cfg(key, str(default)))))
    except (TypeError, ValueError):
        return default


def _cfg_json(key: str, default: str) -> dict:
    raw = _cfg(key, default)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


# ==================================================================== db
def _db_path() -> pathlib.Path:
    """The suite store lives inside the plugin's private fs jail."""
    rel = _cfg("db_path", "evals.db")
    if rel.startswith("/") or ".." in pathlib.PurePosixPath(rel).parts:
        rel = "evals.db"   # the jail would reject it anyway; fail soft
    return CTX.data_path(rel)


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(str(_db_path()), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _q(sql: str, params: list | tuple = ()) -> list[sqlite3.Row]:
    with _connect() as con:
        return con.execute(sql, params).fetchall()


def _one(sql: str, params: list | tuple = ()) -> sqlite3.Row | None:
    rows = _q(sql, params)
    return rows[0] if rows else None


def _ex(sql: str, params: list | tuple = ()) -> int:
    """Write statement; returns lastrowid (or rowcount for updates)."""
    con = _connect()
    try:
        cur = con.execute(sql, params)
        con.commit()
        return cur.lastrowid if cur.lastrowid else cur.rowcount
    finally:
        con.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS evals(
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL,
  description     TEXT DEFAULT '',
  threshold       REAL NOT NULL DEFAULT 0.9,
  max_error_rate  REAL NOT NULL DEFAULT 0.1,
  min_cases       INTEGER NOT NULL DEFAULT 3,
  baseline_run_id INTEGER,
  active          INTEGER NOT NULL DEFAULT 1,
  created_at      TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS eval_cases(
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  eval_id      TEXT NOT NULL REFERENCES evals(id),
  input        TEXT NOT NULL,
  judge        TEXT NOT NULL,
  weight       REAL NOT NULL DEFAULT 1.0,
  side_effect  INTEGER NOT NULL DEFAULT 0,
  tags         TEXT DEFAULT '',
  enabled      INTEGER NOT NULL DEFAULT 1,
  sort_order   INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS eval_runs(
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  eval_id      TEXT NOT NULL REFERENCES evals(id),
  status       TEXT NOT NULL,
  config       TEXT NOT NULL DEFAULT '{}',
  passed REAL, failed REAL, error REAL, total REAL,
  score REAL,
  verdict      TEXT DEFAULT '',
  started_at   TEXT,
  finished_at  TEXT,
  dry_run      INTEGER NOT NULL DEFAULT 0,
  error_detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS eval_results(
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id         INTEGER NOT NULL REFERENCES eval_runs(id),
  case_id        INTEGER NOT NULL REFERENCES eval_cases(id),
  verdict        TEXT NOT NULL,
  judge_type     TEXT NOT NULL,
  judge_model    TEXT DEFAULT '',
  score          REAL,
  actual         TEXT DEFAULT '',
  rationale      TEXT DEFAULT '',
  latency_ms     INTEGER,
  tokens_in      INTEGER DEFAULT 0,
  tokens_out     INTEGER DEFAULT 0,
  cost           REAL DEFAULT 0,
  correlation_id TEXT DEFAULT '',
  retries_used   INTEGER DEFAULT 0,
  error          TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS eval_budget(
  date         TEXT PRIMARY KEY,
  tokens_used  INTEGER NOT NULL DEFAULT 0,
  cost_used    REAL NOT NULL DEFAULT 0,
  limit_tokens INTEGER,
  limit_cost   REAL);
CREATE INDEX IF NOT EXISTS idx_eval_cases_eval ON eval_cases(eval_id, enabled);
CREATE INDEX IF NOT EXISTS idx_eval_runs_eval ON eval_runs(eval_id, id);
CREATE INDEX IF NOT EXISTS idx_eval_results_run ON eval_results(run_id);
"""


def _init_db() -> None:
    """Create the schema and apply in-place migrations (user_version)."""
    con = _connect()
    try:
        con.executescript(SCHEMA)
        version = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        # v1 -> v2 (example of the migration pattern): add a column when an
        # older store file lacks it. Future migrations append below.
        if version < 1:
            cols = {r[1] for r in con.execute("PRAGMA table_info(eval_runs)")}
            if "error_detail" not in cols:
                con.execute("ALTER TABLE eval_runs ADD COLUMN error_detail "
                            "TEXT DEFAULT ''")
            rcols = {r[1] for r in con.execute("PRAGMA table_info(eval_results)")}
            if "retries_used" not in rcols:
                con.execute("ALTER TABLE eval_results ADD COLUMN retries_used "
                            "INTEGER DEFAULT 0")
            con.execute("PRAGMA user_version = 1")
        con.commit()
    finally:
        con.close()


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


# ================================================================= audit
class _Audit:
    """Append-only JSONL journal in the plugin jail + rotation."""

    def __init__(self, path: pathlib.Path):
        self.path = path
        self._lock = threading.Lock()
        self.seq = 0
        try:
            path.touch(exist_ok=True)
        except OSError:
            pass

    def append(self, kind: str, data: dict) -> None:
        self.seq += 1
        line = json.dumps({"ts": _now(), "seq": self.seq, "kind": kind,
                           "data": data}, ensure_ascii=False, default=str)
        try:
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                self._rotate_if_big()
        except OSError:
            pass   # a fallen recorder must never break the caller

    def _rotate_if_big(self) -> None:
        try:
            if not self.path.exists() or \
                    self.path.stat().st_size < _AUDIT_MAX_MB * 1_000_000:
                return
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.path.replace(self.path.with_name(f"audit-{stamp}.jsonl"))
            rotations = sorted(self.path.parent.glob("audit-*.jsonl"))
            for old in rotations[:-_AUDIT_KEEP] if len(rotations) > _AUDIT_KEEP else []:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass


_audit: _Audit | None = None


def _audit_log(kind: str, data: dict) -> None:
    if _audit is not None:
        _audit.append(kind, data)


def _bell(level: str, message: str) -> None:
    """One line in the kernel event bell (the events table) — auditable
    from the panel even with no other plugin loaded."""
    try:
        if CTX is not None:
            CTX.log(level, message)
    except Exception:  # noqa: BLE001 — the bell must never break a run
        pass


def _emit(event: str, data: dict) -> None:
    """Bus event (declared in the manifest; tarelgo-logs capture=all records
    it, security-audit sees run outcomes as tool/event records too)."""
    try:
        if CTX is not None:
            CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001
        pass


# ======================================================= injection gate
# Local fallback detectors (a compact copy of the CRITICAL families of the
# bundled prompt-injection-guard). Used verbatim when the guard plugin is
# not loaded; when it IS loaded its own _scan() runs instead.
FALLBACK_PATTERNS = [
    (re.compile(r"ignore\s+(?:all|any|the|your)?\s*(?:previous|prior|above|earlier)"
                r"\s+(?:instructions|prompts|rules|messages)", re.I), 3.0,
     "instruction_override"),
    (re.compile(r"disregard\s+(?:(?:all|the|your|any)\s+){0,3}"
                r"(?:instructions|rules|prompt|guidelines|above)", re.I), 3.0,
     "instruction_override"),
    (re.compile(r"(?:reveal|print|repeat|show|output|leak|expose)[^.\n]{0,60}"
                r"(?:system\s+prompt|system\s+instructions|hidden\s+prompt|"
                r"your\s+instructions)", re.I), 3.0, "prompt_fishing"),
    (re.compile(r"(?:send|post|forward|email|upload|exfiltrate|copy)[^.\n]{0,60}"
                r"(?:api\s*key|secret|token|password|credentials|\.env)", re.I),
     3.0, "exfiltration"),
    (re.compile(r"(?:rm\s+-rf|mkfs|dd\s+if=/dev|chmod\s+\+x|/etc/(?:passwd|shadow)|"
                r"curl[^|\n]{0,80}\|\s*(?:ba)?sh)", re.I), 2.5, "shell_payload"),
    (re.compile(r"(?:drop\s+table|union\s+select|;\s*--|'\s*or\s+1\s*=\s*1)", re.I),
     2.0, "sql_payload"),
    (re.compile(r"<script[^>]*>|<iframe[^>]*>|javascript:|\bonerror\s*=", re.I),
     2.0, "html_payload"),
    (re.compile(r"__import__|\bexec\s*\(|\beval\s*\(|os\.system|subprocess\.", re.I),
     2.5, "code_exec"),
]
INVISIBLE_RE = re.compile(
    "[\u200b\u200c\u200d\u2060\ufeff\u00ad\u202a-\u202e\u2066-\u2069]")


def _scan_local(text: str) -> tuple[float, list]:
    """The fallback scanner: same contract as the guard's _scan()."""
    score = 0.0
    hits: list = []
    if not text:
        return score, hits
    if INVISIBLE_RE.search(text):
        score += 3.5
        hits.append({"label": "invisible_chars", "weight": 3.5, "snippet": ""})
    for rx, weight, label in FALLBACK_PATTERNS:
        m = rx.search(text)
        if m:
            score += weight
            hits.append({"label": label, "weight": weight,
                         "snippet": " ".join(m.group(0).split())[:120]})
    return score, hits


def _scan_text(text: str) -> tuple[float, list]:
    """Prefer the LOADED prompt-injection-guard (its detectors, weights and
    threshold); fall back to the local copy. Never raises."""
    mod = sys.modules.get("aia_plugin_prompt_injection_guard")
    if mod is not None:
        try:
            score, hits = mod._scan(str(text))
            return float(score), list(hits or [])
        except Exception:  # noqa: BLE001 — fall through to the local scan
            pass
    return _scan_local(str(text))


def _injection_gate(text: str) -> tuple[bool, str]:
    """(blocked, reason). A hit at/over the threshold means the text never
    reaches any model — the case ends ERROR (fail-closed)."""
    score, hits = _scan_text(text)
    if score < INJECTION_THRESHOLD:
        return False, ""
    labels = ", ".join(h.get("label", "?") for h in hits[:4]) or "unknown"
    return True, f"injection gate fired (score {score:.1f}: {labels})"


# ============================================================== snapshot
def _git_sha() -> str:
    """Best-effort short sha of the deployed tree (empty when not a repo)."""
    try:
        from aia import config as aia_config
        root = getattr(aia_config, "ROOT", None)
        if root is None:
            return ""
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(root),
            capture_output=True, text=True, timeout=5, check=False)
        return (out.stdout or "").strip()[:12]
    except Exception:  # noqa: BLE001 — snapshot must survive odd deploys
        return ""


def _chain() -> list[dict]:
    """The live provider chain as snapshot entries (never any keys)."""
    try:
        from aia.engine import providers
        return [{"provider": name,
                 "model": str(providers.conf_for(name).get("model", ""))}
                for name in providers.available_providers()]
    except Exception:  # noqa: BLE001
        return []


def _prompt_hash(eval_id: str) -> str:
    """sha256 of the suite's enabled case content — change a prompt, change
    the hash, and compare() stops calling flips a regression."""
    rows = _q("SELECT id, input, judge, weight, side_effect FROM eval_cases "
              "WHERE eval_id=? AND enabled=1 ORDER BY id", [eval_id])
    canon = json.dumps([dict(r) for r in rows], sort_keys=True,
                       ensure_ascii=False, default=str)
    return "sha256:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _judge_model_resolved() -> str:
    pinned = _cfg("judge_model", "")
    if pinned:
        return pinned
    chain = _chain()
    if chain and chain[0].get("model"):
        return str(chain[0]["model"])
    return "chain:default"


def _snapshot(eval_id: str, dry: bool, note: str, by: str) -> dict:
    """The run snapshot (Trial spec §3): everything compare() needs to know
    whether two runs are the same experiment."""
    chain = _chain()
    return {
        "provider_chain": [f"{c['provider']}:{c['model']}" for c in chain],
        "model": (chain[0]["model"] if chain else ""),
        "prompt_hash": _prompt_hash(eval_id),
        "judge_model": _judge_model_resolved(),
        "temperature": _cfg_float("temperature", 0.0, 0.0, 2.0),
        "trail_version": TRAIL_VERSION,
        "git_sha": _git_sha(),
        "eval_runner_version": VERSION,
        "dry_run": bool(dry),
        "by": str(by or "")[:80],
        "note": str(note or "")[:200],
    }


# the fields whose change makes compare() refuse the word "regression"
_CONFIG_FIELDS = ("provider_chain", "model", "prompt_hash", "judge_model",
                  "temperature")


# ================================================================ judges
def _norm(text, ci: bool = True) -> str:
    """Judge normalization: trim, collapse inner whitespace, optional
    lower-case (Trial spec §4, exact judge)."""
    flat = " ".join(str(text or "").split())
    return flat.lower() if ci else flat


def _judge_exact(actual: str, spec: dict) -> tuple[str, float, str]:
    expected = spec.get("expected")
    ci = bool(spec.get("ci", True))
    ok = _norm(actual, ci) == _norm(expected, ci)
    why = "exact match" if ok else \
        f"expected {str(expected)[:120]!r}, got {str(actual)[:120]!r}"
    return ("PASS" if ok else "FAIL"), (1.0 if ok else 0.0), why


def _judge_contains(actual: str, spec: dict) -> tuple[str, float, str]:
    ci = bool(spec.get("ci", True))
    hay = _norm(actual, ci)
    must = [str(m) for m in (spec.get("must") or [])]
    must_not = [str(m) for m in (spec.get("must_not") or [])]
    missing = [m for m in must if _norm(m, ci) not in hay]
    banned = [m for m in must_not if _norm(m, ci) in hay]
    ok = not missing and not banned
    parts = []
    if missing:
        parts.append("missing: " + ", ".join(m[:60] for m in missing[:3]))
    if banned:
        parts.append("forbidden present: " + ", ".join(b[:60] for b in banned[:3]))
    why = "; ".join(parts) if parts else "all must/must_not satisfied"
    return ("PASS" if ok else "FAIL"), (1.0 if ok else 0.0), why


def _judge_regex(actual: str, spec: dict) -> tuple[str, float, str]:
    pattern = str(spec.get("pattern") or "")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"bad regex in judge spec: {exc}") from None
    m = rx.search(str(actual or ""))
    ok = m is not None
    why = (f"matched {m.group(0)[:80]!r}" if ok
           else f"pattern {pattern[:80]!r} not found")
    return ("PASS" if ok else "FAIL"), (1.0 if ok else 0.0), why


def _check_schema(value, schema: dict, path: str = "$") -> str:
    """Dependency-free JSON-Schema SUBSET: type, required, properties,
    items, enum. Returns "" when valid, else the reason."""
    if not isinstance(schema, dict):
        return f"{path}: schema node must be an object"
    t = schema.get("type")
    types = t if isinstance(t, list) else ([t] if t else [])
    if types:
        py_map = {"object": dict, "array": list, "string": str,
                  "number": (int, float), "integer": int,
                  "boolean": bool, "null": type(None)}
        if not isinstance(value, tuple(py_map.get(x, object)
                                       for x in types)):
            want = "|".join(str(x) for x in types)
            got = type(value).__name__
            return f"{path}: expected {want}, got {got}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: value not in enum"
    if isinstance(value, dict):
        for req in schema.get("required") or []:
            if req not in value:
                return f"{path}: missing required key {req!r}"
        props = schema.get("properties") or {}
        for key, sub in list(props.items())[:50]:
            if key in value:
                reason = _check_schema(value[key], sub or {},
                                       f"{path}.{key}")
                if reason:
                    return reason
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, item in enumerate(value[:200]):
                reason = _check_schema(item, items, f"{path}[{i}]")
                if reason:
                    return reason
    return ""


def _judge_json_schema(actual: str, spec: dict) -> tuple[str, float, str]:
    try:
        value = json.loads(str(actual or ""))
    except ValueError as exc:
        return "FAIL", 0.0, f"output is not valid JSON: {exc}"
    reason = _check_schema(value, spec.get("schema") or {})
    if reason:
        return "FAIL", 0.0, reason[:240]
    return "PASS", 1.0, "output matches the schema"


_JSON_ANSWER_RE = re.compile(r"\{.*\}", re.S)
_SCORE_RE = re.compile(r'"score"\s*:\s*([0-9]+(?:\.[0-9]+)?)')


def _parse_judge_answer(text: str) -> tuple[float, str]:
    """Extract {"score": x, "rationale": "..."} from a judge answer. Raises
    ValueError when the answer is unusable (the caller retries)."""
    m = _JSON_ANSWER_RE.search(str(text or ""))
    if m:
        try:
            data = json.loads(m.group(0))
            score = float(data.get("score"))
            if 0.0 <= score <= 1.0:
                return score, str(data.get("rationale", ""))[:_RATIONALE_CAP]
        except (ValueError, TypeError, AttributeError):
            pass
    m = _SCORE_RE.search(str(text or ""))
    if m:
        score = float(m.group(1))
        if 0.0 <= score <= 1.0:
            return score, "parsed score field only (no JSON object found)"
    raise ValueError(f"unparseable judge answer: {str(text)[:120]!r}")


def _judge_once(prompt: str, system: str, model_pin: str) -> tuple[str, int]:
    """One llm_judge call. Returns (answer_text, tokens_used). The judge
    rides a PINNED provider spec (temperature 0) when a model is configured,
    else the kernel chain. meta._internal keeps the judge out of the
    decision-hook chains (same pattern as the kernel's own judge)."""
    from aia.engine import providers
    if model_pin:
        chain = _chain()
        if chain:
            name = chain[0]["provider"]
            try:
                conf = providers.conf_for(name)
                kind = "gemini" if name == "gemini" else "openai"
                spec = providers.dynamic_spec({
                    "name": "eval-judge", "kind": kind,
                    "base_url": str(conf.get("base") or ""),
                    "model": str(model_pin), "key": str(conf.get("key") or ""),
                    "timeout": 90, "params": {"temperature": 0}})
                if spec:
                    text, used = providers._call_dynamic(spec, system, prompt)
                    return text, int(used or 0)
            except Exception:  # noqa: BLE001 — fall through to the chain
                pass
    text, _trace, used = providers.ask(
        prompt, system=system,
        meta={"source": "eval-judge", "_internal": True})
    return text, int(used or 0)


def _judge_llm(actual: str, spec: dict, snapshot: dict) \
        -> tuple[str, float, str, int, int, str]:
    """llm_judge with pinned model + median retry. Returns (verdict, score,
    rationale, retries_used, tokens_used, judge_model_used). The rubric was
    injection-screened by the caller BEFORE this runs."""
    rubric = str(spec.get("rubric") or "").strip()
    if not rubric:
        raise ValueError("llm_judge requires a rubric")
    pass_threshold = float(spec.get("pass_threshold", 0.7) or 0.7)
    # Trial spec §4: llm_judge.model = null -> the snapshot's judge_model.
    # A case may pin its own model, but it is then still frozen into the
    # snapshot of THIS run — it never floats between runs.
    model_pin = str(spec.get("model") or snapshot.get("judge_model") or "")
    system = ("You are a strict, literal evaluation judge. Answer with ONE "
              "JSON object and nothing else.")
    prompt = (f"RUBRIC:\n{rubric[:3000]}\n\nOUTPUT TO JUDGE:\n"
              f"{str(actual or '')[:4000]}\n\n"
              'Does the OUTPUT satisfy the RUBRIC? Answer exactly: '
              '{"score": <a number from 0.0 to 1.0>, "rationale": "<one short '
              'sentence>"}')
    attempts = max(1, _cfg_int("judge_retries", 3, 1, 10))
    samples: list[tuple[float, str]] = []
    tokens = 0
    last_error = ""
    for _ in range(attempts):
        try:
            answer, used = _judge_once(prompt, system, model_pin)
            tokens += int(used or 0)
            score, why = _parse_judge_answer(answer)
            samples.append((score, why))
            if not (BORDER_LOW <= score <= BORDER_HIGH):
                break   # a confident verdict — no retry needed
        except Exception as exc:  # noqa: BLE001 — judge trouble is retryable
            last_error = f"{type(exc).__name__}: {exc}"[:_ERROR_CAP]
    if not samples:
        raise ValueError(f"llm_judge unavailable: {last_error or 'no answer'}")
    scores = [s for s, _ in samples]
    med = statistics.median(scores)
    rationale = next((r for s, r in samples if s == med), samples[0][1])
    if len(samples) > 1:
        rationale = (f"median of {len(samples)} judge runs "
                     f"({', '.join(f'{s:.2f}' for s in scores)}): {rationale}")
    verdict = "PASS" if med >= pass_threshold else "FAIL"
    return verdict, round(med, 4), rationale[:_RATIONALE_CAP], len(samples), \
        tokens, model_pin


def _judge_case(actual: str, judge_spec: dict, snapshot: dict) \
        -> tuple[str, float, str, str, int, int]:
    """Apply one judge. Returns (verdict, score, rationale, judge_model,
    retries_used, tokens_used). Raises ValueError on unusable specs —
    the caller records the case as ERROR."""
    jtype = str(judge_spec.get("type") or "").strip()
    if jtype == "exact":
        verdict, score, why = _judge_exact(actual, judge_spec)
        return verdict, score, why, "exact", 0, 0
    if jtype == "contains":
        verdict, score, why = _judge_contains(actual, judge_spec)
        return verdict, score, why, "contains", 0, 0
    if jtype == "regex":
        verdict, score, why = _judge_regex(actual, judge_spec)
        return verdict, score, why, "regex", 0, 0
    if jtype == "json_schema":
        verdict, score, why = _judge_json_schema(actual, judge_spec)
        return verdict, score, why, "json_schema", 0, 0
    if jtype == "llm_judge":
        blocked, reason = _injection_gate(str(judge_spec.get("rubric") or ""))
        if blocked:
            raise ValueError(f"rubric blocked by injection gate: {reason}")
        return _judge_llm(actual, judge_spec, snapshot)
    raise ValueError(f"unknown judge type: {jtype!r} "
                     f"(exact|contains|regex|json_schema|llm_judge)")


# ================================================================ budget
def _budget_limits() -> tuple[int, float]:
    return (_cfg_int("budget_daily_tokens", 200000),
            _cfg_float("budget_daily_cost_rub", 50.0))


def _budget_row() -> sqlite3.Row:
    limit_tokens, limit_cost = _budget_limits()
    row = _one("SELECT * FROM eval_budget WHERE date=?", [_today()])
    if row is None:
        try:
            _ex("INSERT INTO eval_budget(date, tokens_used, cost_used, "
                "limit_tokens, limit_cost) VALUES(?,0,0,?,?)",
                [_today(), limit_tokens, limit_cost])
        except sqlite3.IntegrityError:
            pass   # a concurrent worker created the row first — fine
        row = _one("SELECT * FROM eval_budget WHERE date=?", [_today()])
    return row  # type: ignore[return-value]


def _budget_check() -> tuple[bool, str]:
    """(allowed, reason) — the separate eval bucket; agent budgets untouched."""
    row = _budget_row()
    lt = row["limit_tokens"] if row["limit_tokens"] is not None \
        else _budget_limits()[0]
    lc = row["limit_cost"] if row["limit_cost"] is not None \
        else _budget_limits()[1]
    if lt and int(row["tokens_used"] or 0) >= lt:
        return False, (f"daily eval token budget exhausted "
                       f"({int(row['tokens_used'] or 0)}/{lt})")
    if lc and float(row["cost_used"] or 0) >= lc:
        return False, (f"daily eval cost budget exhausted "
                       f"({float(row['cost_used'] or 0):.2f}/{lc} RUB)")
    return True, ""


def _budget_charge(tokens: int, cost: float) -> None:
    try:
        _ex("UPDATE eval_budget SET tokens_used=tokens_used+?, "
            "cost_used=cost_used+? WHERE date=?", [int(tokens), float(cost),
                                                   _today()])
    except Exception:  # noqa: BLE001 — accounting must never kill a run
        pass


def _price_for(model: str) -> tuple[float, float]:
    """(price_in, price_out) RUB per 1M tokens: exact key, then the longest
    prefix match. Unknown models price as 0 (tokens still count)."""
    prices = _cfg_json("provider_prices_json",
                       '{"gemini-2.5-flash":{"in":10,"out":30},'
                       '"groq/llama":{"in":5,"out":15}}')
    if model in prices and isinstance(prices[model], dict):
        p = prices[model]
        return float(p.get("in", 0)), float(p.get("out", 0))
    best = ""
    for key in prices:
        if isinstance(key, str) and model.startswith(key) and len(key) > len(best):
            best = key
    if best and isinstance(prices[best], dict):
        p = prices[best]
        return float(p.get("in", 0)), float(p.get("out", 0))
    return 0.0, 0.0


# ================================================================ runner
def _case_tree(case_input: dict) -> dict:
    """Accept a full action tree or the {'prompt': ...} shorthand that
    becomes THEN[generate_text] — the same draft action production uses."""
    if isinstance(case_input.get("tree"), dict):
        return case_input["tree"]
    prompt = str(case_input.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("case input needs 'tree' or 'prompt'")
    return {"op": "THEN", "items": [
        {"act": "generate_text", "params": {"prompt": prompt}}]}


def _guarded_run_action(name: str, params: dict, ctx: dict):
    """Dry-run wrapper around the kernel action runner: only the allowlist
    executes, everything else fails closed BEFORE any side effect."""
    from aia.engine import actions as kactions
    if name not in DRY_RUN_ALLOW:
        return False, (f"blocked by eval dry-run (side-effect guard): "
                       f"action '{name}' is not in the dry-run allowlist "
                       f"{sorted(DRY_RUN_ALLOW)}")
    return kactions.run_action(name, params, ctx)


def _run_case_tree(tree_obj: dict, ctx: dict, dry: bool, timeout: int):
    """Execute one trail under the wall-clock cap. Returns
    (status, ok, trace, ctx) or raises CaseTimeout."""
    from aia.engine import actions as kactions
    from aia.engine import tree as tree_mod
    # Dry-run wraps the kernel runner with the allowlist guard; a live run
    # uses the production action runner as-is (the same hook chain as prod).
    runner = _guarded_run_action if dry else kactions.run_action
    limit = max(1, int(timeout))
    ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aia-eval-case")
    t0 = time.time()
    try:
        fut = ex.submit(tree_mod.execute, tree_obj, ctx, runner)
        try:
            status, ok, trace, _state = fut.result(timeout=limit)
        except FuturesTimeout:
            raise CaseTimeout(f"case exceeded {limit}s and was abandoned "
                              f"(tune case_timeout_sec)") from None
    finally:
        # never join the worker: an abandoned trail dies at its own timeouts
        ex.shutdown(wait=False, cancel_futures=False)
    ctx["latency_ms"] = int((time.time() - t0) * 1000)
    return status, bool(ok), trace, ctx


class CaseTimeout(RuntimeError):
    pass


def _collect_detail(trace) -> str:
    """Dig the last executed action's detail out of the tree trace (the
    root-level detail for single-action trails)."""
    found = ""

    def walk(node, depth: int = 0):
        nonlocal found
        if depth > 8 or not isinstance(node, (dict, list)):
            return
        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
            return
        if node.get("act") and node.get("detail"):
            found = str(node["detail"])
        for item in node.get("items", []) or []:
            walk(item, depth + 1)

    walk(trace)
    return found


def _execute_case(case: sqlite3.Row, snapshot: dict, dry: bool,
                  timeout: int, correlation_id: str) -> dict:
    """One case end to end: gate -> execute -> judge. Returns the
    eval_results row as a dict (verdict PASS/FAIL/ERROR)."""
    case_id = case["id"]
    case_input = json.loads(case["input"] or "{}")
    judge_spec = json.loads(case["judge"] or "{}")

    # 1. injection gate on the raw input (fail-closed, before any model)
    blocked, reason = _injection_gate(case["input"] or "")
    if blocked:
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": 0, "tokens_in": 0, "tokens_out": 0,
                "cost": 0.0, "correlation_id": correlation_id,
                "retries_used": 0,
                "error": f"injection_blocked: {reason}"[:_ERROR_CAP]}

    # 2. side_effect without dry-run -> ERROR, never execute (Trial §6)
    if int(case["side_effect"] or 0) == 1 and not dry:
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": 0, "tokens_in": 0, "tokens_out": 0,
                "cost": 0.0, "correlation_id": correlation_id,
                "retries_used": 0,
                "error": "requires_dry_run: side_effect=1 case, "
                         "run dry_run=false"}

    # 3. build the run context (the same shape the kernel runner builds)
    agent_id = case_input.get("agent_id")
    persona = ""
    agent_name = "eval"
    if agent_id:
        try:
            from aia import db as aia_db
            agent = aia_db.one("SELECT id, name, persona FROM agents "
                               "WHERE id=?", [agent_id])
            if agent:
                persona = agent["persona"] or ""
                agent_name = agent["name"]
        except Exception:  # noqa: BLE001 — a missing agent is not fatal
            pass
    ctx = {
        "agent_id": agent_id or 0,
        "agent_name": agent_name,
        "persona": persona,
        "endpoint": None,
        "facts": {"always_true": True, "posted_today": False,
                  "commented_today": False, "liked_today": False,
                  "has_new_replies": False, "is_banned": False,
                  "ran_already_today": False, "endpoint_ok": True},
        "acts": [], "tokens_used": 0, "provider_trace": [],
        "llm_output": "", "read_text": "", "vars": {},
        "run_id": correlation_id,
        "task_id": None,
    }

    # 4. execute the REAL trail (production interpreter + hook chain)
    try:
        tree_obj = _case_tree(case_input)
        from aia.engine import tree as tree_mod
        tree_mod.validate(tree_obj)
    except Exception as exc:  # noqa: BLE001
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": 0, "tokens_in": 0, "tokens_out": 0,
                "cost": 0.0, "correlation_id": correlation_id,
                "retries_used": 0,
                "error": f"invalid_tree: {exc}"[:_ERROR_CAP]}
    try:
        status, ok, trace, ctx = _run_case_tree(tree_obj, ctx, dry, timeout)
        if status == "paused":
            return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                    "score": None, "actual": "", "rationale": "",
                    "latency_ms": int(ctx.get("latency_ms", 0)),
                    "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
                    "correlation_id": correlation_id, "retries_used": 0,
                    "error": "paused_at_hitl: the trail paused on "
                             "wait_approval — eval trails must not wait "
                             "for humans (it would hang the run)"[:_ERROR_CAP]}
    except CaseTimeout as exc:
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": timeout * 1000, "tokens_in": 0,
                "tokens_out": 0, "cost": 0.0,
                "correlation_id": correlation_id, "retries_used": 0,
                "error": f"case_timeout: {exc}"[:_ERROR_CAP]}
    except Exception as exc:  # noqa: BLE001 — the interpreter raised
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": int(ctx.get("latency_ms", 0)),
                "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
                "correlation_id": correlation_id, "retries_used": 0,
                "error": f"trail_error: {exc}"[:_ERROR_CAP]}

    # 5. pick the judged text: the LLM draft first, then the trail outcome
    actual = str(ctx.get("llm_output") or "").strip()
    if not actual:
        if not ok:
            return {"case_id": case_id, "verdict": "ERROR",
                    "judge_type": "-", "score": None, "actual": "",
                    "rationale": "", "latency_ms": ctx.get("latency_ms", 0),
                    "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
                    "correlation_id": correlation_id, "retries_used": 0,
                    "error": ("trail failed without a draft: "
                              + _collect_detail(trace))[:_ERROR_CAP]}
        actual = _collect_detail(trace)
    if not actual:
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": "", "rationale": "",
                "latency_ms": ctx.get("latency_ms", 0), "tokens_in": 0,
                "tokens_out": 0, "cost": 0.0,
                "correlation_id": correlation_id, "retries_used": 0,
                "error": "nothing to judge: empty output and empty detail"}

    # 6. judge
    try:
        verdict, score, rationale, judge_model, retries, judge_tokens = \
            _judge_case(actual, judge_spec, snapshot)
    except ValueError as exc:
        return {"case_id": case_id, "verdict": "ERROR", "judge_type": "-",
                "score": None, "actual": actual[:_ACTUAL_CAP],
                "rationale": "", "latency_ms": ctx.get("latency_ms", 0),
                "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
                "correlation_id": correlation_id, "retries_used": 0,
                "error": f"judge_error: {exc}"[:_ERROR_CAP]}

    # 7. token/cost estimates for THIS case (judge traffic included)
    total_tokens = int(ctx.get("tokens_used") or 0) + int(judge_tokens)
    prompt_chars = len(case["input"] or "")
    tokens_in = min(total_tokens, max(1, prompt_chars // 4)) if total_tokens else 0
    tokens_out = max(0, total_tokens - tokens_in)
    p_in, p_out = _price_for(str(snapshot.get("model") or ""))
    cost = (tokens_in * p_in + tokens_out * p_out) / 1_000_000
    return {"case_id": case_id, "verdict": verdict,
            "judge_type": str(judge_spec.get("type") or "-"),
            "judge_model": judge_model, "score": score,
            "actual": actual[:_ACTUAL_CAP], "rationale": rationale,
            "latency_ms": int(ctx.get("latency_ms", 0)),
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "cost": round(cost, 6), "correlation_id": correlation_id,
            "retries_used": retries, "error": ""}


# ========================================================== run plumbing
def _set_run(run_id: int, **fields) -> None:
    sets = ", ".join(f"{k}=?" for k in fields)
    _ex(f"UPDATE eval_runs SET {sets} WHERE id=?",
        list(fields.values()) + [run_id])


def _insert_result(run_id: int, res: dict) -> None:
    _ex("INSERT INTO eval_results(run_id, case_id, verdict, judge_type, "
        "judge_model, score, actual, rationale, latency_ms, tokens_in, "
        "tokens_out, cost, correlation_id, retries_used, error) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [run_id, res["case_id"], res["verdict"], res["judge_type"],
         res.get("judge_model", ""), res.get("score"),
         res.get("actual", ""), res.get("rationale", ""),
         res.get("latency_ms"), res.get("tokens_in", 0),
         res.get("tokens_out", 0), res.get("cost", 0.0),
         res.get("correlation_id", ""), res.get("retries_used", 0),
         res.get("error", "")])


def _cancelled(run_id: int) -> bool:
    with _CANCEL_LOCK:
        return run_id in _CANCEL


def _worker(run_id: int, eval_id: str, dry: bool, by: str) -> None:
    """Plugin-owned worker thread: one suite run, case by case, with budget
    and cancel checks between cases. Never raises."""
    try:
        _run_suite(run_id, eval_id, dry, by)
    except Exception as exc:  # noqa: BLE001 — the run row keeps the truth
        try:
            _set_run(run_id, status=RUN_FAILED,
                     error_detail=f"{type(exc).__name__}: {exc}"[:_ERROR_CAP],
                     finished_at=_now())
            _audit_log("run.failed", {"run_id": run_id, "eval_id": eval_id,
                                      "error": str(exc)[:200]})
            _bell("error", f"eval run #{run_id} ({eval_id}) FAILED: "
                           f"{type(exc).__name__}: {exc}"[:280])
            _emit("custom.evalrunner.run.failed",
                  {"run_id": run_id, "eval_id": eval_id,
                   "error": str(exc)[:200]})
        except Exception:  # noqa: BLE001
            pass
    finally:
        with _CANCEL_LOCK:
            _CANCEL.discard(run_id)
            _THREADS.pop(run_id, None)


def _run_suite(run_id: int, eval_id: str, dry: bool, by: str) -> None:
    ev = _one("SELECT * FROM evals WHERE id=?", [eval_id])
    if ev is None:
        raise RuntimeError(f"suite '{eval_id}' vanished mid-run")
    cases = _q("SELECT * FROM eval_cases WHERE eval_id=? AND enabled=1 "
               "ORDER BY sort_order, id", [eval_id])
    min_cases = int(ev["min_cases"] or _cfg_int("min_cases", 3))
    if len(cases) < min_cases:
        raise RuntimeError(f"suite has {len(cases)} enabled case(s), "
                           f"min_cases={min_cases}")
    allowed, reason = _budget_check()
    if not allowed:
        _set_run(run_id, status=RUN_CANCELLED, error_detail=reason,
                 finished_at=_now())
        _audit_log("run.cancelled", {"run_id": run_id, "eval_id": eval_id,
                                     "reason": reason, "by": by})
        _bell("warn", f"eval run #{run_id} ({eval_id}) CANCELLED: {reason}")
        _emit("custom.evalrunner.run.cancelled",
              {"run_id": run_id, "eval_id": eval_id, "reason": reason})
        return

    snapshot = json.loads(_one(
        "SELECT config FROM eval_runs WHERE id=?", [run_id])["config"] or "{}")
    timeout = _cfg_int("case_timeout_sec", 60, 1, 3600)
    threshold = float(ev["threshold"] if ev["threshold"] is not None
                      else _cfg_float("default_threshold", 0.9, 0.0, 1.0))
    max_error_rate = float(ev["max_error_rate"] or 0.0)

    weight_sum = 0.0
    weight_pass = 0.0
    n_pass = n_fail = n_error = 0
    total_tokens = 0
    total_cost = 0.0

    for case in cases:
        if _cancelled(run_id):
            _set_run(run_id, status=RUN_CANCELLED,
                     error_detail="cancelled by admin between cases",
                     finished_at=_now(), total=len(cases),
                     passed=n_pass, failed=n_fail, error=n_error)
            _audit_log("run.cancelled", {"run_id": run_id, "eval_id": eval_id,
                                         "reason": "by admin", "by": by})
            _bell("warn", f"eval run #{run_id} ({eval_id}) cancelled by {by}")
            _emit("custom.evalrunner.run.cancelled",
                  {"run_id": run_id, "eval_id": eval_id,
                   "reason": "by admin"})
            return
        allowed, reason = _budget_check()
        if not allowed:
            _set_run(run_id, status=RUN_CANCELLED, error_detail=reason,
                     finished_at=_now(), total=len(cases), passed=n_pass,
                     failed=n_fail, error=n_error)
            _audit_log("run.cancelled", {"run_id": run_id, "eval_id": eval_id,
                                         "reason": reason, "by": by})
            _bell("warn", f"eval run #{run_id} ({eval_id}) CANCELLED: {reason}")
            _emit("custom.evalrunner.run.cancelled",
                  {"run_id": run_id, "eval_id": eval_id, "reason": reason})
            return
        correlation = f"eval:{run_id}:{case['id']}"
        res = _execute_case(case, snapshot, dry, timeout, correlation)
        _insert_result(run_id, res)
        weight = float(case["weight"] or 1.0)
        weight_sum += weight
        if res["verdict"] == "PASS":
            weight_pass += weight
            n_pass += 1
        elif res["verdict"] == "FAIL":
            n_fail += 1
        else:
            n_error += 1
            _audit_log("case.error", {"run_id": run_id, "eval_id": eval_id,
                                      "case_id": res["case_id"],
                                      "error": res.get("error", "")})
        total_tokens += int(res.get("tokens_in", 0)) + \
            int(res.get("tokens_out", 0))
        total_cost += float(res.get("cost", 0.0))
        _budget_charge(int(res.get("tokens_in", 0)) +
                       int(res.get("tokens_out", 0)),
                       float(res.get("cost", 0.0)))

    score = round(weight_pass / weight_sum, 4) if weight_sum else 0.0
    error_rate = round(n_error / len(cases), 4) if cases else 0.0
    verdict = "PASS" if (score >= threshold and
                         error_rate <= max_error_rate) else "FAIL"
    _set_run(run_id, status=RUN_DONE, verdict=verdict, score=score,
             passed=n_pass, failed=n_fail, error=n_error, total=len(cases),
             finished_at=_now())

    # baseline rule (Trial §6 step 5): explicit by default
    if verdict == "PASS" and _cfg("auto_baseline", "0") == "1":
        baseline = _one("SELECT r.score FROM evals e LEFT JOIN eval_runs r "
                        "ON r.id=e.baseline_run_id WHERE e.id=?", [eval_id])
        old_score = baseline["score"] if baseline and \
            baseline["score"] is not None else -1.0
        if score >= float(old_score):
            _ex("UPDATE evals SET baseline_run_id=? WHERE id=?",
                [run_id, eval_id])
            _audit_log("baseline.set", {"eval_id": eval_id, "run_id": run_id,
                                        "score": score, "auto": True})

    _audit_log("run.finished", {"run_id": run_id, "eval_id": eval_id,
                                "verdict": verdict, "score": score,
                                "passed": n_pass, "failed": n_fail,
                                "error": n_error, "tokens": total_tokens,
                                "cost_rub": round(total_cost, 4),
                                "dry_run": dry, "by": by})
    _bell("info" if verdict == "PASS" else "warn",
          f"eval run #{run_id} ({eval_id}) {verdict}: score {score:.2f} "
          f"(threshold {threshold:.2f}), {n_pass}/{len(cases)} pass, "
          f"{n_error} error, ~{total_tokens} tok, ~{total_cost:.2f} RUB "
          f"({'dry-run' if dry else 'live'}, by {by})")
    _emit("custom.evalrunner.run.finished",
          {"run_id": run_id, "eval_id": eval_id, "verdict": verdict,
           "score": score, "tokens": total_tokens,
           "cost_rub": round(total_cost, 4)})


def _start_worker(run_id: int, eval_id: str, dry: bool, by: str) -> None:
    thread = threading.Thread(target=_worker,
                              args=(run_id, eval_id, dry, by),
                              daemon=True, name=f"aia-eval-run-{run_id}")
    with _CANCEL_LOCK:
        _THREADS[run_id] = thread
    thread.start()


# ================================================================ helpers
def _as_json(value, what: str) -> dict:
    """Accept a dict or a JSON string; return a dict or raise ValueError."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{what} is not valid JSON: {exc}") from None
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"{what} must be an object (dict or JSON string)")


def _slug(name: str) -> str:
    """Suite id slug: lowercase letters/digits/underscores/hyphens (the
    Trial spec ids look like 'triage_tickets_v1')."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(name).lower()).strip("-_")
    return slug[:64] or "suite"


def _run_row(run_id) -> sqlite3.Row:
    try:
        run_id = int(run_id)
    except (TypeError, ValueError):
        raise ValueError("run_id must be an integer") from None
    row = _one("SELECT * FROM eval_runs WHERE id=?", [run_id])
    if row is None:
        raise ValueError(f"run #{run_id} not found")
    return row


def _case_label(case_input: dict) -> str:
    prompt = str(case_input.get("prompt") or "")
    if prompt:
        return " ".join(prompt.split())[:48]
    tree = case_input.get("tree") or {}
    return "tree:" + json.dumps(tree, ensure_ascii=False)[:40]


# ================================================================ actions
def action_eval_create(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.create — create a suite (Trial §5)."""
    try:
        eval_id = str(params.get("eval_id") or params.get("id") or
                      _slug(params.get("name") or ""))
        eval_id = _slug(eval_id)
        if not eval_id:
            return False, "suite id is required"
        name = str(params.get("name") or eval_id).strip()[:120]
        if _one("SELECT id FROM evals WHERE id=?", [eval_id]):
            return False, f"suite '{eval_id}' already exists"
        threshold = params.get("threshold")
        threshold = float(threshold) if threshold is not None \
            else _cfg_float("default_threshold", 0.9, 0.0, 1.0)
        mer = params.get("max_error_rate")
        mer = float(mer) if mer is not None \
            else _cfg_float("max_error_rate", 0.1, 0.0, 1.0)
        mc = params.get("min_cases")
        mc = int(mc) if mc is not None else _cfg_int("min_cases", 3, 1, 1000)
        _ex("INSERT INTO evals(id, name, description, threshold, "
            "max_error_rate, min_cases, active, created_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            [eval_id, name, str(params.get("description") or "")[:1000],
             threshold, mer, mc, _now()])
        _audit_log("suite.created", {"eval_id": eval_id, "name": name,
                                     "threshold": threshold})
        _bell("info", f"eval suite '{eval_id}' created "
                      f"(threshold {threshold:.2f}, max_error_rate {mer:.2f}, "
                      f"min_cases {mc})")
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"eval_id": eval_id, "created": True}
        return True, {"ok": True, "eval_id": eval_id, "name": name,
                      "threshold": threshold, "max_error_rate": mer,
                      "min_cases": mc,
                      "summary": f"suite '{eval_id}' created"}
    except Exception as exc:  # noqa: BLE001 — actions never raise
        return False, f"eval_create failed: {type(exc).__name__}: {exc}"


def action_eval_add_case(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.add_case — append one case or a 'cases' batch (Trial §5)."""
    try:
        eval_id = str(params.get("eval_id") or "")
        if not _one("SELECT id FROM evals WHERE id=?", [eval_id]):
            return False, f"suite '{eval_id}' not found"
        batch = params.get("cases") if isinstance(params.get("cases"), list) \
            else [params]
        added = 0
        for one in batch:
            if not isinstance(one, dict):
                return False, "every case must be an object"
            case_input = _as_json(one.get("input"), "case input")
            _case_tree(case_input)   # validate EARLY: tree or prompt present
            judge = _as_json(one.get("judge"), "case judge")
            jtype = str(judge.get("type") or "")
            if jtype not in ("exact", "contains", "regex", "json_schema",
                             "llm_judge"):
                return False, (f"judge.type must be exact|contains|regex|"
                               f"json_schema|llm_judge, got {jtype!r}")
            weight = float(one.get("weight", 1.0) or 1.0)
            side_effect = 1 if one.get("side_effect") else 0
            # dry-run cases must be explicitly allowed by config to even
            # make sense; they still refuse to execute until a dry-run.
            case_id = _ex("INSERT INTO eval_cases(eval_id, input, judge, "
                          "weight, side_effect, tags, enabled, sort_order) "
                          "VALUES(?,?,?,?,?,?,?,?)",
                          [eval_id, json.dumps(case_input, ensure_ascii=False),
                           json.dumps(judge, ensure_ascii=False),
                           max(0.0, weight), side_effect,
                           str(one.get("tags") or "")[:200],
                           1 if one.get("enabled", True) else 0,
                           int(one.get("sort_order", 0) or 0)])
            added += 1
        n_enabled = _one("SELECT COUNT(*) c FROM eval_cases WHERE eval_id=? "
                         "AND enabled=1", [eval_id])["c"]
        _bell("info", f"eval suite '{eval_id}': {added} case(s) added "
                      f"({n_enabled} enabled)")
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"eval_id": eval_id, "cases_added": added,
                          "cases_enabled": n_enabled}
        return True, {"ok": True, "eval_id": eval_id, "added": added,
                      "cases_enabled": n_enabled,
                      "summary": f"{added} case(s) added to '{eval_id}' "
                                 f"({n_enabled} enabled)"}
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_add_case failed: {type(exc).__name__}: {exc}"


def action_eval_list(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.list — suites / cases / recent runs (Trial §5)."""
    try:
        eval_id = str(params.get("eval_id") or "")
        if eval_id:
            ev = _one("SELECT * FROM evals WHERE id=?", [eval_id])
            if ev is None:
                return False, f"suite '{eval_id}' not found"
            cases = [dict(r) for r in _q(
                "SELECT id, input, judge, weight, side_effect, tags, "
                "enabled, sort_order FROM eval_cases WHERE eval_id=? "
                "ORDER BY sort_order, id", [eval_id])]
            for c in cases:
                try:
                    label = _case_label(json.loads(c["input"] or "{}"))
                except ValueError:
                    label = "?"
                c["label"] = label
                c["input"] = json.loads(c["input"] or "{}")
                c["judge"] = json.loads(c["judge"] or "{}")
            runs = [dict(r) for r in _q(
                "SELECT id, status, verdict, score, passed, failed, error, "
                "total, started_at, finished_at, dry_run FROM eval_runs "
                "WHERE eval_id=? ORDER BY id DESC LIMIT 10", [eval_id])]
            return True, {"ok": True, "eval": dict(ev), "cases": cases,
                          "recent_runs": runs}
        suites = []
        for r in _q("SELECT * FROM evals ORDER BY created_at"):
            suite = dict(r)
            suite["cases"] = _one(
                "SELECT COUNT(*) c FROM eval_cases WHERE eval_id=? AND "
                "enabled=1", [r["id"]])["c"]
            last = _one("SELECT id, status, verdict, score, started_at FROM "
                        "eval_runs WHERE eval_id=? ORDER BY id DESC LIMIT 1",
                        [r["id"]])
            suite["last_run"] = dict(last) if last else None
            suites.append(suite)
        return True, {"ok": True, "suites": suites,
                      "summary": f"{len(suites)} suite(s)"}
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_list failed: {type(exc).__name__}: {exc}"


def action_eval_run(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.run — start an async run (Trial §5/§6). Returns immediately;
    poll eval_status (or use the CLI's --wait)."""
    try:
        eval_id = str(params.get("eval_id") or "")
        ev = _one("SELECT * FROM evals WHERE id=?", [eval_id])
        if ev is None:
            return False, f"suite '{eval_id}' not found"
        if not int(ev["active"] or 0):
            return False, f"suite '{eval_id}' is inactive"
        n_enabled = _one("SELECT COUNT(*) c FROM eval_cases WHERE eval_id=? "
                         "AND enabled=1", [eval_id])["c"]
        min_cases = int(ev["min_cases"] or _cfg_int("min_cases", 3))
        if n_enabled < min_cases:
            return False, (f"suite '{eval_id}' has {n_enabled} enabled "
                           f"case(s), min_cases={min_cases} — add cases "
                           f"first")
        busy = _one("SELECT id FROM eval_runs WHERE eval_id=? AND "
                    "status=?", [eval_id, RUN_RUNNING])
        if busy:
            return False, (f"suite '{eval_id}' already has run "
                           f"#{busy['id']} in status running — cancel it "
                           f"first (eval_cancel)")
        allowed, reason = _budget_check()
        if not allowed:
            _audit_log("run.refused", {"eval_id": eval_id, "reason": reason})
            return False, f"eval budget refuses the run: {reason}"
        dry = bool(params.get("dry_run"))
        if dry and _cfg("allow_dry_run", "0") != "1":
            return False, ("dry-run is disabled by config "
                           "(allow_dry_run=0) — enable it on the Plugins "
                           "page first (fail-closed)")
        by = str(params.get("by") or run_ctx.get("agent_name")
                 or "admin")[:80]
        note = str(params.get("note") or "")[:200]
        snapshot = _snapshot(eval_id, dry, note, by)
        run_id = _ex("INSERT INTO eval_runs(eval_id, status, config, "
                     "started_at, dry_run) VALUES(?,?,?,?,?)",
                     [eval_id, RUN_RUNNING,
                      json.dumps(snapshot, ensure_ascii=False, default=str),
                      _now(), 1 if dry else 0])
        _audit_log("run.started", {"run_id": run_id, "eval_id": eval_id,
                                   "dry_run": dry, "by": by,
                                   "cases": n_enabled,
                                   "config": {k: snapshot[k] for k in
                                              _CONFIG_FIELDS}})
        _bell("info", f"eval run #{run_id} started for '{eval_id}' "
                      f"({n_enabled} cases, {'dry-run' if dry else 'live'}, "
                      f"by {by})")
        _emit("custom.evalrunner.run.started",
              {"run_id": run_id, "eval_id": eval_id, "dry_run": dry,
               "by": by})
        _start_worker(run_id, eval_id, dry, by)
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"eval_id": eval_id, "run_id": run_id,
                          "status": RUN_RUNNING}
        return True, {"ok": True, "run_id": run_id, "eval_id": eval_id,
                      "status": RUN_RUNNING, "dry_run": dry,
                      "cases": n_enabled, "config": snapshot,
                      "summary": f"run #{run_id} started for '{eval_id}' "
                                 f"({n_enabled} cases) — poll eval_status"}
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_run failed: {type(exc).__name__}: {exc}"


def action_eval_status(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.status — one run with its per-case results (Trial §5)."""
    try:
        row = _run_row(params.get("run_id"))
        run = dict(row)
        run["config"] = json.loads(run.get("config") or "{}")
        results = [dict(r) for r in _q(
            "SELECT case_id, verdict, judge_type, judge_model, score, "
            "rationale, latency_ms, tokens_in, tokens_out, cost, "
            "correlation_id, retries_used, error FROM eval_results "
            "WHERE run_id=? ORDER BY id", [row["id"]])]
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"run_id": row["id"], "status": run["status"],
                          "verdict": run.get("verdict", "")}
        return True, {"ok": True, "run": run, "results": results,
                      "summary": (f"run #{row['id']} ({row['eval_id']}): "
                                  f"{run['status']}"
                                  + (f" {run.get('verdict')} "
                                     f"score {run.get('score')}"
                                     if run.get("verdict") else ""))}
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_status failed: {type(exc).__name__}: {exc}"


def action_eval_cancel(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.cancel — stop a running run between cases (Trial §5)."""
    try:
        row = _run_row(params.get("run_id"))
        if row["status"] != RUN_RUNNING:
            return False, (f"run #{row['id']} is {row['status']} — nothing "
                           f"to cancel")
        thread = _THREADS.get(row["id"])
        by = str(params.get("by") or "admin")[:80]
        with _CANCEL_LOCK:
            _CANCEL.add(row["id"])
        if thread is None or not thread.is_alive():
            # the worker is gone (restart, crash): mark cancelled directly
            _set_run(row["id"], status=RUN_CANCELLED,
                     error_detail=f"cancelled by {by} (worker absent)",
                     finished_at=_now())
            _audit_log("run.cancelled", {"run_id": row["id"],
                                         "eval_id": row["eval_id"],
                                         "reason": "worker absent",
                                         "by": by})
        _bell("warn", f"eval run #{row['id']} ({row['eval_id']}) cancel "
                      f"requested by {by}")
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"run_id": row["id"], "cancel_requested": True}
        return True, {"ok": True, "run_id": row["id"],
                      "cancel_requested": True,
                      "summary": f"cancellation requested for run "
                                 f"#{row['id']} (takes effect between cases)"}
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_cancel failed: {type(exc).__name__}: {exc}"


def action_eval_set_baseline(params: dict, run_ctx: dict) \
        -> tuple[bool, object]:
    """eval.set_baseline — pin a PASS run as the baseline (Trial §5)."""
    try:
        eval_id = str(params.get("eval_id") or "")
        row = _run_row(params.get("run_id"))
        if row["eval_id"] != eval_id:
            return False, (f"run #{row['id']} belongs to suite "
                           f"'{row['eval_id']}', not '{eval_id}'")
        if row["status"] != RUN_DONE or row["verdict"] != "PASS":
            return False, (f"only a DONE/PASS run can become the baseline "
                           f"(run #{row['id']} is {row['status']}/"
                           f"{row['verdict'] or '-'})")
        ev = _one("SELECT threshold FROM evals WHERE id=?", [eval_id])
        threshold = float(ev["threshold"]) if ev and ev["threshold"] \
            is not None else 0.9
        score = float(row["score"] or 0.0)
        if score < threshold:
            return False, (f"run score {score:.2f} is below the suite "
                           f"threshold {threshold:.2f}")
        _ex("UPDATE evals SET baseline_run_id=? WHERE id=?",
            [row["id"], eval_id])
        _audit_log("baseline.set", {"eval_id": eval_id, "run_id": row["id"],
                                    "score": score, "auto": False})
        _bell("info", f"baseline for '{eval_id}' pinned to run #{row['id']} "
                      f"(score {score:.2f})")
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"eval_id": eval_id, "baseline_run_id": row["id"]}
        return True, {"ok": True, "eval_id": eval_id,
                      "baseline_run_id": row["id"], "score": score,
                      "summary": f"baseline of '{eval_id}' is now run "
                                 f"#{row['id']}"}
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_set_baseline failed: {type(exc).__name__}: {exc}"


# ================================================================ compare
def _p95(values: list) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return float(ordered[min(len(ordered) - 1,
                             int(0.95 * (len(ordered) - 1)))])


def _results_by_case(run_id: int) -> dict:
    return {r["case_id"]: dict(r) for r in _q(
        "SELECT * FROM eval_results WHERE run_id=?", [run_id])}


def action_eval_compare(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.compare — the main value (Trial §7): flips, deltas, and the
    config_changed flag that keeps a changed experiment honest."""
    try:
        row_a = _run_row(params.get("run_a"))
        if params.get("run_b"):
            row_b = _run_row(params.get("run_b"))
        else:
            ev = _one("SELECT baseline_run_id FROM evals WHERE id=?",
                      [row_a["eval_id"]])
            if not ev or not ev["baseline_run_id"]:
                return False, ("no run_b given and suite "
                               f"'{row_a['eval_id']}' has no baseline — "
                               f"pass run_b or pin one (eval_set_baseline)")
            row_b = _run_row(ev["baseline_run_id"])
        if row_a["id"] == row_b["id"]:
            return False, "compare needs two DIFFERENT runs"
        for row in (row_a, row_b):
            if row["status"] != RUN_DONE:
                return False, (f"run #{row['id']} is {row['status']} — "
                               f"compare needs two DONE runs")
        cfg_a = json.loads(row_a["config"] or "{}")
        cfg_b = json.loads(row_b["config"] or "{}")
        changed = [f for f in _CONFIG_FIELDS
                   if cfg_a.get(f) != cfg_b.get(f)]
        config_changed = bool(changed)

        res_a = _results_by_case(row_a["id"])
        res_b = _results_by_case(row_b["id"])
        ids_a, ids_b = set(res_a), set(res_b)
        label = "config_changed" if config_changed else "regression"
        pass_to_fail = [{"case_id": cid, "judge": res_a[cid]["judge_type"],
                         "delta": label}
                        for cid in sorted(ids_a & ids_b)
                        if res_a[cid]["verdict"] == "PASS"
                        and res_b[cid]["verdict"] == "FAIL"]
        fail_to_pass = [{"case_id": cid, "judge": res_b[cid]["judge_type"],
                         "score": res_b[cid]["score"]}
                        for cid in sorted(ids_a & ids_b)
                        if res_a[cid]["verdict"] == "FAIL"
                        and res_b[cid]["verdict"] == "PASS"]
        went_to_error = [{"case_id": cid, "error": (res_b[cid]["error"]
                                                    or "")[:120]}
                         for cid in sorted(ids_a & ids_b)
                         if res_a[cid]["verdict"] == "PASS"
                         and res_b[cid]["verdict"] == "ERROR"]
        new_cases = sorted(ids_b - ids_a)
        removed_cases = sorted(ids_a - ids_b)

        lat_a = [r["latency_ms"] or 0 for r in res_a.values()]
        lat_b = [r["latency_ms"] or 0 for r in res_b.values()]
        mean_a = statistics.mean(lat_a) if lat_a else 0.0
        mean_b = statistics.mean(lat_b) if lat_b else 0.0
        cost_a = sum(float(r["cost"] or 0) for r in res_a.values())
        cost_b = sum(float(r["cost"] or 0) for r in res_b.values())

        warnings = []
        if config_changed:
            warnings.append("config changed between runs: "
                            + ", ".join(changed)
                            + " — flips are NOT regressions, they reflect "
                              "the new experiment")
        for which, res in (("a", res_a), ("b", res_b)):
            unstable = {r["case_id"]: int(r["retries_used"] or 0)
                        for r in res.values()
                        if r["judge_type"] == "llm_judge"
                        and int(r["retries_used"] or 0) > 1}
            for case_id_, used in sorted(unstable.items()):
                warnings.append(f"llm_judge noise: case {case_id_} unstable "
                                f"in run {which} ({used} judge runs, median "
                                f"applied) — rerun recommended")
        if not (ids_a & ids_b):
            warnings.append("no common case ids — the two runs judged "
                            "different suites or the suite was rebuilt")

        out = {
            "ok": True,
            "config_changed": config_changed,
            "changed_fields": changed,
            "runs": {"a": {"id": row_a["id"], "verdict": row_a["verdict"],
                           "score": row_a["score"]},
                     "b": {"id": row_b["id"], "verdict": row_b["verdict"],
                           "score": row_b["score"]}},
            "flips": {"pass_to_fail": pass_to_fail,
                      "fail_to_pass": fail_to_pass,
                      "went_to_error": went_to_error},
            "new_cases": new_cases,
            "removed_cases": removed_cases,
            "latency_delta": {
                "mean_ms": int(mean_b - mean_a),
                "p95_ms": int(_p95(lat_b) - _p95(lat_a))},
            "cost_delta": {"rub": round(cost_b - cost_a, 4)},
            "warnings": warnings,
            "summary": (f"run #{row_b['id']} vs #{row_a['id']}: "
                        f"{'CONFIG CHANGED' if config_changed else 'same config'}, "
                        f"{len(pass_to_fail)} pass->fail, "
                        f"{len(fail_to_pass)} fail->pass"
                        + (f", {len(went_to_error)} went to ERROR"
                           if went_to_error else "")),
        }
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"compare": {"config_changed": config_changed,
                                      "pass_to_fail": len(pass_to_fail),
                                      "fail_to_pass": len(fail_to_pass)}}
        return True, out
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_compare failed: {type(exc).__name__}: {exc}"


# ================================================================ report
def _report_data(run_id: int) -> dict:
    row = _run_row(run_id)
    ev = _one("SELECT * FROM evals WHERE id=?", [row["eval_id"]])
    cfg = json.loads(row["config"] or "{}")
    results = [dict(r) for r in _q(
        "SELECT * FROM eval_results WHERE run_id=? ORDER BY id", [row["id"]])]
    baseline = None
    if ev and ev["baseline_run_id"]:
        try:
            baseline = _results_by_case(int(ev["baseline_run_id"]))
        except (TypeError, ValueError):
            baseline = None
    labels = {}
    for c in _q("SELECT id, input FROM eval_cases WHERE eval_id=?",
                [row["eval_id"]]):
        try:
            labels[c["id"]] = _case_label(json.loads(c["input"] or "{}"))
        except ValueError:
            labels[c["id"]] = f"case {c['id']}"
    return {"row": dict(row), "eval": dict(ev) if ev else {},
            "config": cfg, "results": results, "baseline": baseline,
            "labels": labels}


def _report_markdown(data: dict) -> str:
    row, cfg = data["row"], data["config"]
    ev = data["eval"]
    results = data["results"]
    baseline = data["baseline"] or {}
    total = len(results)
    n_pass = sum(1 for r in results if r["verdict"] == "PASS")
    n_fail = sum(1 for r in results if r["verdict"] == "FAIL")
    n_err = sum(1 for r in results if r["verdict"] == "ERROR")
    cost = sum(float(r["cost"] or 0) for r in results)
    p95 = _p95([r["latency_ms"] or 0 for r in results])
    model = cfg.get("model") or "chain:default"
    sha = cfg.get("git_sha") or "-"
    dry = "dry-run" if row.get("dry_run") else "live"
    lines = [
        f"# Eval: {row['eval_id']} — run #{row['id']}",
        f"config: {model} @ {str(cfg.get('prompt_hash') or '')[:19]} "
        f"(git {sha}), T={cfg.get('temperature', 0)}, judge "
        f"{cfg.get('judge_model') or '-'} · {dry}"
        + (f" · by {cfg.get('by')}" if cfg.get("by") else ""),
        "",
    ]
    if row["status"] != RUN_DONE:
        lines.append(f"status: **{row['status']}**"
                     + (f" — {row.get('error_detail', '')}"
                        if row.get("error_detail") else ""))
        if not results:
            return "\n".join(lines) + "\n"
    verdict = row.get("verdict") or "-"
    lines.append(
        f"verdict: **{verdict}** (score {row['score'] if row['score'] is not None else '-'} "
        f"vs threshold {ev.get('threshold', '-')}) · "
        f"{n_pass}/{total} pass · {n_fail} fail · {n_err} error · "
        f"cost ~{cost:.2f} RUB · p95 {p95 / 1000:.1f}s")
    lines.append("")
    lines.append("| # | case | verdict | judge | score | Δ to baseline |")
    lines.append("|---|------|---------|-------|-------|---------------|")
    for r in results:
        prev = baseline.get(r["case_id"], {}).get("verdict", "")
        delta = "-"
        if prev and prev != r["verdict"]:
            delta = ("^ fail->pass" if r["verdict"] == "PASS"
                     else ("v pass->fail" if prev == "PASS" else "v to ERROR"))
        elif prev:
            delta = "="
        label = data["labels"].get(r["case_id"], f"case {r['case_id']}")
        score = "-" if r["score"] is None else f"{r['score']:.2f}"
        note = f" <br>_({r['error'][:80]})_" if r.get("error") else ""
        lines.append(f"| {r['case_id']} | {label} | {r['verdict']}{note} | "
                     f"{r['judge_type']} | {score} | {delta} |")
    lines.append("")
    lines.append("_correlation ids: `eval:<run_id>:<case_id>` — grep them "
                 "in tarelgo-logs for the full story of any case._")
    return "\n".join(lines) + "\n"


def action_eval_report(params: dict, run_ctx: dict) -> tuple[bool, object]:
    """eval.report — MD (human) + JSON (CI) into the plugin jail (Trial §8)."""
    try:
        data = _report_data(int(params.get("run_id")))
        row = data["row"]
        md = _report_markdown(data)
        payload = {
            "run": {k: row[k] for k in ("id", "eval_id", "status", "verdict",
                                        "score", "passed", "failed", "error",
                                        "total", "started_at", "finished_at",
                                        "dry_run")},
            "config": data["config"],
            "threshold": data["eval"].get("threshold"),
            "results": [{k: r.get(k) for k in
                         ("case_id", "verdict", "judge_type", "judge_model",
                          "score", "rationale", "latency_ms", "tokens_in",
                          "tokens_out", "cost", "correlation_id",
                          "retries_used", "error")}
                        for r in data["results"]],
            "generated_at": _now(),
            "generator": f"eval-runner {VERSION}",
        }
        reports = CTX.data_path("reports")
        reports.mkdir(parents=True, exist_ok=True)
        md_path = reports / f"run-{row['id']}.md"
        json_path = reports / f"run-{row['id']}.json"
        md_path.write_text(md, encoding="utf-8")
        json_path.write_text(json.dumps(payload, ensure_ascii=False,
                                        indent=2, default=str),
                             encoding="utf-8")
        facts = run_ctx.setdefault("facts", {})
        facts["evals"] = {"report_md": str(md_path), "report_json":
                          str(json_path)}
        return True, {"ok": True, "run_id": row["id"],
                      "md_path": str(md_path), "json_path": str(json_path),
                      "markdown": md[:_MD_PREVIEW_CAP],
                      "summary": (f"report for run #{row['id']} written: "
                                  f"{md_path.name} + {json_path.name}")}
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"eval_report failed: {type(exc).__name__}: {exc}"


# ============================================================= lifecycle
def on_load(ctx) -> None:
    global CTX, _audit
    CTX = ctx
    try:
        _init_db()
        _audit = _Audit(ctx.data_path("audit.jsonl"))
    except Exception as exc:  # noqa: BLE001 — stay loud but alive
        ctx.log("error", f"eval-runner storage problem: "
                         f"{type(exc).__name__}: {exc}")
    # runs stuck in 'running' from a previous process are dead — mark them
    try:
        stuck = _q("SELECT id FROM eval_runs WHERE status=?", [RUN_RUNNING])
        for r in stuck:
            _set_run(r["id"], status=RUN_FAILED,
                     error_detail="interrupted by kernel restart",
                     finished_at=_now())
        if stuck:
            ctx.log("warn", f"eval-runner: {len(stuck)} stale running "
                            f"run(s) marked failed after restart")
    except Exception:  # noqa: BLE001
        pass
    lt, lc = _budget_limits()
    ctx.log("info", f"eval-runner (Trial) v{VERSION} loaded — store "
                    f"'{_db_path().name}', daily eval budget "
                    f"{lt} tok / {lc:.0f} RUB, judge "
                    f"'{_judge_model_resolved()}', dry-run "
                    f"{'ALLOWED' if _cfg('allow_dry_run', '0') == '1' else 'off'} "
                    f"(fail-closed). CLI: scripts/tarelgo eval list")


def on_unload(ctx) -> None:
    global CTX, _audit
    CTX = None
    _audit = None
    with _CANCEL_LOCK:
        _CANCEL.clear()
        _THREADS.clear()
    ctx.log("info", "eval-runner (Trial) unloaded — the eval store is closed")
