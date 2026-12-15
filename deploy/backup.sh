#!/bin/sh
set -eu
umask 077
retention=${BACKUP_RETENTION_DAYS:-30}
case "$retention" in ''|*[!0-9]*) echo "Invalid backup retention" >&2; exit 2;; esac
[ "$retention" -ge 1 ] && [ "$retention" -le 3650 ] || exit 2
mkdir -p /backups
tmp=$(mktemp /backups/.pending.XXXXXX)
trap 'rm -f "$tmp"' EXIT HUP INT TERM
pg_dump --format=custom --no-owner --file="$tmp"
pg_restore --list "$tmp" >/dev/null
name="taskbot-$(date -u +%Y%m%dT%H%M%SZ)-${tmp##*.}.dump"
mv "$tmp" "/backups/$name"
(cd /backups && sha256sum "$name" > "$name.sha256")
find /backups -maxdepth 1 -type f -name 'taskbot-*.dump*' -mtime +"$retention" -exec rm -f {} \;
echo "Backup created: $name"
