#!/usr/bin/env python3
"""template-install.py — one command to import a Trail template into a
running TarelGo AIA instance.

    python3 scripts/template-install.py <name> \
        --url http://127.0.0.1:8000/<your-hidden-admin-path> \
        --passphrase '<panel-passphrase>'

What it does:
  1. logs into the panel (session cookie), exactly like the browser;
  2. POSTs templates/<name>/template.yaml to the panel's agent-import door
     (the same form the Registry page uses, session-bound CSRF included);
  3. prints the imported agent URL, the plugins to enable and the next step.

stdlib only (urllib) — no extra dependencies on the VPS.
"""
import argparse
import http.cookiejar
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
UA = "tarelgo-template-install/1.0"


def http_open(opener, req):
    try:
        return opener.open(req, timeout=30)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode(errors="replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise SystemExit("HTTP %s on %s — %s" % (exc.code, req.full_url, body))


def main():
    ap = argparse.ArgumentParser(
        description="Import a Trail template into a running AIA panel.")
    ap.add_argument("name", help="template folder name under templates/")
    ap.add_argument("--url", required=True,
                    help="panel base URL INCLUDING the hidden admin path, "
                         "e.g. http://127.0.0.1:8000/secret-room")
    ap.add_argument("--passphrase", default="",
                    help="panel passphrase (or set AIA_PASSPHRASE)")
    ap.add_argument("--totp", default="",
                    help="current TOTP code, if 2FA is enabled")
    args = ap.parse_args()

    tpl_dir = TEMPLATES / args.name
    yaml_path = tpl_dir / "template.yaml"
    if not yaml_path.exists():
        names = sorted(p.name for p in TEMPLATES.iterdir() if p.is_dir())
        raise SystemExit("unknown template %r — available: %s"
                         % (args.name, ", ".join(names)))
    passphrase = args.passphrase or pathlib.os.environ.get("AIA_PASSPHRASE", "")
    if not passphrase:
        raise SystemExit("no passphrase: pass --passphrase or set AIA_PASSPHRASE")

    base = args.url.rstrip("/")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", UA)]

    # 0) the panel root answers 404 for strangers — the login page tells
    #    us the path is live and seeds the CSRF-pre cookie.
    http_open(opener, urllib.request.Request(base + "/login"))

    # 1) login (pre-auth POST — no CSRF token yet)
    form = urllib.parse.urlencode(
        {"passphrase": passphrase, "code": args.totp}).encode()
    req = urllib.request.Request(base + "/login", data=form, method="POST")
    resp = http_open(opener, req)
    body = resp.read().decode(errors="replace")
    if "login" in resp.geturl() and ("Wrong passphrase" in body
                                     or "Too many" in body):
        err = re.search(r'class="error[^"]*">([^<]+)<', body)
        raise SystemExit("login failed: %s"
                         % (err.group(1).strip() if err else "bad passphrase"))

    # 2) the CSRF token rides every panel page
    resp = http_open(opener, urllib.request.Request(base + "/registry"))
    body = resp.read().decode(errors="replace")
    m = re.search(r'name="_csrf"[^>]*value="([^"]+)"', body) or \
        re.search(r'value="([^"]+)"[^>]*name="_csrf"', body)
    if not m:
        raise SystemExit("could not read the CSRF token — is the URL the "
                         "hidden admin path? (/ -> 404, /<admin-path> -> panel)")
    csrf = m.group(1)

    # 3) import (multipart/form-data, the same door the Registry page uses)
    boundary = "----tarelgoTemplateInstall"
    yaml_bytes = yaml_path.read_bytes()
    parts = []
    for name, value in (("_csrf", csrf),):
        parts.append(("--%s\r\nContent-Disposition: form-data; "
                      "name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, name, value)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"yaml\"; "
                  "filename=\"template.yaml\"\r\nContent-Type: "
                  "application/x-yaml\r\n\r\n" % boundary).encode()
                 + yaml_bytes + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    payload = b"".join(parts)
    req = urllib.request.Request(
        base + "/agents/import", data=payload, method="POST",
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    resp = http_open(opener, req)
    final = resp.geturl()
    m = re.search(r"/agents/(\d+)", final)
    if not m or "Imported+OK" not in final:
        raise SystemExit("import did not land — open %s/registry and import "
                         "templates/%s/template.yaml by hand" % (base, args.name))
    agent_id = m.group(1)

    readme = (tpl_dir / "README.md").read_text(encoding="utf-8")
    enable = re.search(r"1\. Enable \*\*(.+?)\*\*", readme)
    print()
    print("IMPORTED: agent #%s  ->  %s/agents/%s" % (agent_id, base, agent_id))
    if enable:
        print("NEXT:     enable plugins on the Plugins page: %s" % enable.group(1))
    bind = re.search(r"(?:Bind the|point each|Add your feed)[^\n]*", readme)
    if bind:
        print("THEN:     %s" % bind.group(0).strip())
    print("README:   templates/%s/README.md (in the pack checkout)" % args.name)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
