#!/usr/bin/env sh
# Nightly Postgres backup. Add to cron:  0 3 * * * /srv/purposematch/scripts/backup.sh
set -eu
BACKUP_DIR="${BACKUP_DIR:-./backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
STAMP="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$BACKUP_DIR"
docker compose exec -T db pg_dump -U purposematch purposematch | gzip > "$BACKUP_DIR/purposematch-$STAMP.sql.gz"
find "$BACKUP_DIR" -name 'purposematch-*.sql.gz' -mtime "+$KEEP_DAYS" -delete
echo "backup written: $BACKUP_DIR/purposematch-$STAMP.sql.gz"
