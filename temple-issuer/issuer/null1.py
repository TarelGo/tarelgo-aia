"""NULL1 sigils — the ONE global identifier format of the TarelGo pack.

Byte-for-byte compatible with temple 3.1 (plugins/temple/main.py):

- Crockford Base32 alphabet ``0123456789ABCDEFGHJKMNPQRSTVWXYZ``
  (no I/L/O/U; aliases I,L->1, O->0 on decode);
- serial = 25 random symbols (5 groups of 5);
- check character = sum(v(ch) * 2^i) mod 37 over the REVERSED serial,
  encoded over the 37-symbol alphabet (32 + ``*~$=U``);
- the wire form is ``NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C``.

The issuer is the single source of truth: it generates, validates and
stores; everyone else only caches. Stdlib only (``secrets``), no deps.
"""
import re
import secrets

__all__ = ["ALPHABET", "CHECK_ALPHABET", "SIGIL_RE", "new_serial", "check_value",
           "format_sigil", "validate", "normalize"]

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"      # Crockford Base32
CHECK_ALPHABET = ALPHABET + "*~$=U"                # 37 check symbols
_VALUE = {c: i for i, c in enumerate(ALPHABET)}
_VALUE.update({"I": 1, "L": 1, "O": 0})            # Crockford aliases

PREFIX = "NULL1-"
SIGIL_RE = re.compile(r"^NULL1-[0-9A-Z]{5}(?:-[0-9A-Z]{5}){4}-[0-9A-Z*$=~]$")


def normalize(sigil):
    """Uppercase, strip spaces/dashes noise the reader may add; None if
    the shape is not even close."""
    s = re.sub(r"[\s_]+", "", str(sigil or "")).upper()
    if not s.startswith(PREFIX):
        s = PREFIX + s[len("NULL") + 1:] if s.startswith("NULL") else s
    return s


def new_serial():
    """25 crypto-random Crockford symbols (125 bit of space)."""
    return "".join(secrets.choice(ALPHABET) for _ in range(25))


def check_value(serial):
    """Crockford mod-37, 2^i check: rightmost symbol x1, then x2, x4..."""
    total = 0
    for i, ch in enumerate(reversed(serial)):
        v = _VALUE.get(ch)
        if v is None:
            return None
        total += v * (2 ** i)
    return total % 37


def format_sigil(serial, check_value_):
    grouped = "-".join(serial[i:i + 5] for i in range(0, 25, 5))
    return "%s%s-%s" % (PREFIX, grouped, CHECK_ALPHABET[check_value_])


def validate(sigil):
    """Format + check character, fully offline. Returns (ok, reason,
    serial|None) — the same contract as temple._sigil_validate."""
    s = str(sigil or "").strip().upper()
    if not s.startswith(PREFIX):
        return False, ("invalid NULL1: missing %s prefix — expected "
                       "NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C" % PREFIX), None
    parts = s[len(PREFIX):].split("-")
    if (len(parts) != 6 or any(len(p) != 5 for p in parts[:5])
            or len(parts[5]) != 1):
        return False, ("invalid NULL1: expected "
                       "NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C"), None
    serial = "".join(parts[:5])
    for ch in serial:
        if ch not in _VALUE:
            return False, ("invalid NULL1: symbol '%s' is not Crockford "
                           "Base32" % ch), None
    cv = check_value(serial)
    got = CHECK_ALPHABET[cv] if cv is not None else "?"
    if got != parts[5]:
        return False, ("invalid NULL1: check character mismatch "
                       "(expected '%s', got '%s')" % (got, parts[5])), None
    return True, "valid NULL1", serial
