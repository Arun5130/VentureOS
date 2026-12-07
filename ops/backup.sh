#!/bin/sh
# Use standard libpq environment variables or a PostgreSQL service definition.
set -eu
: "${VENTUREOS_BACKUP_DIR:?Set VENTUREOS_BACKUP_DIR to the private backup directory}"
umask 077
mkdir -p -- "$VENTUREOS_BACKUP_DIR"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
partial=$(mktemp "$VENTUREOS_BACKUP_DIR/.ventureos-$stamp.XXXXXXXX")
trap 'rm -f -- "$partial"' EXIT
trap 'exit 1' HUP INT TERM
pg_dump --format=custom --no-password --file="$partial"
pg_restore --list "$partial" >/dev/null
archive="$VENTUREOS_BACKUP_DIR/ventureos-$stamp-${partial##*.}.dump"
mv -- "$partial" "$archive"
printf '%s\n' "$archive"
