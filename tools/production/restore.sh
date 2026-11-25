#!/usr/bin/env bash
# Restore of a backup made by tools/production/backup.sh (M13 P4; RUNBOOK.md §5).
#
#   tools/production/restore.sh [--only mariadb,qdrant,volumes] [--replace-database]
#                               [--replace-collections] BACKUP_DIR
#   tools/production/restore.sh --verify-only BACKUP_DIR
#
# Order, and nothing is written before step 3:
#   1. SHA256SUMS: every listed file matches and no file is unlisted; the
#      manifest's format is known; the dump is complete and its row counts,
#      and each archive's file listing, are re-derived and equal the manifest.
#      --verify-only stops here (needs no Docker).
#   2. The target stack: mariadb-rag and qdrant running, api / dispatcher /
#      library-worker NOT running, our database without tables (unless
#      --replace-database), each collection absent or empty (unless
#      --replace-collections), each volume without a regular file (or already
#      holding exactly the backup's files, by SHA-256: then it is skipped, so
#      an interrupted restore can be resumed).
#   3. Restore MariaDB, then each Qdrant collection, then each volume.
#   4. Verify by content markers, never by size: the row count of every table
#      and the Alembic head equal the manifest, the exact point count of every
#      collection equals the manifest, and the SHA-256 of every restored file
#      equals the listing.
#
# Settings (environment; defaults are production), as in backup.sh.  The
# target is the stack those settings name.  Exit status: 0 restored and
# verified, 1 failed, 2 usage.  A failure after step 3 began prints the exact
# command that resumes the parts not yet restored (RUNBOOK.md §5.0).
set -Eeuo pipefail
umask 077

# shellcheck source=tools/production/backup-lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/backup-lib.sh"

usage() { sed -n '4,6p' "${BASH_SOURCE[0]}" | sed 's/^# *//' >&2; exit 2; }

only="mariadb,qdrant,volumes"
replace_database=false
replace_collections=false
verify_only=false
backup=""
while (($#)); do
  case "$1" in
    --only) (($# >= 2)) || usage; only=$2; shift 2 ;;
    --replace-database) replace_database=true; shift ;;
    --replace-collections) replace_collections=true; shift ;;
    --verify-only) verify_only=true; shift ;;
    -h|--help) usage ;;
    -*) printf 'unknown argument: %s\n' "$1" >&2; usage ;;
    *) [[ -z "$backup" ]] || usage; backup=$1; shift ;;
  esac
done
[[ -n "$backup" ]] || usage
# A non-empty, comma-separated list of known parts; "", "," or "mariadb,"
# would otherwise restore nothing and still report success.
[[ "$only" =~ ^(mariadb|qdrant|volumes)(,(mariadb|qdrant|volumes))*$ ]] \
  || { echo "--only takes a comma-separated list of mariadb, qdrant and volumes" >&2; exit 2; }
want() { [[ ",$only," == *",$1,"* ]]; }

require_commands python3 gzip
[[ -d "$backup" && ! -L "$backup" ]] || die "$backup is not a backup directory"
backup=$(cd "$backup" && pwd -P)
[[ "${backup##*/}" =~ $BACKUP_NAME_RE ]] || die "$backup is not a complete backup (name must be <YYYYmmddTHHMMSSZ>)"
manifest="$backup/manifest.json"
work=$(mktemp -d "${TMPDIR:-/tmp}/rag-restore.XXXXXX")
writing=""        # the part being written, once step 3 has begun
restored=""       # the parts written and verified
on_exit() {
  local status=$? p rest="" flags=""
  rm -rf -- "$work"
  ((status != 0)) && [[ -n "$writing" ]] || return 0
  for p in mariadb qdrant volumes; do
    if want "$p" && [[ ",$restored," != *",$p,"* ]]; then rest+="${rest:+,}$p"; fi
  done
  [[ ",$rest," != *",mariadb,"* ]] || flags+=" --replace-database"
  [[ ",$rest," != *",qdrant,"* ]] || flags+=" --replace-collections"
  printf 'ERROR: the restore stopped while writing %s; restored and verified so far: %s.\n' \
    "$writing" "${restored:-nothing}" >&2
  printf 'To finish, keep the writers stopped and run:\n  %s --only %s%s %s\n' \
    "$0" "$rest" "$flags" "$backup" >&2
  if [[ ",$rest," == *",volumes,"* ]]; then
    printf 'A volume that already holds exactly the backup'"'"'s files is skipped; one holding only some of them\nis refused and must be emptied by hand first (RUNBOOK.md §5.0).\n' >&2
  fi
}
trap on_exit EXIT
trap 'exit 130' HUP INT TERM
QDRANT_RAW="$work/qdrant-response"

