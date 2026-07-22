#!/bin/bash
# Photoframe Remote Transcode Service - Installation script
# Run INSIDE a plain Debian LXC CT on Proxmox (not on the Raspberry Pi
# itself): sudo bash install.sh
#
# Why this exists: the Pi Zero 2 W's own H.264 hardware ENCODER was
# confirmed broken on-device (corrupts video regardless of content,
# resolution, or encoder tool - see this project's own debugging notes),
# and software-encoding on the Pi's weak CPU is slow and OOM-risky on
# large sources. This service does that same encoding/downscaling work on
# whatever machine hosts this CT instead, reached over the LAN.
#
# This script is idempotent - re-running it after a code update just
# refreshes the venv/app files and restarts the service; it won't
# regenerate the API key if one already exists.
#
# Quick code deploy (no apt/venv refresh - just for iterating on
# app.py/serve.py without waiting through the full install every time):
#   sudo bash install.sh --deploy
# Only use this once a full install has already been run at least once
# (needs the venv/systemd unit/env file from that to already exist). If
# requirements.txt changed, run the full install instead.

set -e

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }

[[ $EUID -ne 0 ]] && error "Please run as root: sudo bash install.sh"

DEPLOY_MODE=0
[[ "$1" == "--deploy" ]] && DEPLOY_MODE=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/photoframe-transcode"
ENV_FILE="/etc/photoframe-transcode.env"
SERVICE_PORT="${SERVICE_PORT:-8090}"

# ---------------------------------------------------------------------------
# Deploy mode: copy the changed source files onto an already-installed CT
# and restart the service - skips apt-get and the venv/pip install, which
# are the slow parts and don't need to be redone just because
# app.py/serve.py changed.
# ---------------------------------------------------------------------------
if [[ "$DEPLOY_MODE" -eq 1 ]]; then
    [[ -d "$INSTALL_DIR" && -x "$INSTALL_DIR/venv/bin/python" ]] || \
        error "$INSTALL_DIR (or its venv) doesn't exist yet - run a full install first: sudo bash install.sh"

    info "Deploy: copying source files"
    cp "$SCRIPT_DIR/app.py"   "$INSTALL_DIR/"
    cp "$SCRIPT_DIR/serve.py" "$INSTALL_DIR/"

    info "Deploy: restarting service"
    systemctl restart photoframe-transcode

    info "Deploy complete - photoframe-transcode is running the updated code"
    exit 0
fi

info "Install directory: $INSTALL_DIR"

# ---------------------------------------------------------------------------
# 1/5 - apt packages
# ---------------------------------------------------------------------------
info "1/5 Installing apt packages (python3, ffmpeg)..."
apt-get update -qq
apt-get install -y python3 python3-venv python3-pip ffmpeg >/dev/null

# ---------------------------------------------------------------------------
# 2/5 - install files + venv
# ---------------------------------------------------------------------------
info "2/5 Installing files..."
mkdir -p "$INSTALL_DIR"
cp "$SCRIPT_DIR/app.py"   "$INSTALL_DIR/"
cp "$SCRIPT_DIR/serve.py" "$INSTALL_DIR/"

if [[ ! -d "$INSTALL_DIR/venv" ]]; then
    info "Creating venv..."
    python3 -m venv "$INSTALL_DIR/venv"
fi
"$INSTALL_DIR/venv/bin/pip" install --quiet --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install --quiet -r "$SCRIPT_DIR/requirements.txt"

# ---------------------------------------------------------------------------
# 3/5 - API key (generated once, reused on subsequent installs)
# ---------------------------------------------------------------------------
info "3/5 Setting up API key..."
if [[ -f "$ENV_FILE" ]] && grep -q '^SERVICE_API_KEY=' "$ENV_FILE"; then
    info "Existing API key found in $ENV_FILE - keeping it."
else
    API_KEY="$(openssl rand -hex 24)"
    cat > "$ENV_FILE" << EOF
SERVICE_API_KEY=$API_KEY
SERVICE_PORT=$SERVICE_PORT
EOF
    chmod 600 "$ENV_FILE"
    info "Generated a new API key and saved it to $ENV_FILE"
fi

# ---------------------------------------------------------------------------
# 4/5 - systemd unit + log file
# ---------------------------------------------------------------------------
info "4/5 Setting up systemd service..."
LOG_FILE="/var/log/photoframe-transcode.log"
touch "$LOG_FILE"

cat > /etc/systemd/system/photoframe-transcode.service << EOF
[Unit]
Description=Photoframe Remote Transcode Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$INSTALL_DIR/venv/bin/python $INSTALL_DIR/serve.py
Restart=on-failure
RestartSec=5
# app.py's own logging.basicConfig() only ever attaches a plain
# StreamHandler (stdout) - deliberately NOT its own FileHandler on top of
# this redirect. The Pi's sync.py had both at once at one point, which
# wrote every log line into the file twice, byte-identical down to the
# millisecond - one mechanism only, here or in Python, never both.
StandardOutput=append:$LOG_FILE
StandardError=append:$LOG_FILE

[Install]
WantedBy=multi-user.target
EOF

# Same reasoning as the Pi's own install.sh: this service doesn't reopen
# its log file on a signal, so copytruncate is needed instead of a plain
# rotate (which would leave it writing into the renamed, unrotated file).
cat > /etc/logrotate.d/photoframe-transcode << EOF
$LOG_FILE {
    weekly
    maxsize 20M
    rotate 4
    compress
    missingok
    notifempty
    copytruncate
}
EOF

systemctl daemon-reload
systemctl enable --now photoframe-transcode
systemctl restart photoframe-transcode

# ---------------------------------------------------------------------------
# 5/5 - done
# ---------------------------------------------------------------------------
info "5/5 Done."
CT_IP="$(hostname -I | awk '{print $1}')"
API_KEY_VALUE="$(grep '^SERVICE_API_KEY=' "$ENV_FILE" | cut -d= -f2)"

echo ""
echo "==============================================================="
echo "  Service URL:  http://$CT_IP:$SERVICE_PORT"
echo "  API key:      $API_KEY_VALUE"
echo ""
echo "  Enter both of these in the Pi's web UI under Display ->"
echo "  Media processing -> Remote."
echo ""
echo "  Check it's alive:  curl http://$CT_IP:$SERVICE_PORT/health"
echo "  Logs (live):        sudo journalctl -u photoframe-transcode -f"
echo "  Logs (file):        sudo tail -f $LOG_FILE"
echo "==============================================================="
