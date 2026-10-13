#!/usr/bin/env bash
# Backup of the production stack's own data (M13 P4; RUNBOOK.md §5).
#
#   tools/production/backup.sh [--keep N] [--stop-writers] [--min-free-mb MB]
#   tools/production/backup.sh --prune-only [--keep N]
#
# Writes /opt/rag-assistant/backups/<UTC timestamp>/ (0700) holding:
#   mariadb.sql.gz            consistent dump (--single-transaction) of our database only
#   qdrant/<collection>.snapshot   one Qdrant snapshot per collection
#   volumes/<name>.tar.gz     the library originals and the LMS sync reports
#   volumes/<name>.sha256     SHA-256 of every file in that archive (read from the archive)
#   manifest.json             format, time, Alembic head, rows per table (counted from the
#                             dump), points per collection, files per volume
#   SHA256SUMS                every file above, `sha256sum -c` compatible
#
# It works in <timestamp>.partial and renames it only when everything above
# is written and re-verified, so a directory without the suffix is complete.
# It then keeps the newest N complete backups (default 14) and deletes older
# complete ones; it never deletes anything else, and nothing outside
# RAG_BACKUP_DIR.  Exit status: 0 done, 1 failed (its own .partial removed),
# 2 usage.
#
# Settings (environment; defaults are production): RAG_ROOT, RAG_BACKUP_DIR,
# RAG_COMPOSE_FILE, RAG_ENV_FILE, RAG_COMPOSE_PROJECT, RAG_ORIGINALS_VOLUME,
# RAG_LMS_REPORTS_VOLUME, RAG_BACKUP_KEEP.
set -Eeuo pipefail
umask 077

# shellcheck source=tools/production/backup-lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/backup-lib.sh"

usage() { sed -n '4,5p' "${BASH_SOURCE[0]}" | sed 's/^# *//' >&2; exit 2; }

