#!/bin/sh
# Runs inside the `backup` service (postgres:16-alpine). POSIX sh (busybox ash).
#   backup-loop.sh        -> backup now if today's dump is missing, then one pg_dump a day at 03:00
#   backup-loop.sh once   -> one backup now (overwrites today's dump) and exit; used by backup-ahora.sh
# Connection comes from PGHOST/PGUSER/PGPASSWORD/PGDATABASE. A failed dump never stops the loop.
DIR="${BACKUP_DIR:-/backups}"
KEEP="${BACKUP_KEEP:-7}"
AT_HOUR="${BACKUP_HOUR:-3}"
umask 077

now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

write_status() { # ok(true|false) file size error
  printf '{"time": "%s", "file": "%s", "size_bytes": %s, "ok": %s, "error": "%s"}\n' \
    "$(now_utc)" "$2" "$3" "$1" "$4" > "$DIR/.last_backup.tmp" \
    && chmod 644 "$DIR/.last_backup.tmp" && mv "$DIR/.last_backup.tmp" "$DIR/last_backup.json"
}

run_backup() {
  name="tuyoya-$(date +%F).dump"
  tmp="$DIR/.$name.tmp"
  echo "[backup] $(now_utc) pg_dump -Fc -> $DIR/$name"
  if err=$(pg_dump -Fc -f "$tmp" 2>&1) && [ -s "$tmp" ]; then
    mv "$tmp" "$DIR/$name"
    size=$(wc -c < "$DIR/$name" | tr -d ' ')
    # Retention: keep the newest $KEEP daily dumps, delete the rest.
    ls -1 "$DIR"/tuyoya-*.dump 2>/dev/null | sort -r | tail -n +"$((KEEP + 1))" | xargs -r rm -f
    write_status true "$name" "$size" ""
    echo "[backup] ok $name ($size bytes)"
    return 0
  fi
  rm -f "$tmp"
  err=$(printf '%s' "${err:-dump vacío}" | tr '\n\r\t' '   ' | tr -d '"\\' | cut -c1-300)
  write_status false "$name" 0 "$err"
  echo "[backup] FAILED: $err" >&2
  return 1
}

mkdir -p "$DIR"
if [ "$1" = "once" ]; then run_backup; exit $?; fi

[ -f "$DIR/tuyoya-$(date +%F).dump" ] || run_backup || true

while :; do
  h=$(date +%H); m=$(date +%M); s=$(date +%S)
  h=${h#0}; m=${m#0}; s=${s#0}
  now=$(( ${h:-0} * 3600 + ${m:-0} * 60 + ${s:-0} ))
  wait=$(( (AT_HOUR * 3600 - now + 86400) % 86400 ))
  echo "[backup] next run in ${wait}s"
  sleep "$wait"
  run_backup || true
  sleep 5
done
