#!/usr/bin/env bash
# Drop and re-create the library's Qdrant collections (release 2026-11-08, D2;
# RUNBOOK.md §5.5).  Used once, for the full re-index of release 2026-11-08.
#
#   tools/production/qdrant_rebuild.sh --backup BACKUP_DIR [--yes]
#
# Without --yes nothing is contacted: the backup is verified and the plan is
# printed.  With --yes, in this order, and nothing is deleted before step 3:
#   1. The backup (made by backup.sh just before): SHA256SUMS intact, the
#      manifest's format known, and the manifest names all four collections.
#   2. The target: qdrant running, every writer (api, dispatcher, raven-inbox,
#      library-worker) stopped, and the exact point count of every collection
#      that still exists equals the manifest's (a collection already gone is
#      accepted, so an interrupted run can be repeated).
#   3. DELETE /collections/<c> for every collection that exists.
#   4. dc --profile init run --rm qdrant-init (creates the two hybrid
#      collections and their payload indexes; it has no delete path).
#   5. Verify: both hybrid collections exist with 0 points, and neither dense
#      collection exists.
#
# Settings (environment; defaults are production), as in backup.sh.  Exit
# status: 0 done (or planned), 1 failed, 2 usage.  To undo:
#   tools/production/restore.sh --only qdrant --replace-collections BACKUP_DIR
set -Eeuo pipefail
umask 077

# shellcheck source=tools/production/backup-lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/backup-lib.sh"

readonly HYBRID_COLLECTIONS="university_materials_hybrid_v1 student_materials_hybrid_v1"
# dense-v1, removed in release track D1: dropped here and never re-created.
readonly DENSE_COLLECTIONS="university_materials student_materials"
readonly REBUILD_COLLECTIONS="$HYBRID_COLLECTIONS $DENSE_COLLECTIONS"
readonly QDRANT_INIT_SERVICE="qdrant-init"

usage() { sed -n '5p' "${BASH_SOURCE[0]}" | sed 's/^# *//' >&2; exit 2; }

backup=""
confirmed=false
while (($#)); do
  case "$1" in
    --backup) (($# >= 2)) || usage; backup=$2; shift 2 ;;
    --yes) confirmed=true; shift ;;
    -h|--help) usage ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage ;;
  esac
done
[[ -n "$backup" ]] || usage

# ---- 1. the backup (local, read-only) ----------------------------------------
require_commands python3
[[ -d "$backup" && ! -L "$backup" ]] || die "$backup is not a backup directory"
backup=$(cd "$backup" && pwd -P)
[[ "${backup##*/}" =~ $BACKUP_NAME_RE ]] || die "$backup is not a complete backup (name must be <YYYYmmddTHHMMSSZ>)"
manifest="$backup/manifest.json"
log "checking SHA256SUMS of $backup"
py verify-sums "$backup" >/dev/null
py check-manifest "$manifest" "$BACKUP_FORMAT" "$COLLECTION_NAME_RE"
listed=$(py manifest-keys "$manifest" qdrant.collections)
for c in $REBUILD_COLLECTIONS; do
  grep -qx -- "$c" <<<"$listed" || die "the backup's manifest has no collection $c; take a fresh backup first"
done
log "the backup is intact and names all four collections"

if ! $confirmed; then
  printf 'Plan (nothing was contacted; add --yes to run it):\n'
  printf '  1. require qdrant running and %s stopped\n' "$WRITER_SERVICES"
  for c in $REBUILD_COLLECTIONS; do
    printf '  2. require the point count of %s to equal the backup (%s)\n' \
      "$c" "$(py manifest-get "$manifest" "qdrant.collections.$c.points")"
  done
  for c in $REBUILD_COLLECTIONS; do printf '  3. DELETE /collections/%s\n' "$c"; done
  printf '  4. dc --profile init run --rm %s\n' "$QDRANT_INIT_SERVICE"
  printf '  5. require %s with 0 points, and no %s\n' "$HYBRID_COLLECTIONS" "$DENSE_COLLECTIONS"
  printf 'Undo: tools/production/restore.sh --only qdrant --replace-collections %s\n' "$backup"
  exit 0
fi

# ---- 2. the target ---------------------------------------------------------------
require_commands docker
work=$(mktemp -d "${TMPDIR:-/tmp}/rag-qdrant-rebuild.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' HUP INT TERM
QDRANT_RAW="$work/qdrant-response"
require_running "$QDRANT_SERVICE"
writers=$(running_writers)
[[ -z "$writers" ]] || die "stop the writers first (dc stop $writers); nothing was deleted"

existing=$(qdrant_api GET /collections | py collection-names)
for c in $REBUILD_COLLECTIONS; do
  if ! grep -qx -- "$c" <<<"$existing"; then
    log "$c does not exist (already dropped)"
    continue
  fi
  expected=$(py manifest-get "$manifest" "qdrant.collections.$c.points")
  actual=$(qdrant_count "$c")
  [[ "$actual" == "$expected" ]] \
    || die "$c holds $actual points but the backup has $expected; take a fresh backup first (nothing was deleted)"
done
log "every existing collection matches the backup"

# ---- 3. drop ---------------------------------------------------------------------
for c in $REBUILD_COLLECTIONS; do
  grep -qx -- "$c" <<<"$existing" || continue
  qdrant_api DELETE "/collections/$c" >/dev/null
  log "deleted $c"
done

# ---- 4. re-create the hybrid collections ---------------------------------------
dc --profile init run --rm "$QDRANT_INIT_SERVICE" >&2 || die "$QDRANT_INIT_SERVICE failed; undo with restore.sh (see the header)"

# ---- 5. verify -------------------------------------------------------------------
after=$(qdrant_api GET /collections | py collection-names)
for c in $HYBRID_COLLECTIONS; do
  grep -qx -- "$c" <<<"$after" || die "$c was not re-created"
  points=$(qdrant_count "$c")
  [[ "$points" == 0 ]] || die "$c holds $points points after the rebuild"
done
for c in $DENSE_COLLECTIONS; do
  ! grep -qx -- "$c" <<<"$after" || die "$c still exists after the rebuild"
done
log "rebuilt: $HYBRID_COLLECTIONS empty; $DENSE_COLLECTIONS gone"
printf 'qdrant rebuilt from backup %s\n' "$backup"
