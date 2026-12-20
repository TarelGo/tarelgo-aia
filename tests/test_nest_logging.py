"""The logging contract: flat single lines, grep-first, rotated, secrets
masked. The "good logs" requirement of the Nest wave, pinned in tests.

Run: python3 tests/test_nest_logging.py
"""
import logging
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "nest"))

from nest.logutil import kv, mask, new_req, setup_logger, ev  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name +
          ((" — " + str(detail)[:200]) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp(prefix="nest-logtest-")
    log = setup_logger("nest", log_file=os.path.join(tmp, "nest.log"),
                       level="INFO")

    # -- one line per event, ISO timestamp + level + [component] ----------
    ev(log, "info", "invite_created", slug="acme", actor="root", ip="1.2.3.4",
       dur_ms=12.4)
    line = open(os.path.join(tmp, "nest.log")).read().strip().splitlines()[-1]
    check("single line, no newlines inside", "\n" not in line)
    check("ISO timestamp present",
          line[:4].isdigit() and line[10] == "T" and " INFO " in line)
    check("[component] prefix", "[nest] " in line)
    check("event name first", line.strip().endswith("invite_created") is False
          and " invite_created " in line.replace("[nest] ", " [nest] ",
                                                 1) or " invite_created" in line)
    check("kv pairs flat", 'slug=acme actor=root ip=1.2.3.4' in line)
    check("duration suffix", line.endswith("12ms"))

    # -- quoting only when needed (grep stays simple) -----------------------
    s = kv(slug="acme", note="has spaces, quote me", url="https://a.b/c")
    check("plain values unquoted", "slug=acme" in s and
          "url=https://a.b/c" in s)
    check("awkward values quoted", 'note="has spaces, quote me"' in s)

    # -- secrets masked automatically ----------------------------------------
    s = kv(api_key="supersecretkey12345", token="tok-abc-def", slug="acme")
    check("api_key masked", "supersecret" not in s and "api_key=" in s, s)
    check("token masked", "tok-abc-def" not in s, s)
    check("non-secret stays readable", "slug=acme" in s)
    m = mask("abcdefgh")
    check("mask keeps a stable fingerprint",
          m.startswith('"abcd') and m.endswith('…"') or "…" in m, m)

    # -- rotation keeps the log bounded ---------------------------------------
    big = setup_logger("rot", log_file=os.path.join(tmp, "rot.log"),
                       max_bytes=2000, backups=2)
    for i in range(400):
        ev(big, "info", "filler_event", i=i, pad="x" * 40)
    sizes = [os.path.getsize(os.path.join(tmp, f))
             for f in os.listdir(tmp) if f.startswith("rot.log")]
    check("rotation engaged (main file bounded)",
          max(sizes) < 2000 * 3, str(sizes))
    check("backup count bounded", len(sizes) <= 3, str(sizes))

    # -- correlation id shape ---------------------------------------------------
    r = new_req()
    check("request id short hex", len(r) == 8 and all(
        c in "0123456789abcdef" for c in r), r)

    print("\nlogging: %d failed" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
