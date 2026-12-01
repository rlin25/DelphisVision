#!/bin/sh
# Postgres backups for the production stack (DV-080). Runs inside the `pg-backup` service
# (same postgres image as the database, so pg_dump always matches the server version).
#
#   pg-backup.sh          loop forever: one dump per day at BACKUP_AT (UTC, HHMM), then rotate
#   pg-backup.sh once     take one dump now and rotate (make prod-backup)
#
# Dumps are custom-format (`pg_dump -Fc`), written to /backups/delphisvision-<UTC stamp>.dump
# through a temporary name, so a half-written file is never mistaken for a backup.
# Rotation deletes dumps older than BACKUP_KEEP_DAYS days. Restore steps: deploy/RUNBOOK.md.
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_AT="${BACKUP_AT:-0330}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
export PGHOST="${PGHOST:-postgres}" PGUSER="${PGUSER:-delphisvision}" PGDATABASE="${PGDATABASE:-delphisvision}"
# PGPASSWORD comes from the environment (compose passes POSTGRES_PASSWORD); never echoed.

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) pg-backup: $*"; }

backup() {
	umask 077
	mkdir -p "$BACKUP_DIR"
	stamp="$(date -u +%Y%m%dT%H%M%SZ)"
	final="$BACKUP_DIR/delphisvision-$stamp.dump"
	tmp="$final.partial"
	if pg_dump -Fc --no-owner --file="$tmp"; then
		mv "$tmp" "$final"
		log "wrote $final ($(du -h "$final" | cut -f1))"
	else
		rm -f "$tmp"
		log "pg_dump FAILED"
		return 1
	fi
	find "$BACKUP_DIR" -maxdepth 1 -name 'delphisvision-*.dump' -mtime +"$BACKUP_KEEP_DAYS" -print -delete |
		while read -r old; do log "rotated out $old"; done
	find "$BACKUP_DIR" -maxdepth 1 -name '*.partial' -mmin +120 -delete
}

if [ "${1:-}" = "once" ]; then
	backup
	exit $?
fi

log "daily at ${BACKUP_AT} UTC, keeping ${BACKUP_KEEP_DAYS} days, into ${BACKUP_DIR}"
last_day=""
while true; do
	today="$(date -u +%Y%m%d)"
	if [ "$(date -u +%H%M)" = "$BACKUP_AT" ] && [ "$today" != "$last_day" ]; then
		# A failed dump is retried at the next day's slot; the log line shows it in `make prod-logs`.
		backup || true
		last_day="$today"
	fi
	sleep 30
done
