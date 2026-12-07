#!/usr/bin/env bash
# Back up BharatData: the Postgres database first, then the raw and clean data zones. Meant for cron on the VM.
#
#   deploy/scripts/backup.sh [<backup dir>]          default: ~/backups/bharatdata
#   KEEP_DAYS=30 deploy/scripts/backup.sh            how long old backups are kept (default 14 days)
#
# Writes three files per run, stamped with the UTC time:
#   postgres-<stamp>.dump    pg_dump custom format (restore with pg_restore)
#   raw-<stamp>.tar.gz       the immutable raw zone        (/data/raw   in the ingest container)
#   clean-<stamp>.tar.gz     the clean zone: Parquet files (/data/clean in the ingest container)
#
# Order matters: the database is dumped BEFORE the files are archived. A snapshot row is committed only after
# its Parquet file is on disk, and files are never deleted, so every row in the dump has its file in the later
# archive. The other order could capture a row whose file is missing.
#
# Safety: each file is written under a .partial name and renamed only after its command succeeded and the file
# was read back (pg_restore --list / tar -tzf), so a failed run never leaves something that looks like a good
# backup. Old backups are deleted only after all three files of THIS run exist. Files are created 0600: the
# database holds e-mail addresses and API-key hashes.
#
# The stack must be running (docker compose exec). Run from anywhere; it works in the repository this script is in.
set -euo pipefail
umask 077

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
backup_dir="${1:-$HOME/backups/bharatdata}"
keep_days="${KEEP_DAYS:-14}"
if ! [[ "$keep_days" =~ ^[0-9]+$ ]]; then
  echo "KEEP_DAYS must be a whole number of days, got '$keep_days'" >&2
  exit 2
fi

cd "$repo"
mkdir -p "$backup_dir"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
partials=()
cleanup() { if [ "${#partials[@]}" -gt 0 ]; then rm -f "${partials[@]}"; fi; }
trap cleanup EXIT

finish() {  # finish <partial> <final>: keep only a non-empty file
  local partial="$1" final="$2"
  if [ ! -s "$partial" ]; then
    echo "backup failed: $final would be empty" >&2
    return 1
  fi
  mv "$partial" "$final"
}

echo "==> 1/3 Postgres"
db_final="$backup_dir/postgres-$stamp.dump"
db_partial="$db_final.partial"
partials+=("$db_partial")
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > "$db_partial"
docker compose exec -T postgres pg_restore --list < "$db_partial" > /dev/null
finish "$db_partial" "$db_final"

for zone in raw clean; do
  echo "==> archiving the $zone zone"
  final="$backup_dir/$zone-$stamp.tar.gz"
  partial="$final.partial"
  partials+=("$partial")
  # tar exits 1 when a file changed while it was read (a fetch can be running); that is a warning, not a failure.
  docker compose exec -T ingest sh -c "tar -czf - -C /data/$zone .; [ \$? -le 1 ]" > "$partial"
  tar -tzf "$partial" > /dev/null
  finish "$partial" "$final"
done

echo "==> pruning backups older than $keep_days days"
find "$backup_dir" -maxdepth 1 -type f \
  \( -name 'postgres-*.dump' -o -name 'raw-*.tar.gz' -o -name 'clean-*.tar.gz' \) \
  -mtime +"$keep_days" -print -delete

echo "==> done: $db_final and the $stamp raw/clean archives"
