#!/usr/bin/env bash
# TarelGo AIA deployer — idempotent install & update script
# Usage: curl -sSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/deploy.sh | bash
set -euo pipefail

# ─── Config (override via env vars) ────────────────────────────
REPO="${AIA_REPO:-https://github.com/TarelGo/tarelgo-aia.git}"
INSTALL_DIR="${AIA_INSTALL_DIR:-$HOME/tarelgo-aia}"
SERVICE_NAME="${AIA_SERVICE_NAME:-tarelgo-aia}"
PORT="${AIA_PORT:-8000}"
SILENT="${AIA_SILENT:-0}"

# ─── Colors ────────────────────────────────────────────────────
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; N='\033[0m'
log()  { echo -e "${G}▶${N} $*"; }
warn() { echo -e "${Y}⚠${N} $*"; }
err()  { echo -e "${R}✖${N} $*" >&2; }

# ─── Prereqs ───────────────────────────────────────────────────
check_prereqs() {
  log "Checking prerequisites..."
  local missing=()
  command -v python3 >/dev/null || missing+=("python3")
  command -v git     >/dev/null || missing+=("git")

  if [[ ${#missing[@]} -gt 0 ]]; then
    warn "Missing: ${missing[*]}"
    if command -v apt-get >/dev/null; then
      log "Installing via apt..."
      sudo apt-get update -qq
      sudo apt-get install -y python3 python3-venv python3-pip git
    else
      err "Please install manually: ${missing[*]}"
      exit 1
    fi
  fi

  local pyver
  pyver=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
  if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"; then
    log "Python $pyver OK"
  else
    err "Python 3.10+ required, found $pyver"
    exit 1
  fi
}

# ─── Install / update ─────────────────────────────────────────
install_or_update() {
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    log "Existing install at $INSTALL_DIR — updating"
    cd "$INSTALL_DIR"
    git pull --ff-only origin main
  else
    log "Cloning into $INSTALL_DIR"
    git clone "$REPO" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
  fi
}

# ─── venv + deps ──────────────────────────────────────────────
setup_python() {
  log "Setting up Python environment"
  [[ -d ".venv" ]] || python3 -m venv .venv
  # shellcheck disable=SC1091
  source .venv/bin/activate
  pip install --quiet --upgrade pip
  pip install --quiet -r requirements.txt
  log "Dependencies installed"
}

# ─── .env ─────────────────────────────────────────────────────
setup_env() {
  if [[ -f ".env" ]]; then
    log ".env exists — leaving as is"
    return
  fi

  log "Creating .env from example"
  cp .env.example .env

  local admin_path
  admin_path="panel-$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  sed -i "s|^AIA_ADMIN_PATH=.*|AIA_ADMIN_PATH=$admin_path|" .env

  if [[ "$SILENT" == "0" ]]; then
    echo
    log "Enter LLM API keys (press Enter to skip any)"
    read -rp "  GEMINI_API_KEY: "     gemini     || true
    read -rp "  GROQ_API_KEY: "       groq       || true
    read -rp "  OPENROUTER_API_KEY: " openrouter || true
    [[ -n "$gemini"     ]] && sed -i "s|^GEMINI_API_KEY=.*|GEMINI_API_KEY=$gemini|" .env
    [[ -n "$groq"       ]] && sed -i "s|^GROQ_API_KEY=.*|GROQ_API_KEY=$groq|" .env
    [[ -n "$openrouter" ]] && sed -i "s|^OPENROUTER_API_KEY=.*|OPENROUTER_API_KEY=$openrouter|" .env
  fi

  chmod 600 .env
  log "Admin path generated: $admin_path"
}

# ─── systemd ──────────────────────────────────────────────────
setup_service() {
  if ! command -v systemctl >/dev/null; then
    warn "systemd not available — skipping service setup"
    return
  fi

  local svc="/etc/systemd/system/${SERVICE_NAME}.service"

  if [[ -f "$svc" ]]; then
    log "Service exists — restarting"
    sudo systemctl restart "$SERVICE_NAME"
    return
  fi

  log "Creating systemd service: $SERVICE_NAME"
  local user
  user=$(whoami)

  sudo tee "$svc" >/dev/null <<EOF
[Unit]
Description=TarelGo AIA
After=network.target

[Service]
Type=simple
User=$user
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
ExecStart=$INSTALL_DIR/.venv/bin/uvicorn aia.web.app:app --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  sudo systemctl daemon-reload
  sudo systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
  sudo systemctl start  "$SERVICE_NAME"
  log "Service started"
}

# ─── Health ───────────────────────────────────────────────────
health_check() {
  sleep 2
  if curl -sf "http://127.0.0.1:$PORT/health" >/dev/null; then
    log "Health check OK"
  else
    warn "Health check failed — check: journalctl -u $SERVICE_NAME -n 50"
  fi
}

# ─── Banner ───────────────────────────────────────────────────
print_banner() {
  local admin_path
  admin_path=$(grep '^AIA_ADMIN_PATH=' .env | cut -d= -f2)
  echo
  echo -e "${G}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${N}"
  echo -e "${G}  TarelGo AIA is ready${N}"
  echo -e "${G}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${N}"
  echo
  echo "  Install dir:  $INSTALL_DIR"
  echo "  Service:      $SERVICE_NAME"
  echo "  Port:         $PORT (localhost only)"
  echo
  echo "  Admin path:   /$admin_path"
  echo "  Local URL:    http://127.0.0.1:$PORT/$admin_path"
  echo
  echo "  Remote access:"
  echo "    ssh -L $PORT:localhost:$PORT $(whoami)@<this-server>"
  echo "    then open http://127.0.0.1:$PORT/$admin_path"
  echo
  echo "  Manage:"
  echo "    sudo systemctl {status,restart,stop} $SERVICE_NAME"
  echo "    journalctl -u $SERVICE_NAME -f"
  echo
}

# ─── Main ─────────────────────────────────────────────────────
main() {
  log "TarelGo AIA deployer"
  echo
  check_prereqs
  install_or_update
  setup_python
  setup_env
  setup_service
  health_check || true
  print_banner
}

main "$@"