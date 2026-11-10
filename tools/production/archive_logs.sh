#!/usr/bin/env bash
# Archive the stack's container logs to disk (2026-11-10; RUNBOOK.md §13).
#
#   tools/production/archive_logs.sh [--since DURATION] [--keep-days N] [--min-free-gib GIB]
#
# Docker's json-file driver keeps a container's log only while that container
# exists (50m x 5): every recreate (a deploy, a scale change, closing the load
# window) deleted the history, and the 2026-11-10 server burst lost its
# dispatcher logs that way.  This writes `dc logs --since DURATION` of every
# service, gzip-compressed, to RAG_LOG_DIR/<UTC timestamp>.log.gz (0600), then
# deletes archives older than --keep-days.  The hourly timer
# (infrastructure/production/systemd/rag-log-archive.timer) runs it with a
# window a little longer than its period, and the deploy steps run it before
# any recreate, so no line is lost; `tools.ops.request_timeline` and
# `tools.ops.log_report` read the archives (`zcat ... | dc exec -T api ...`).
#
# The disk is shared with the university's MariaDB: nothing is written when
# free space is under --min-free-gib (default 50, the same floor the mobile
# image store keeps).  Only *.log.gz files in RAG_LOG_DIR are ever deleted.
# Exit status: 0 done, 1 failed or refused, 2 usage.
#
# Settings (environment; defaults are production): RAG_ROOT, RAG_LOG_DIR and
# the compose settings of backup-lib.sh.
set -Eeuo pipefail
umask 077
# shellcheck source=tools/production/backup-lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/backup-lib.sh"
usage() { sed -n '4p' "${BASH_SOURCE[0]}" | sed 's/^# *//' >&2; exit 2; }

since=70m
keep_days=30
min_free_gib=50
while (($#)); do
  case "$1" in
    --since) (($# >= 2)) || usage; since=$2; shift 2 ;;
    --keep-days) (($# >= 2)) || usage; keep_days=$2; shift 2 ;;
    --min-free-gib) (($# >= 2)) || usage; min_free_gib=$2; shift 2 ;;
    *) usage ;;
  esac
done
[[ "$since" =~ ^[0-9]{1,4}[smh]$ ]] || { echo "--since takes a duration like 70m or 2h" >&2; exit 2; }
[[ "$keep_days" =~ ^[0-9]{1,3}$ ]] && ((keep_days >= 1)) || { echo "--keep-days takes 1..999" >&2; exit 2; }
[[ "$min_free_gib" =~ ^[0-9]{1,5}$ ]] || { echo "--min-free-gib takes a whole number" >&2; exit 2; }

# docker compose reads its working directory; `sudo -u ragsvc` from root's
# home left it unreadable ("stat .: permission denied", 2026-11-10).
cd "$RAG_ROOT"
log_dir=${RAG_LOG_DIR:-$RAG_ROOT/logs}
mkdir -p "$log_dir"
chmod 700 "$log_dir"

free_gib=$(df -P -BG "$log_dir" | awk 'NR==2 {gsub("G", "", $4); print $4}')
if ! [[ "$free_gib" =~ ^[0-9]+$ ]] || ((free_gib < min_free_gib)); then
  echo "archive_logs: refused, ${free_gib:-unknown} GiB free is under the ${min_free_gib} GiB floor" >&2
  exit 1
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$log_dir/$stamp.log.gz"
partial="$target.partial"
trap 'rm -f "$partial"' ERR
dc logs --no-color --timestamps --since "$since" | gzip -6 > "$partial"
mv "$partial" "$target"
trap - ERR
chmod 600 "$target"

# Retention: our archives only, by name and age.
find "$log_dir" -maxdepth 1 -type f -name '*.log.gz' -mtime +"$keep_days" -delete
echo "$target"
