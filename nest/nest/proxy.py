"""nest/proxy.py — reverse-proxy fragments (spec 3.7).

Nest writes ONE Caddyfile fragment per instance into proxy_dir; the main
Caddyfile imports the whole directory, so creating/deleting an instance
is just rewriting one small file (dynamic discovery by files). nginx is
documented in deploy/Caddyfile.example as the alternative.
"""
import os

from .logutil import ev

MAIN_HINT = """# Main Caddyfile — import the Nest-generated fragments:
#   import {proxy_dir}/*.caddy
# Nest rewrites <slug>.caddy on every create/delete; no proxy reload is
# needed (Caddy watches imports since v2.7 — otherwise systemctl reload caddy).
"""

PORT_MODE_HINT = """# access_mode: port — NO subdomain fragments are generated.
# Every instance admin panel is its own port on the same local IP
# (bind_ip). Reach them via SSH port forwarding, no domains involved:
#
#   ssh -L 8001:127.0.0.1:8001 user@vps      # then open http://127.0.0.1:8001/<panel-path>/
#
# See nest/README.md — "Port mode".
"""


def fragment(cfg, slug, port, sso_landing=True):
    """One instance subdomain: <slug>.<instances_domain> -> 127.0.0.1:port.

    /sso* is served by NEST itself (the JWT landing page — the token is
    Nest-signed, so Nest is the verifier; sso-gate on the instance audits
    the login through the ingest door)."""
    dom = str(cfg.instances_domain)
    host = "%s.%s" % (slug, dom)
    nest_local = "127.0.0.1:%d" % int(getattr(cfg, "nest_port", 9000))
    lines = [
        "%s {" % host,
        "    # managed by Nest — do not edit",
    ]
    if sso_landing:
        lines += [
            "    handle /sso* {",
            "        reverse_proxy %s" % nest_local,
            "    }",
        ]
    lines += [
        "    handle {",
        "        reverse_proxy 127.0.0.1:%d" % int(port),
        "    }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def write_all(cfg, log, instances):
    """Rewrite the fragment directory from the CURRENT instance list
    (create/delete/autodiscover all funnel through here).

    access_mode=port skips subdomain fragments entirely: no domains are
    configured, the panels live on their own ports of bind_ip (stale
    fragments from a previous subdomain setup are cleaned up)."""
    pdir = str(cfg.proxy_dir)
    os.makedirs(pdir, exist_ok=True)
    if str(getattr(cfg, "access_mode", "subdomain") or "subdomain") == "port":
        removed = 0
        with open(os.path.join(pdir, "00-port-mode-README.caddy"), "w",
                  encoding="utf-8") as fh:
            fh.write(PORT_MODE_HINT)
        for name in os.listdir(pdir):
            if name.endswith(".caddy") and name != "00-port-mode-README.caddy":
                os.remove(os.path.join(pdir, name))
                removed += 1
        ev(log, "info", "proxy_skipped_port_mode", dir=pdir,
           removed_fragments=removed, hint="panels live on bind_ip ports",
           dry_run=bool(cfg.dry_run))
        return
    with open(os.path.join(pdir, "00-main-README.caddy"), "w",
              encoding="utf-8") as fh:
        fh.write(MAIN_HINT)
    wanted = set()
    for row in instances:
        name = "%s.caddy" % row["slug"]
        wanted.add(name)
        with open(os.path.join(pdir, name), "w", encoding="utf-8") as fh:
            fh.write(fragment(cfg, row["slug"], row["port"]))
    for name in os.listdir(pdir):
        if name.endswith(".caddy") and name not in wanted \
                and name != "00-main-README.caddy":
            os.remove(os.path.join(pdir, name))
    ev(log, "info", "proxy_fragments_written", dir=pdir,
       count=len(wanted), dry_run=bool(cfg.dry_run))
