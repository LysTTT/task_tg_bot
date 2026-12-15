#!/bin/sh
set -eu
[ "${RESTORE_CONFIRM:-}" = ERASE_DATABASE ] || { echo "Set RESTORE_CONFIRM=ERASE_DATABASE after stopping application services" >&2; exit 2; }
name=${1:-}
case "$name" in ''|*[!a-zA-Z0-9_.-]*|.*) echo "Pass a backup filename from /backups" >&2; exit 2;; esac
case "$name" in taskbot-*.dump) ;; *) exit 2;; esac
[ -f "/backups/$name" ] && [ -f "/backups/$name.sha256" ] || exit 2
(cd /backups && sha256sum -c "$name.sha256")
pg_restore --dbname="$PGDATABASE" --single-transaction --clean --if-exists --no-owner "/backups/$name"
echo "Restore completed"
