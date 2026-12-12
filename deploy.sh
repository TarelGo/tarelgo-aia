#!/usr/bin/env bash
# TarelGo AIA deployer — idempotent install & update
# Usage: curl -sSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/deploy.sh | bash
set -euo pipefail

# ─── Config ────────────────────────────────────────────────────
REPO="${AIA_REPO:-https://github.com/TarelGo/tarelgo-aia.git}"
SERVICE_NAME="${AIA_SERVICE_NAME:-tarelgo-aia}"
SILENT="${AIA_SILENT:-0}"
INSTALL_DIR="${AIA_INSTALL_DIR:-}"
PORT="${AIA_PORT:-}" # Может быть пустым, определится ниже

# ─── Colors ────────────────────────────────────────────────────
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; C='\033[0;36m'; N='\033[0m'
log()  { echo -e "${G}▶${N} $*"; }
warn() { echo -e "${Y}⚠${N} $*"; }
err()  { echo -e "${R}✖${N} $*" >&2; }
hint() { echo -e "${C}→${N} $*"; }

# ─── Interactive prompt that works with `curl | bash` ─────────
ask() {
  local prompt="$1" default="${2:-}" answer=""
  if [[ "$SILENT" == "1" ]]; then
    echo "$default"; return
  fi
  local prefix
  if [[ -n "$default" ]]; then prefix="$prompt [$default]: "; else prefix="$prompt: "; fi

  if [[ -t 0 ]]; then
    read -rp "$prefix" answer || answer=""
  elif [[ -e /dev/tty ]]; then
    read -rp "$prefix" answer </dev/tty || answer=""
  else
    echo "$default"; return
  fi
  echo "${answer:-$default}"
}

