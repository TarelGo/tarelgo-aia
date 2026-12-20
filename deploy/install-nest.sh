#!/usr/bin/env bash
# TarelGo Nest — install on a clean VPS (Ubuntu 22.04+/Debian 12, systemd).
# Idempotent: safe to re-run. The AIA core stays UNTOUCHED (Nest provisions
# instances from its checkout per nest.yaml aia_path).
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"   # the repo root

echo "── TarelGo Nest install: services, users, units, proxy skeleton"

# 1) OS users
id issuer  >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin issuer
id nest    >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin nest || true

# 2) directories
mkdir -p /opt/tarelgo-nest /opt/temple-issuer /srv/temple-issuer/data
mkdir -p /srv/nest/{instances,proxy,backups,data}
chown -R issuer:issuer /srv/temple-issuer
chmod 700 /srv/nest/instances

# 3) code + venvs (this repo ships both services)
rsync -a --delete "$here/temple-issuer/" /opt/temple-issuer/ --exclude data
rsync -a --delete "$here/nest/" /opt/tarelgo-nest/ --exclude venv
python3 -m venv /opt/temple-issuer/venv
python3 -m venv /opt/tarelgo-nest/venv
/opt/temple-issuer/venv/bin/pip install -q -r /opt/temple-issuer/requirements.txt
/opt/tarelgo-nest/venv/bin/pip install -q -r /opt/tarelgo-nest/requirements.txt

# 4) secrets (generated once, kept in /etc — never in the repo)
if [ ! -f /etc/temple-issuer/issuer.env ]; then
  mkdir -p /etc/temple-issuer /etc/nest
  ISSUER_KEY=$(openssl rand -hex 24)
  {
    echo "ISSUER_API_KEY=$ISSUER_KEY"
    echo "ISSUER_DB=/srv/temple-issuer/data/issuer.db"
    echo "ISSUER_LOG_FILE=/srv/temple-issuer/data/issuer.log"
    echo "ISSUER_HOST=127.0.0.1"
    echo "ISSUER_PORT=9100"
  } > /etc/temple-issuer/issuer.env
  {
    echo "NEST_SSO_KEY=$(openssl rand -hex 32)"
    echo "NEST_ISSUER_KEY=$ISSUER_KEY"
    echo "NEST_DB_PATH=/srv/nest/data/nest.db"
    echo "NEST_LOG_FILE=/srv/nest/data/nest.log"
    echo "NEST_HOST=127.0.0.1"
    echo "NEST_PORT=9000"
    echo "NEST_ISSUER_DB=/srv/temple-issuer/data/issuer.db"
  } > /etc/nest/nest.env
  chmod 600 /etc/temple-issuer/issuer.env /etc/nest/nest.env
  echo "── secrets generated: /etc/temple-issuer/issuer.env, /etc/nest/nest.env"
fi

# 5) systemd units
cp "$here"/deploy/temple-issuer.service /etc/systemd/system/
cp "$here"/deploy/nest.service          /etc/systemd/system/
cp "$here"/deploy/nest-backup.service   /etc/systemd/system/
cp "$here"/deploy/nest-backup.timer     /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now temple-issuer.service
systemctl enable --now nest-backup.timer
systemctl enable --now nest.service

# 6) reverse proxy skeleton (adjust domain to yours)
if ! command -v caddy >/dev/null 2>&1; then
  echo "── NOTE: Caddy not found — install it and start from deploy/Caddyfile.example"
fi

echo
echo "── DONE. Next steps:"
echo "   1. DNS: A record for nest.example.com + wildcard *.nest.example.com"
echo "   2. TLS: wildcard cert for *.nest.example.com (ACME DNS-01)"
echo "   3. Put deploy/Caddyfile.example (with YOUR domain) as the Caddyfile"
echo "   4. Open https://nest.example.com  -> create the first admin (setup)"
echo "   5. Dashboard -> Invites -> create the first instance"
