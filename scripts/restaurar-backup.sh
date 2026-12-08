#!/usr/bin/env bash
# Restaura un respaldo en la base de datos en ejecución (servicio `db`).
# Uso: scripts/restaurar-backup.sh <archivo.dump> --si-restaurar
set -euo pipefail
cd "$(dirname "$0")/.."

uso() {
  cat <<TXT
Uso: scripts/restaurar-backup.sh <archivo.dump> --si-restaurar

  <archivo.dump>   nombre (o ruta) de un respaldo en ./backups, p. ej. tuyoya-2026-12-07.dump
  --si-restaurar   confirmación obligatoria: SOBRESCRIBE los datos actuales de la base

Pasos: detiene api y worker, ejecuta pg_restore --clean --if-exists y vuelve a iniciarlos.
Respaldos disponibles:
TXT
  ls -1 backups/tuyoya-*.dump 2>/dev/null | sed 's/^/  /' || true
}

if [ "${2:-}" != "--si-restaurar" ] || [ -z "${1:-}" ]; then
  uso
  exit 1
fi
archivo="$(basename "$1")"
if [ ! -f "backups/$archivo" ]; then
  echo "No existe backups/$archivo" >&2
  exit 1
fi

run() { echo "+ $*"; "$@"; }

run docker compose stop api worker
# pg_restore runs inside the backup container (same client version, same DB credentials).
run docker compose exec -T backup sh -c 'pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" "$1"' _ "/backups/$archivo" || \
  echo "pg_restore terminó con avisos (revísalos arriba); con --clean es común ver errores menores."
run docker compose start api worker
echo "Restauración de $archivo terminada."
