"""Standalone tests — the Plugin Deck (dashboard wave, kernel untouched).

No kernel required. Covers the acceptance list of the deck spec:

  - the catalog: every shipped plugin manifest is covered by exactly one
    shelf; the seven shelves (system/channel/action/observability/
    composition/registry/other) are the whole taxonomy and nothing else;
  - the system shelf: the TZ list intersected with the real fleet —
    security-audit, tarelgo-logs, resource-limiter, prompt-injection-guard,
    dlp-redaction, null1-core, temple, sso-gate + the security wave that
    ships default_on; a system name can never land on another shelf and
    an unknown name falls back to `other` (never system);
  - manifest hygiene across the whole pack: folder == manifest name,
    name/action regexes, api constraint present (the same checks the
    kernel gate makes, replayed cheaply here);
  - the deck template: system shelf with a lock, per-category shelves
    with counters and Enable-all, inline config/secrets/actions/health,
    search + filters + sort, the confirm modal, both mass operations,
    the enabled counter, the classic-table escape hatch;
  - the wiring: routes_plugins.py renders the deck, keeps the classic
    view, consults the catalog, and the Test probe uses a parameterized
    DB lookup (no SQL string interpolation of the name).

Run:  python3 tests/test_plugins_deck.py     (expect ALL GREEN)
"""
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from fake_ctx import check as _check, finish, manifest  # noqa: E402

sys.path.insert(0, str(ROOT / "aia" / "web"))
import plugin_catalog  # noqa: E402

state: list = []


def check(name, cond, detail=""):
    # house wrapper: every assertion lands in state for the ALL GREEN tally
    return _check(name, cond, detail, state=state)

PACK = ROOT / "plugins"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


def pack_names() -> list[str]:
    names = []
    for d in sorted(PACK.iterdir()):
        if (d / "plugin.yaml").is_file():
            names.append(d.name)
    return names


# ---------------------------------------------------------------- catalog
pack = pack_names()
check("the pack ships exactly the 80-plugin fleet", len(pack) == 80,
      f"got {len(pack)}")
check("the catalog maps every shipped plugin",
      set(pack) <= set(plugin_catalog.CATEGORY_MAP),
      f"missing: {sorted(set(pack) - set(plugin_catalog.CATEGORY_MAP))[:6]}")
check("the catalog maps nothing outside the pack",
      set(plugin_catalog.CATEGORY_MAP) <= set(pack),
      f"stale: {sorted(set(plugin_catalog.CATEGORY_MAP) - set(pack))[:6]}")
check("shelves are the seven of the spec",
      set(plugin_catalog.CATEGORY_LABELS) ==
      {"system", "channel", "action", "observability", "composition",
       "registry", "other"})
check("display order == the labels dict keys",
      plugin_catalog.CATEGORY_ORDER == tuple(plugin_catalog.CATEGORY_LABELS))
check("every catalog entry sits on a known shelf",
      all(v in plugin_catalog.CATEGORY_LABELS
          for v in plugin_catalog.CATEGORY_MAP.values()))

for name in pack:
    cat = plugin_catalog.catalog_for(name)
    if not check(f"shelf of {name} is consistent", bool(cat["key"])):
        break

sys_list = plugin_catalog.SYSTEM_PLUGINS
tz_named_present = {"security-audit", "tarelgo-logs", "resource-limiter",
                    "prompt-injection-guard", "dlp-redaction",
                    "null1-core", "temple", "sso-gate"}
check("the TZ-named system plugins are all on the system shelf",
      tz_named_present <= sys_list,
      f"missing: {sorted(tz_named_present - sys_list)}")
check("tool-call-policy-enforcer stands in as the permission guard",
      "tool-call-policy-enforcer" in sys_list)
check("every system shelf member resolves to the system category",
      all(plugin_catalog.catalog_for(n)["key"] == "system" for n in sys_list))
check("every system shelf member exists in the pack",
      all(n in pack for n in sys_list),
      f"ghosts: {sorted(n for n in sys_list if n not in pack)}")
