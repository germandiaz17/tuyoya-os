#!/usr/bin/env bash
# Respaldo manual inmediato de la base de datos (usa el servicio `backup`).
# Uso: scripts/backup-ahora.sh
set -euo pipefail
cd "$(dirname "$0")/.."
echo "+ docker compose exec backup sh /backup-loop.sh once"
docker compose exec backup sh /backup-loop.sh once
echo "Listo. Estado:"
cat backups/last_backup.json
