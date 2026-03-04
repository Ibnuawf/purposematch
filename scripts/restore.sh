#!/usr/bin/env sh
# Restore a backup:  ./scripts/restore.sh backups/purposematch-YYYYmmdd-HHMMSS.sql.gz
set -eu
FILE="${1:?usage: restore.sh <backup.sql.gz>}"

echo "Restoring $FILE — this OVERWRITES the current database. Ctrl-C to abort (5s)…"
sleep 5
gunzip -c "$FILE" | docker compose exec -T db psql -U purposematch purposematch
echo "restore complete"
