#!/bin/sh
set -eu
trap 'exit 0' TERM INT
while :; do
  if ! sh /scripts/backup.sh; then echo "Backup failed, see container logs" >&2; fi
  sleep 86400 &
  wait $! || true
done
