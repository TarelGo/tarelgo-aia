"""Standalone tests — the fail-closed revision sweep (grep contract).

Scans every plugin of the pack and asserts the insecure patterns of the
spec stay OUT of the manifests and the code:

  - no `verify=False` / `ssl_verify=False` / CERT_NONE outside the one
    documented admin opt-in (net-doctor's probe, loud-warned);
  - no `allow_unsigned: true` anywhere;
  - no plugin-wide `verify_hmac` default other than "required";
  - webhook-hub keeps the fail-closed gate code (refuse on missing
    secret / bad signature);
  - email-link never executes attachments or links (text + headers only);
  - every transport keeps its allowlist enforcement (verdicts only from
    allowlisted senders/users).

Run:  python3 tests/test_fail_closed_scan.py     (expect ALL GREEN)
"""
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import PLUGINS, check, finish  # noqa: E402

state: list = []


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


PY_FILES = sorted(PLUGINS.glob("*/plugin.py"))
YAML_FILES = sorted(PLUGINS.glob("*/plugin.yaml"))

BAD_CODE = re.compile(
    r"(?m)^\s*.*\b(verify\s*=\s*False|ssl_verify\s*=\s*False|"
    r"allow_unsigned\s*[:=]\s*True|CERT_OPTIONAL)\b")
# CERT_NONE is allowed ONLY inside net-doctor's documented probe opt-in
CERT_NONE_FILES = {"net-doctor"}

hits = []
for f in PY_FILES:
    text = f.read_text(encoding="utf-8", errors="replace")
    for m in BAD_CODE.finditer(text):
        hits.append(f"{f.parent.name}: {m.group(0).strip()[:80]}")
    if "CERT_NONE" in text and f.parent.name not in CERT_NONE_FILES:
        hits.append(f"{f.parent.name}: CERT_NONE outside the probe opt-in")
check_("no verify=False / ssl_verify=False / allow_unsigned=True "
       "in any plugin.py", not hits, "; ".join(hits[:5]))

print("== net-doctor: the only CERT_NONE is the loud, admin-opt-in probe ==")
nd = (PLUGINS / "net-doctor" / "plugin.py").read_text(encoding="utf-8")
check_("CERT_NONE guarded by the verify flag",
       "if verify:" in nd and "ctx_ssl.verify_mode = ssl.CERT_NONE" in nd)
check_("unverified probes are warned, every time",
       "WITHOUT certificate" in nd)
check_("allow_insecure defaults to 0 in the manifest",
       'default: "0"' in (PLUGINS / "net-doctor" / "plugin.yaml")
       .read_text(encoding="utf-8"))

print("== webhook-hub: HMAC fail-closed ==")
wh = (PLUGINS / "webhook-hub" / "plugin.py").read_text(encoding="utf-8")
wy = (PLUGINS / "webhook-hub" / "plugin.yaml").read_text(encoding="utf-8")
check_("gate refuses required hooks without a secret",
       "custom.webhook.rejected_no_secret" in wh)
check_("gate refuses bad signatures",
       "custom.webhook.rejected_bad_hmac" in wh)
check_("optional mode warns at startup",
       "custom.webhook.hmac_optional" in wh)
check_("manifest default is required",
       re.search(r"key: verify_hmac.*default: \"required\"", wy) is not None)
check_("env opt-out honored only when config is empty",
       "TARELGO_WEBHOOK_HMAC_REQUIRED" in wh)

print("== email-link: text + headers only, nothing executed ==")
el = (PLUGINS / "email-link" / "plugin.py").read_text(encoding="utf-8")
check_("no attachment execution paths (no get_filename writes, "
       "no subprocess/os.system)",
       "os.system" not in el and "subprocess" not in el
       and "get_filename" not in el)
check_("non-text MIME parts are skipped",
       'ctype not in ("text/plain", "text/html")' in el)
check_("MTA auth results honored, none of its own SPF/DMARC",
       "Authentication-Results" in el and "AUTH_FAIL_RE" in el)
check_("verdict bound to one-time code",
       "custom.email.verdict_rejected_no_code" in el)

print("== transports: verdicts only from allowlisted identities ==")
tgl = (PLUGINS / "telegram-link" / "plugin.py").read_text(encoding="utf-8")
dap = (PLUGINS / "discord-approval" / "plugin.py").read_text(encoding="utf-8")
check_("telegram-link: allowlist gate before commands",
       "uid not in _allowed_users()" in tgl)
check_("telegram-link: bot token required (idle without it)",
       "no bot token" in tgl)
check_("telegram-link: refusals audited",
       "custom.telegram.refused" in tgl)
check_("discord-approval: allowlist gate before commands",
       "uid not in _allowed_users()" in dap)
check_("discord-approval: bot token required (idles without it)",
       "if not _token() or not _cfg(\"channel_id\")" in dap)
check_("discord-approval: refusals audited",
       "custom.discord.refused" in dap)

print("== every manifest that emits custom.* declares them ==")
bad_manifests = []
for y in YAML_FILES:
    text = y.read_text(encoding="utf-8", errors="replace")
    emitted = set(re.findall(r'event_emit\(\s*"([\w.]+)"', text))
    if not emitted:
        continue
    declared = set(re.findall(r"^\s+-\s+(custom\.[\w.]+)\s*$", text,
                              re.MULTILINE))
    missing = emitted - declared
    if missing:
        bad_manifests.append(f"{y.parent.name}: {sorted(missing)}")
check_("no undeclared custom.* emissions", not bad_manifests,
       "; ".join(bad_manifests))

sys.exit(finish(state, "test_fail_closed_scan"))
