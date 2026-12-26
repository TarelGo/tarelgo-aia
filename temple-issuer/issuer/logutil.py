"""nest/temple-issuer shared logging — flat, single-line, grep-first.

One event = one line, built as::

    2026-12-20T08:30:00+03:00 INFO [issuer] sigil_issued req="a1b2" class="PLUGIN" 12ms

Design rules (the "no frills, fast to search" contract):

- plain ``key=value`` pairs, values quoted only when needed — every grep
  recipe in the READMEs works with stock ``grep``/``rg``;
- no JSON, no third-party logging libs, stdlib only;
- size-based rotation (default 5 MB x 3), nothing ever grows unbounded;
- values whose key looks secret-ish are masked automatically — keys and
  tokens can never leak into the log by accident;
- the same module is vendored verbatim into ``nest/`` and
  ``temple-issuer/`` so both services log identically.
"""
import logging
import logging.handlers
import os
import re
import sys
import time

__all__ = ["setup_logger", "kv", "mask", "new_req", "ev"]

# Keys whose values must never appear in plain text.
_SENSITIVE = re.compile(
    r"(secret|password|passwd|token|api_key|apikey|key|cookie|session|jwt|bearer)",
    re.IGNORECASE,
)
_PLAIN = re.compile(r"^[A-Za-z0-9_.@:/-]+$")


def mask(value, keep=4):
    """abcd…wz — safe fingerprint of a secret, stable across lines so
    ``grep issuer_key=abcd`` still correlates without leaking anything."""
    s = str(value or "")
    if not s:
        return '""'
    if len(s) <= keep:
        return '"…"' + str(len(s))
    return '"%s…%s"' % (s[:keep], s[-2:])


def kv(**fields):
    """key=value pairs on one line; None/False-ish dropped, sensitive
    keys masked, awkward values quoted. Order preserved (kwargs order)."""
    out = []
    for k, v in fields.items():
        if v is None or v == "":
            continue
        if _SENSITIVE.search(k):
            out.append("%s=%s" % (k, mask(v)))
            continue
        s = str(v)
        if _PLAIN.match(s) and s != "":
            out.append("%s=%s" % (k, s))
        else:
            out.append('%s="%s"' % (k, s.replace('"', "'")))
    return " ".join(out)


def new_req():
    """Short correlation id — one per request/operation."""
    return os.urandom(4).hex()


class _IsoFmt(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        ct = self.converter(record.created)
        return time.strftime("%Y-%m-%dT%H:%M:%S", ct) + \
            time.strftime("%z")[:-2] + ":" + time.strftime("%z")[-2:]


def setup_logger(component, log_file=None, level="INFO", console=True,
                 max_bytes=5 * 1024 * 1024, backups=3):
    """One logger per service; file + (optional) stderr, size-rotated."""
    logger = logging.getLogger(component)
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.propagate = False
    fmt = _IsoFmt("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    for h in list(logger.handlers):
        logger.removeHandler(h)
    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


def ev(logger, level, event, dur_ms=None, **fields):
    """Emit one flat event line: event kv... [12ms]."""
    line = event
    body = kv(**fields)
    if body:
        line += " " + body
    if dur_ms is not None:
        line += " %dms" % int(dur_ms)
    getattr(logger, str(level).lower(), logger.info)(line)
