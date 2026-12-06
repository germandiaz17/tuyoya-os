#!/usr/bin/env bash
# Run once with sudo on the server (CachyOS): TuyOS starts by itself every time Linux boots,
# and the `tuyos` command is available everywhere.
#   sudo ./scripts/instalar-arranque.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Córrelo con sudo: sudo $0"; exit 1; }
DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
OWNER="${SUDO_USER:-$(stat -c %U "$DIR")}"

# 1. Docker starts at boot, and the owner can use it without sudo.
systemctl enable --now docker.service
usermod -aG docker "$OWNER" || true

# 2. Plain `docker compose up -d` also brings up the tunnel (ngrok) and egress (Dropi IP).
grep -q '^COMPOSE_PROFILES=' "$DIR/.env" || echo 'COMPOSE_PROFILES=tunnel,egress' >> "$DIR/.env"

# 3. A systemd service that brings TuyOS up after Docker and the network are ready.
cat > /etc/systemd/system/tuyoya-os.service <<UNIT
[Unit]
Description=TuyoYa OS (TuyOS)
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$DIR
Environment=COMPOSE_PROFILES=tunnel,egress
ExecStart=/usr/bin/docker compose up -d
ExecStop=/usr/bin/docker compose stop
TimeoutStartSec=600

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now tuyoya-os.service

# 4. The `tuyos` command.
chmod +x "$DIR/scripts/tuyos"
ln -sf "$DIR/scripts/tuyos" /usr/local/bin/tuyos

echo "Listo ✅  TuyOS arranca solo con CachyOS. Comandos: tuyos estado | tuyos logs | tuyos actualizar"