keep=${RAG_BACKUP_KEEP:-14}
stop_writers=false
prune_only=false
min_free_mb=5120
while (($#)); do
  case "$1" in
    --keep) (($# >= 2)) || usage; keep=$2; shift 2 ;;
    --stop-writers) stop_writers=true; shift ;;
    --prune-only) prune_only=true; shift ;;
    --min-free-mb) (($# >= 2)) || usage; min_free_mb=$2; shift 2 ;;
    -h|--help) usage ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage ;;
  esac
done
[[ "$keep" =~ ^[1-9][0-9]{0,3}$ ]] || { echo "--keep must be an integer from 1 to 9999" >&2; exit 2; }
[[ "$min_free_mb" =~ ^[0-9]{1,9}$ ]] || { echo "--min-free-mb must be a non-negative integer" >&2; exit 2; }

[[ -d "$RAG_BACKUP_DIR" && ! -L "$RAG_BACKUP_DIR" ]] \
  || die "RAG_BACKUP_DIR ($RAG_BACKUP_DIR) must be an existing directory, not a symlink"
RAG_BACKUP_DIR=$(cd "$RAG_BACKUP_DIR" && pwd -P)

# One run at a time (mkdir is atomic; flock is not on every host).
lock="$RAG_BACKUP_DIR/.backup.lock"
mkdir "$lock" 2>/dev/null \
  || die "another backup holds $lock (if none is running, remove that directory by hand)"
partial=""
writers_stopped=""
cleanup() {
  local status=$?
  if [[ -n "$writers_stopped" ]]; then
    log "starting the writers again: $writers_stopped"
    # shellcheck disable=SC2086
    dc start $writers_stopped || log "WARNING: could not start $writers_stopped; start them by hand"
  fi
  if ((status != 0)) && [[ -n "$partial" && "$partial" == "$RAG_BACKUP_DIR"/*.partial && -d "$partial" ]]; then
    rm -rf -- "$partial"
    log "removed the incomplete $partial"
  fi
  rmdir -- "$lock" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

# Keep the newest $keep complete backups.  Only direct children named exactly
# <YYYYmmddTHHMMSSZ> that are real directories holding SHA256SUMS and
# manifest.json are candidates; anything else in the directory is left alone.
prune() {
  local entry name candidates=()
  for entry in "$RAG_BACKUP_DIR"/*; do
    name=${entry##*/}
    [[ "$name" =~ $BACKUP_NAME_RE ]] || continue
    [[ -d "$entry" && ! -L "$entry" ]] || continue
    [[ -f "$entry/SHA256SUMS" && -f "$entry/manifest.json" ]] || continue
    candidates+=("$name")
  done
  local count=${#candidates[@]} i
  ((count > keep)) || { log "retention: $count complete backup(s), keeping up to $keep"; return 0; }
  # Glob order is lexical, and the name is a UTC timestamp, so oldest first.
  for ((i = 0; i < count - keep; i++)); do
    name=${candidates[i]}
    [[ "$name" =~ $BACKUP_NAME_RE ]] || die "refusing to delete $name"
    rm -rf -- "${RAG_BACKUP_DIR:?}/$name"
    log "retention: deleted $name"
  done
}

if $prune_only; then
  require_commands date
  prune
  exit 0
fi

require_commands docker python3 gzip df date hostname
command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' \
  || die "python3 3.8 or newer is required"

free_mb=$(df -Pm "$RAG_BACKUP_DIR" | awk 'NR == 2 {print $4}')
[[ "$free_mb" =~ ^[0-9]+$ ]] || die "cannot read the free space of $RAG_BACKUP_DIR"
((free_mb >= min_free_mb)) || die "only ${free_mb} MB free in $RAG_BACKUP_DIR (need ${min_free_mb}); nothing written"

require_running "$MARIADB_SERVICE" "$QDRANT_SERVICE"

ts=$(date -u +%Y%m%dT%H%M%SZ)
final="$RAG_BACKUP_DIR/$ts"
partial="$final.partial"
[[ ! -e "$final" && ! -e "$partial" ]] || die "$final already exists"
mkdir -m 0700 -- "$partial"
mkdir -m 0700 -- "$partial/qdrant" "$partial/volumes" "$partial/.work"
manifest="$partial/manifest.json"
QDRANT_RAW="$partial/.work/qdrant-response"

if $stop_writers; then
  running=$(running_writers)
  if [[ -n "$running" ]]; then
    log "stopping the writers for a mutually consistent backup: $running"
    # shellcheck disable=SC2086
    dc stop $running
    writers_stopped=$running
  fi
fi

py manifest-put "$manifest" format "$BACKUP_FORMAT" str
py manifest-put "$manifest" created_at "$ts" str
py manifest-put "$manifest" compose_project "$RAG_COMPOSE_PROJECT" str
py manifest-put "$manifest" host "$(hostname)" str
release=""
if [[ -L "$RAG_ROOT/current" ]]; then release=$(basename "$(readlink "$RAG_ROOT/current")"); fi
py manifest-put "$manifest" release "$release" str
py manifest-put "$manifest" writers_stopped "$([[ -n "$writers_stopped" ]] && echo true || echo false)" json

# ---- MariaDB ----------------------------------------------------------------
log "MariaDB: dumping our database (single transaction)"
mariadb_run "$MARIADB_DUMP_SCRIPT" | gzip -c > "$partial/mariadb.sql.gz"
gzip -t "$partial/mariadb.sql.gz"
database=$(printf 'SELECT DATABASE();\n' | mariadb_query)
[[ -n "$database" ]] || die "could not read the database name"
summary=$(py dump-summary "$partial/mariadb.sql.gz" "$ALEMBIC_VERSION_TABLE")
py manifest-put "$manifest" mariadb.file mariadb.sql.gz str
py manifest-put "$manifest" mariadb.database "$database" str
py manifest-put "$manifest" mariadb.tables "$(printf '%s' "$summary" | py json-get tables)" json
heads=$(printf '%s' "$summary" | py json-get alembic_heads)
py manifest-put "$manifest" mariadb.alembic_version_table "$ALEMBIC_VERSION_TABLE" str
py manifest-put "$manifest" mariadb.alembic_heads "$heads" json
py manifest-put "$manifest" mariadb.row_counts_source "INSERT statements in the dump (one per row)" str
[[ "$heads" != "[]" ]] || log "WARNING: no row in $ALEMBIC_VERSION_TABLE: the database was never migrated"
log "MariaDB: $(printf '%s' "$summary" | python3 -c 'import json, sys; t = json.load(sys.stdin)["tables"]; print("%d tables, %d rows" % (len(t), sum(t.values())))'), alembic $heads"

# ---- Qdrant -----------------------------------------------------------------
py manifest-put "$manifest" qdrant.collections '{}' json
collections=$(qdrant_api GET /collections | py collection-names)
for c in $collections; do
  [[ "$c" =~ $COLLECTION_NAME_RE ]] || die "unexpected collection name: $c"
  attempt=0
  while :; do
    attempt=$((attempt + 1))
    before=$(qdrant_count "$c")
    info=$(qdrant_api POST "/collections/$c/snapshots?wait=true" '')
    name=$(printf '%s' "$info" | py json-get result.name)
    after=$(qdrant_count "$c")
    if [[ "$before" == "$after" ]]; then break; fi
    qdrant_api DELETE "/collections/$c/snapshots/$name?wait=true" >/dev/null
    ((attempt < 3)) || die "collection $c kept changing during the snapshot ($before -> $after points); retry with --stop-writers"
    log "Qdrant: $c changed during the snapshot ($before -> $after), retrying"
  done
  [[ "$name" =~ ^[A-Za-z0-9_.:-]+\.snapshot$ ]] || die "unexpected snapshot name for $c"
  dc exec -T "$QDRANT_SERVICE" bash -c "$QDRANT_READ_SNAPSHOT_SCRIPT" read-snapshot "$c" "$name" \
    > "$partial/qdrant/$c.snapshot"
  sha=$(py sha256 "$partial/qdrant/$c.snapshot")
  qdrant_checksum=$(printf '%s' "$info" | py json-get result.checksum 2>/dev/null || true)
  if [[ -n "$qdrant_checksum" && "$qdrant_checksum" != "null" && "$qdrant_checksum" != "$sha" ]]; then
    die "the copied snapshot of $c does not match Qdrant's own checksum"
  fi
  # The copy is ours now; do not let snapshots pile up in Qdrant's volume.
  qdrant_api DELETE "/collections/$c/snapshots/$name?wait=true" >/dev/null
  py manifest-put "$manifest" "qdrant.collections.$c" \
    "{\"file\": \"qdrant/$c.snapshot\", \"points\": $before, \"sha256\": \"$sha\"}" json
  log "Qdrant: $c, $before points"
done

# ---- volumes ----------------------------------------------------------------
py manifest-put "$manifest" volumes '{}' json
for spec in "library-originals:$RAG_ORIGINALS_VOLUME" "lms-sync-reports:$RAG_LMS_REPORTS_VOLUME"; do
  key=${spec%%:*} volume=${spec#*:}
  if ! volume_exists "$volume"; then
    log "WARNING: volume $volume does not exist; recorded as absent"
    py manifest-put "$manifest" "volumes.$key" "{\"volume\": \"$volume\", \"present\": false}" json
    continue
  fi
  volume_tar_to_stdout "$volume" > "$partial/volumes/$key.tar.gz"
  gzip -t "$partial/volumes/$key.tar.gz"
  files=$(py tar-listing "$partial/volumes/$key.tar.gz" "$partial/volumes/$key.sha256")
  py manifest-put "$manifest" "volumes.$key" \
    "{\"volume\": \"$volume\", \"present\": true, \"file\": \"volumes/$key.tar.gz\", \"listing\": \"volumes/$key.sha256\", \"files\": $files}" json
  log "volume $volume: $files files"
done

# ---- seal -------------------------------------------------------------------
if [[ -n "$writers_stopped" ]]; then
  log "starting the writers again: $writers_stopped"
  # shellcheck disable=SC2086
  dc start $writers_stopped
  writers_stopped=""
fi
rm -rf -- "$partial/.work"
py write-sums "$partial" >/dev/null
py verify-sums "$partial" >/dev/null
[[ ! -e "$final" ]] || die "$final appeared during the backup"
mv -- "$partial" "$final"
partial=""
log "backup complete: $final"

prune
printf '%s\n' "$final"
