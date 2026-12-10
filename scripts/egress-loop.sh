#!/bin/sh
# Runs inside the `egress` service (alpine + openssh-client). POSIX sh (busybox ash).
# Keeps the SOCKS proxy for Dropi (port 1080) up through the VPS, and NEVER exits: when the SSH
# tunnel drops (no network after a reboot, VPS restart, Wi-Fi change) it waits and reconnects.
# A container that stays up keeps the name `egress` resolvable for the api and worker, so a lost
# tunnel shows as a short Dropi error that heals by itself, not as "name resolution" forever.
set -u
HOST="${EGRESS_HOST:-unset}"
install -m 600 /run/key /tmp/key
wait=5
while true; do
  if ! command -v ssh >/dev/null 2>&1; then
    apk add --no-cache openssh-client >/dev/null 2>&1 || { echo "sin red para instalar ssh; reintento en 10 s"; sleep 10; continue; }
  fi
  echo "$(date -u +%FT%TZ) conectando al VPS $HOST"
  start=$(date +%s)
  ssh -N -i /tmp/key -D 0.0.0.0:1080 \
    -o UserKnownHostsFile=/known/known_hosts -o StrictHostKeyChecking=accept-new \
    -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    -o ExitOnForwardFailure=yes "root@$HOST"
  code=$?
  # A tunnel that lived more than a minute was healthy: retry fast. Repeated quick failures back off to 60 s.
  if [ $(( $(date +%s) - start )) -gt 60 ]; then wait=5; else wait=$(( wait * 2 )); [ "$wait" -gt 60 ] && wait=60; fi
  echo "$(date -u +%FT%TZ) túnel caído (código $code); reintento en ${wait} s"
  sleep "$wait"
done