# ---- 1. the backup itself ------------------------------------------------------
log "checking SHA256SUMS of $backup"
py verify-sums "$backup" >/dev/null
py check-manifest "$manifest" "$BACKUP_FORMAT" "$COLLECTION_NAME_RE"
gzip -t "$backup/mariadb.sql.gz"
py dump-summary "$backup/mariadb.sql.gz" "$ALEMBIC_VERSION_TABLE" > "$work/summary.json"
python3 - "$manifest" "$work/summary.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))["mariadb"]
s = json.load(open(sys.argv[2], encoding="utf-8"))
if s["tables"] != m["tables"] or s["alembic_heads"] != m["alembic_heads"]:
    sys.exit("ERROR: the dump's own row counts or Alembic head differ from the manifest")
PY
for key in $(py manifest-keys "$manifest" volumes); do
  [[ "$(py manifest-get "$manifest" "volumes.$key.present")" == true ]] || continue
  py tar-listing "$backup/$(py manifest-get "$manifest" "volumes.$key.file")" "$work/$key.sha256" >/dev/null
  py compare-listings "$backup/$(py manifest-get "$manifest" "volumes.$key.listing")" "$work/$key.sha256" >/dev/null
  if [[ "$key" == mobile-images ]]; then
    timestamps=$(py manifest-get "$manifest" "volumes.$key.timestamps" 2>/dev/null || true)
    if [[ -n "$timestamps" ]]; then
      py check-mobile-timestamps "$backup/$timestamps" "$work/$key.sha256"
    fi
  fi
done
for c in $(py manifest-keys "$manifest" qdrant.collections); do
  [[ "$c" =~ $COLLECTION_NAME_RE ]] || die "unexpected collection name in the manifest: $c"
done
log "the backup is intact: checksums, dump and archive listings agree with the manifest"
if $verify_only; then exit 0; fi

# ---- 2. the target -----------------------------------------------------------------
require_commands docker
require_running "$MARIADB_SERVICE" "$QDRANT_SERVICE"
writers=$(running_writers)
[[ -z "$writers" ]] || die "stop the writers first (dc stop $writers); nothing was written"

if want mariadb; then
  tables=$(printf 'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE();\n' | mariadb_query)
  [[ "$tables" =~ ^[0-9]+$ ]] || die "cannot count the tables of the target database"
  if ((tables > 0)) && ! $replace_database; then
    die "the target database has $tables tables; restore into an empty stack, or pass --replace-database; nothing was written"
  fi
fi
if want qdrant; then
  for c in $(py manifest-keys "$manifest" qdrant.collections); do
    status=$(qdrant_status GET "/collections/$c")
    if [[ "$status" == 200 ]]; then
      n=$(qdrant_count "$c")
      if ((n > 0)) && ! $replace_collections; then
        die "collection $c already has $n points; pass --replace-collections; nothing was written"
      fi
    elif [[ "$status" != 404 ]]; then
      die "unexpected HTTP $status for collection $c"
    fi
  done
fi
already_restored=" "
if want volumes; then
  for key in $(py manifest-keys "$manifest" volumes); do
    [[ "$(py manifest-get "$manifest" "volumes.$key.present")" == true ]] || continue
    case "$key" in
      library-originals) volume=$RAG_ORIGINALS_VOLUME ;;
      lms-sync-reports) volume=$RAG_LMS_REPORTS_VOLUME ;;
      mobile-images) volume=$RAG_MOBILE_IMAGES_VOLUME ;;
      *) die "unknown volume key in the manifest: $key" ;;
    esac
    if [[ "$key" == mobile-images ]]; then
      timestamps=$(py manifest-get "$manifest" "volumes.$key.timestamps" 2>/dev/null) || die "mobile image nanosecond expiry metadata missing; cannot restore safely"
    fi
    volume_exists "$volume" || die "volume $volume does not exist; create it with the stack first (RUNBOOK.md §5.0); nothing was written"
    if volume_has_regular_files "$volume"; then
      volume_listing "$volume" > "$work/$key.present"
      if (py compare-listings "$backup/$(py manifest-get "$manifest" "volumes.$key.listing")" "$work/$key.present") >/dev/null 2>&1; then
        if [[ "$key" == mobile-images ]]; then
          mobile_timestamps read "$volume" > "$work/mobile-existing.json"
          python3 -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' "$backup/$timestamps" "$work/mobile-existing.json" || die "mobile image expiry differs; nothing was written"
        fi
        log "volume $volume already holds exactly the backup's files; it will be skipped"
        already_restored+="$key "
      else
        die "volume $volume already holds files; restore only into an empty volume; nothing was written"
      fi
    fi
  done
fi

