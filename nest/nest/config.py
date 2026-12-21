"""nest/config.py — configuration from nest.yaml + NEST_* env overrides.

Precedence: env > yaml > defaults. Secrets (NEST_SSO_KEY, NEST_ISSUER_KEY)
come from the environment ONLY — the yaml may reference them, never hold
them, so nothing secret ever lands in a file under git.
"""
import os

try:  # PyYAML is an optional convenience — the service boots without it
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

DEFAULTS = {
    "domain": "nest.example.com",
    "instances_domain": "",           # default: domain without the leading "nest."
    # access_mode — how instance admin panels are reached (the spec add-on):
    #   "subdomain" — <slug>.<instances_domain> via the reverse proxy (TLS);
    #   "port"      — NO domains at all: every panel is its own port on the
    #                 SAME local IP (bind_ip), ideal for SSH port forwarding:
    #                 ssh -L 8001:127.0.0.1:8001 user@vps -> http://127.0.0.1:8001/
    #   "both"      — subdomain URLs stay, port URLs are shown too.
    "access_mode": "subdomain",
    "bind_ip": "127.0.0.1",           # the local IP shown in port-mode URLs
    "max_instances": 5,               # hard per the spec, field stays for the future
    "session_ttl_min": 60,
    "sso_jwt_ttl_sec": 60,
    "magic_ttl_min": 15,
    "invite_ttl_hours": 24,
    "issuer_url": "http://127.0.0.1:9100",
    "registration": "invite_only",    # invite_only | closed
    "defaults_memory_max_mb": 250,
    "defaults_cpu_quota_percent": 50,
    "defaults_disk_soft_gb": 10,
    "instances_root": "/srv/nest/instances",
    "proxy_dir": "/srv/nest/proxy",
    "backups_dir": "/srv/nest/backups",
    "backup_keep_days": 14,
    "aia_path": "/opt/tarelgo-aia",
    "unit_prefix": "nest-",
    "port_min": 8001,
    "port_max": 8099,
    "cookie_domain": "",              # set ".nest.domain" for the proxy-auth variant
    "cookie_secure": True,            # behind HTTPS (the proxy terminates TLS)
    "dry_run": False,                 # tests/sandbox: no systemd, no OS users
    "log_level": "INFO",
    "db_path": "/srv/nest/data/nest.db",
    "log_file": "/srv/nest/data/nest.log",
    "reserved_slugs": "admin,api,www,auth,nest,issuer,sso,static,health,"
                      "invite,instances,settings,audit,open,assets",
}

SECRET_ENV = {
    "sso_key": ("NEST_SSO_KEY",),
    "issuer_key": ("NEST_ISSUER_KEY", "TEMPLE_ISSUER_KEY"),
}


class Config:
    def __init__(self, path=None):
        values = dict(DEFAULTS)
        if path and os.path.exists(path) and yaml is not None:
            with open(path, "r", encoding="utf-8") as fh:
                doc = yaml.safe_load(fh) or {}
            doc = doc.get("nest", doc)
            if isinstance(doc, dict):
                # accept both flat keys and the nested spec shape
                flat = dict(doc)
                for sub in ("defaults", "backup", "tls"):
                    if isinstance(doc.get(sub), dict):
                        for k, v in doc[sub].items():
                            flat["defaults_%s" % k if sub == "defaults"
                                 else "backup_%s" % k] = v
                        flat.pop(sub, None)
                for k, v in flat.items():
                    values[str(k)] = v
        for key in values:
            env_v = os.environ.get("NEST_" + key.upper())
            if env_v:
                values[key] = _typed(values[key], env_v)
        for attr, names in SECRET_ENV.items():
            for name in names:
                if os.environ.get(name):
                    values[attr] = os.environ[name].strip()
                    break
        self._v = values
        if not values.get("instances_domain"):
            dom = str(values.get("domain") or "")
            values["instances_domain"] = dom[5:] if dom.startswith("nest.") \
                else dom

    def __getattr__(self, name):
        try:
            return self._v[name]
        except KeyError:
            raise AttributeError(name)

    def get(self, key, default=None):
        return self._v.get(key, default)

    @property
    def data_root(self):
        """Everything Nest writes lives under one root (sandbox-able)."""
        return os.path.dirname(os.path.abspath(str(self._v["db_path"])))

    def instance_dir(self, slug):
        return os.path.join(str(self._v["instances_root"]), slug)


def _typed(old, new):
    """Keep the yaml value's type (bool/int) when the env provides a str."""
    if isinstance(old, bool):
        return new.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(old, int) and new.strip().lstrip("-").isdigit():
        return int(new)
    return new