check("system shelf members all live in the system category map",
      all(plugin_catalog.CATEGORY_MAP.get(n) == "system" for n in sys_list))
check("the system shelf is sizeable (>= 14, <= 18)",
      14 <= len(sys_list) <= 18, f"got {len(sys_list)}")
check("an unknown plugin falls back to other / non-system",
      plugin_catalog.catalog_for("totally-new-plugin") ==
      {"key": "other", "title": "Other / Utility", "is_system": False,
       "blurb": plugin_catalog.CATEGORY_LABELS["other"]["blurb"]})
check("a non-system name can never pass as system",
      not any(plugin_catalog.catalog_for(n)["is_system"]
              for n in pack if n not in sys_list))

# ------------------------------------------------------- manifest hygiene
bad = []
for name in pack:
    try:
        m = manifest(name)
        if m.get("name") != name:
            bad.append(f"{name}: manifest name mismatch")
        if not NAME_RE.match(name):
            bad.append(f"{name}: name regex")
        for a in (m.get("actions") or []):
            if not ACTION_RE.match(str(a.get("name", ""))):
                bad.append(f"{name}: action name {a.get('name')!r}")
        if not m.get("api"):
            bad.append(f"{name}: no api constraint")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"{name}: {exc}")
check("manifest hygiene across the whole pack", not bad, "; ".join(bad[:4]))

# ------------------------------------------------------------- the deck UI
tpl = (ROOT / "aia" / "web" / "templates" / "plugins_deck.html").read_text(
    encoding="utf-8")
for marker, why in [
    ("data-system=", "cards carry the system flag"),
    ("deck-sec", "category shelves"),
    ("ds-enable", "Enable-all per category"),
    ("deck-massoff", "Disable-all non-system"),
    ("deck-modal", "the confirm modal"),
    ("pc-chev", "inline expansion chevron"),
    ("pc-cfg", "inline config form"),
    ("type=\"password\"", "masked secrets"),
    ("pc-acts", "action list with help"),
    ("pc-test", "the Test probe button"),
    ("deck-q", "search box"),
    ("deck-filter", "filter select"),
    ("deck-sort", "sort select"),
    ("Enabled <b>", "the enabled counter"),
    ("view=classic", "the classic-table escape hatch"),
    ("SYSTEM", "the system badge"),
    ("NEW", "the new badge"),
    ("degraded", "the degraded status"),
    ("quarantined", "the quarantined status"),
    ("csrf", "CSRF on every form"),
]:
    check(f"template has {why}", marker in tpl, f"missing marker: {marker}")

check("system shelf disable confirm mentions SYSTEM",
      "is a SYSTEM plugin" in tpl)
check("system config save confirm warns about security",
      "may affect the security posture" in tpl)
check("the deck extends the admin base (same nav and CSRF)",
      '{% extends "base.html" %}' in tpl)

# ----------------------------------------------------------------- wiring
routes = (ROOT / "aia" / "web" / "routes_plugins.py").read_text(
    encoding="utf-8")
probe = routes[routes.index("def _plugin_health"):
                routes.index("@router.post(\"/plugins/{name}/test\")")]
check("routes render the deck by default", '"plugins_deck.html"' in routes)
check("routes keep the classic table", '"plugins.html"' in routes)
check("routes consult the web-layer catalog",
      "plugin_catalog.catalog_for" in routes)
check("routes ship the read-only test probe", "/plugins/{name}/test" in routes)
check("test probe looks the plugin up with a parameterized query",
      'WHERE name=?", [name]' in probe)
check("test probe never interpolates a SQL statement",
      not re.search(r'f"[^\"]*\b(SELECT|INSERT|UPDATE|DELETE)\b', probe))
check("catalog is pure data (no aia.* imports — suite runs without kernel)",
      "from aia" not in (ROOT / "aia" / "web" / "plugin_catalog.py").read_text(
          encoding="utf-8")
      and "import aia" not in (ROOT / "aia" / "web" / "plugin_catalog.py").read_text(
          encoding="utf-8"))

rc = finish(state, "plugins-deck")
sys.exit(rc)