# ---- 3 + 4. restore, then verify -------------------------------------------------
if want mariadb; then
  writing=mariadb
  if $replace_database && ((tables > 0)); then
    log "MariaDB: dropping and re-creating our database (--replace-database)"
    mariadb_run "$MARIADB_RECREATE_SCRIPT"
  fi
  log "MariaDB: loading the dump"
  gzip -dc "$backup/mariadb.sql.gz" | mariadb_query > /dev/null
  py count-sql "$manifest" | mariadb_query > "$work/counts.tsv"
  printf "SELECT table_name, 0 FROM information_schema.tables WHERE table_schema = DATABASE();\n" \
    | mariadb_query > "$work/tables.tsv"
  # Tables in the database that the manifest does not name count as a mismatch.
  python3 - "$work/counts.tsv" "$work/tables.tsv" <<'PY'
import sys
counted = {l.rsplit("\t", 1)[0] for l in open(sys.argv[1], encoding="utf-8") if l.strip()}
with open(sys.argv[1], "a", encoding="utf-8") as out:
    for line in open(sys.argv[2], encoding="utf-8"):
        name = line.rstrip("\n").rsplit("\t", 1)[0]
        if line.strip() and name not in counted:
            out.write("%s\t-1\n" % name)
PY
  py compare-tables "$manifest" "$work/counts.tsv" > "$work/tables-ok"
  expected_heads=$(py manifest-get "$manifest" mariadb.alembic_heads)
  printf 'SELECT version_num FROM `%s` ORDER BY version_num;\n' "$ALEMBIC_VERSION_TABLE" \
    | mariadb_query > "$work/heads" 2>/dev/null || : > "$work/heads"
  actual_heads=$(python3 -c 'import json, sys; print(json.dumps(sorted(l.strip() for l in open(sys.argv[1]) if l.strip())))' "$work/heads")
  [[ "$actual_heads" == "$expected_heads" ]] || die "Alembic head after restore is $actual_heads, the manifest says $expected_heads"
  log "MariaDB verified: $(cat "$work/tables-ok"), alembic $actual_heads"
  restored+="${restored:+,}mariadb"
fi

if want qdrant; then
  writing=qdrant
  for c in $(py manifest-keys "$manifest" qdrant.collections); do
    file="$backup/$(py manifest-get "$manifest" "qdrant.collections.$c.file")"
    sha=$(py manifest-get "$manifest" "qdrant.collections.$c.sha256")
    points=$(py manifest-get "$manifest" "qdrant.collections.$c.points")
    location=$(dc exec -T "$QDRANT_SERVICE" bash -c "$QDRANT_WRITE_SNAPSHOT_SCRIPT" write-snapshot "$c" < "$file")
    [[ "$location" == /* ]] || die "could not place the snapshot of $c in the qdrant container"
    qdrant_api PUT "/collections/$c/snapshots/recover?wait=true" \
      "{\"location\": \"file://$location\", \"priority\": \"snapshot\", \"checksum\": \"$sha\"}" >/dev/null
    dc exec -T "$QDRANT_SERVICE" bash -c "$QDRANT_REMOVE_RESTORE_SNAPSHOT_SCRIPT" remove-snapshot "$c"
    actual=$(qdrant_count "$c")
    [[ "$actual" == "$points" ]] || die "collection $c has $actual points after restore, the manifest says $points"
    log "Qdrant verified: $c, $actual points"
  done
  restored+="${restored:+,}qdrant"
fi

if want volumes; then
  writing=volumes
  for key in $(py manifest-keys "$manifest" volumes); do
    [[ "$(py manifest-get "$manifest" "volumes.$key.present")" == true ]] || continue
    case "$key" in
      library-originals) volume=$RAG_ORIGINALS_VOLUME ;;
      lms-sync-reports) volume=$RAG_LMS_REPORTS_VOLUME ;;
      mobile-images) volume=$RAG_MOBILE_IMAGES_VOLUME ;;
    esac
    if [[ "$already_restored" == *" $key "* ]]; then
      log "volume $volume skipped: it already held exactly the backup's files"
      continue
    fi
    volume_untar_from_stdin "$volume" < "$backup/$(py manifest-get "$manifest" "volumes.$key.file")"
    volume_listing "$volume" > "$work/$key.actual"
    n=$(py compare-listings "$backup/$(py manifest-get "$manifest" "volumes.$key.listing")" "$work/$key.actual")
    if [[ "$key" == mobile-images ]]; then
      timestamps=$(py manifest-get "$manifest" "volumes.$key.timestamps")
      mobile_timestamps write "$volume" < "$backup/$timestamps"
      mobile_timestamps read "$volume" > "$work/mobile-restored.json"
      python3 -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' "$backup/$timestamps" "$work/mobile-restored.json" || die "mobile image expiry verification failed"
    fi
    log "volume $volume verified: $n files, every SHA-256 equal"
  done
  restored+="${restored:+,}volumes"
fi
writing=""

log "restore complete and verified by content markers: $backup"