# ─── Path normalization ────────────────────────────────────────
normalize_path() {
  local p="${1/#\~/$HOME}"
  [[ "$p" != /* ]] && p="$PWD/$p"
  if command -v realpath >/dev/null 2>&1; then
    realpath -m "$p" 2>/dev/null || echo "${p%/}"
  else
    echo "${p%/}"
  fi
}

# ─── Search for existing installations ─────────────────────────
find_existing_install() {
  local found=()

  if command -v systemctl >/dev/null 2>&1; then
    local wd
    wd=$(systemctl show "$SERVICE_NAME" -p WorkingDirectory --value 2>/dev/null || true)
    if [[ -n "$wd" && -d "$wd/.git" ]]; then
      found+=("$wd")
    fi
  fi

  for p in "$HOME/tarelgo-aia" "/opt/tarelgo-aia" "/var/www/tarelgo-aia" "/srv/tarelgo-aia"; do
    [[ -d "$p/.git" && -f "$p/aia/config.py" ]] && found+=("$p")
  done

  while IFS= read -r d; do
    [[ -d "$d/.git" && -f "$d/aia/config.py" ]] && found+=("$d")
  done < <(find "$HOME" -maxdepth 3 -type d -name "tarelgo-aia" 2>/dev/null || true)

  printf '%s\n' "${found[@]}" | awk '!seen[$0]++'
}

# ─── Choose install directory ─────────────────────────────────
choose_install_dir() {
  if [[ -n "$INSTALL_DIR" ]]; then
    log "Using AIA_INSTALL_DIR from env: $INSTALL_DIR"
    INSTALL_DIR=$(normalize_path "$INSTALL_DIR")
    return
  fi

  log "Searching for existing TarelGo AIA installations..."
  local existing
  existing=$(find_existing_install)

  if [[ -n "$existing" ]]; then
    echo
    log "Found existing installation(s):"
    local -a arr=()
    local i=1
    while IFS= read -r dir; do
      [[ -z "$dir" ]] && continue
      echo "  ${C}[$i]${N} $dir"
      arr+=("$dir")
      ((i++))
    done <<< "$existing"
    echo

    local default_dir="${arr[0]}"
    local answer
    if [[ "${#arr[@]}" -eq 1 ]]; then
      hint "Press Enter to update it, or type a different path / a number"
    else
      hint "Enter a number to pick, a path, or press Enter for #1"
    fi
    answer=$(ask "Install directory" "$default_dir")

    if [[ "$answer" =~ ^[0-9]+$ ]]; then
      local idx=$((answer - 1))
      if [[ "$idx" -ge 0 && "$idx" -lt "${#arr[@]}" ]]; then
        INSTALL_DIR="${arr[$idx]}"
      else
        err "Invalid number: $answer"
        exit 1
      fi
    else
      INSTALL_DIR=$(normalize_path "$answer")
    fi
  else
    log "No existing installation found"
    local default_dir="$HOME/tarelgo-aia"
    local answer
    answer=$(ask "Where to install" "$default_dir")
    INSTALL_DIR=$(normalize_path "$answer")
  fi

  echo
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    local remote
    remote=$(git -C "$INSTALL_DIR" remote get-url origin 2>/dev/null || echo "")
    if [[ "$remote" != *"tarelgo-aia"* ]]; then
      err "Existing .git at $INSTALL_DIR has unexpected remote: $remote"
      err "Refusing to touch it."
      exit 1
    fi
    log "Mode: ${C}UPDATE${N} → $INSTALL_DIR"
  elif [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]]; then
    err "Directory exists, is not empty, and is not a git repo:"
    err "  $INSTALL_DIR"
    err "Remove it manually or pick a different path."
    exit 1
  else
    log "Mode: ${C}FRESH INSTALL${N} → $INSTALL_DIR"
  fi
}

# ─── Choose port ──────────────────────────────────────────────
choose_port() {
  # 1. Env var priority
  if [[ -n "$PORT" ]]; then
    log "Using AIA_PORT from env: $PORT"
    return
  fi

  # 2. Detect from existing systemd service
  local svc="/etc/systemd/system/${SERVICE_NAME}.service"
  if [[ -f "$svc" ]]; then
    local detected
    detected=$(sed -n 's/.*--port[ =]\([0-9]\+\).*/\1/p' "$svc" | head -1 || true)
    if [[ -n "$detected" ]]; then
      PORT="$detected"
      log "Detected port from systemd service: $PORT"
    fi
  fi

  # 3. Detect from .env
  if [[ -f "$INSTALL_DIR/.env" ]]; then
    local env_port
    env_port=$(sed -n 's/^AIA_PORT=\([0-9]\+\).*/\1/p' "$INSTALL_DIR/.env" | head -1 || true)
    if [[ -n "$env_port" ]]; then
      PORT="$env_port"
      log "Detected port from .env: $PORT"
    fi
  fi

  # 4. Fallback to default 8000
  PORT="${PORT:-8000}"

  # 5. Ask user
  if [[ "$SILENT" == "0" ]]; then
    local answer
    answer=$(ask "Port for the admin panel" "$PORT")
    PORT="$answer"
  fi

  # 6. Validate
  if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [[ "$PORT" -lt 1 ]] || [[ "$PORT" -gt 65535 ]]; then
    err "Invalid port: $PORT (must be 1–65535)"
    exit 1
  fi

  # 7. Check if port is in use (optional warning)
  if command -v ss >/dev/null 2>&1 && ss -tuln 2>/dev/null | grep -q ":$PORT "; then
    warn "Port $PORT appears to be in use by another process. The service may fail to start."
  fi
}

# ─── Prereqs ──────────────────────────────────────────────────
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

  if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"; then
    log "Python $(python3 -c 'import sys;print(f\"{sys.version_info.major}.{sys.version_info.minor}\")') OK"
  else
    err "Python 3.10+ required"
    exit 1
  fi
}

# ─── Clone or pull ────────────────────────────────────────────
install_or_update() {
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    cd "$INSTALL_DIR"
    git pull --ff-only origin main
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    git clone "$REPO" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
  fi
}

# ─── venv + deps ──────────────────────────────────────────────
setup_python() {
  cd "$INSTALL_DIR"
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
  cd "$INSTALL_DIR"
  if [[ -f ".env" ]]; then
    log ".env exists — leaving as is"
    # Ensure AIA_PORT is saved to .env for next runs
    if ! grep -q "^AIA_PORT=" .env; then
      echo "AIA_PORT=$PORT" >> .env
    fi
    return
  fi

  log "Creating .env from example"
  cp .env.example .env

  local admin_path
  admin_path="panel-$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  sed -i "s|^AIA_ADMIN_PATH=.*|AIA_ADMIN_PATH=$admin_path|" .env
  echo "AIA_PORT=$PORT" >> .env

  if [[ "$SILENT" == "0" ]]; then
    echo
    log "Enter LLM API keys (press Enter to skip any)"
    local gemini groq openrouter
    gemini=$(ask "  GEMINI_API_KEY")
    groq=$(ask "  GROQ_API_KEY")
    openrouter=$(ask "  OPENROUTER_API_KEY")
    [[ -n "$gemini"     ]] && sed -i "s|^GEMINI_API_KEY=.*|GEMINI_API_KEY=$gemini|" .env
    [[ -n "$groq"       ]] && sed -i "s|^GROQ_API_KEY=.*|GROQ_API_KEY=$groq|" .env
    [[ -n "$openrouter" ]] && sed -i "s|^OPENROUTER_API_KEY=.*|OPENROUTER_API_KEY=$openrouter|" .env
  fi

  chmod 600 .env
  log "Admin path generated: $admin_path"
}

# ─── systemd ──────────────────────────────────────────────────
setup_service() {
  cd "$INSTALL_DIR"
  if ! command -v systemctl >/dev/null; then
    warn "systemd not available — skipping service setup"
    return
  fi

  local svc="/etc/systemd/system/${SERVICE_NAME}.service"

  if [[ -f "$svc" ]]; then
    # Update the port in the existing service file if it changed
    if ! grep -q "\-\-port $PORT" "$svc"; then
      log "Updating port in existing service file to $PORT"
      sudo sed -i "s|\-\-port [0-9]*|--port $PORT|g" "$svc"
      sudo systemctl daemon-reload
    fi
    log "Service exists — restarting"
    sudo systemctl restart "$SERVICE_NAME"
    return
  fi

  log "Creating systemd service: $SERVICE_NAME"
  local user; user=$(whoami)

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

# ─── Health check ─────────────────────────────────────────────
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
  cd "$INSTALL_DIR"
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
  echo
  choose_install_dir
  echo
  choose_port
  echo
  install_or_update
  setup_python
  setup_env
  setup_service
  health_check || true
  print_banner
}

main "$@"