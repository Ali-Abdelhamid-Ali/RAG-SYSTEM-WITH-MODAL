#!/usr/bin/env bash
# Start only the loopback-only, synthetic Raven/Frappe environment.
set -Eeuo pipefail
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(CDPATH= cd -- "$here/../.." && pwd)
min_kib=$((3 * 1024 * 1024))
free_kib=$(df -Pk "$root" | awk 'NR == 2 { print $4 }')
if [ "${free_kib:-0}" -lt "$min_kib" ]; then
  echo "raven-isolated: refusing to start; fewer than 3 GiB remain on the host" >&2
  exit 70
fi
if [ ! -f "$here/.runtime.env" ]; then
  echo "raven-isolated: create a mode-0600 .runtime.env with the two isolated passwords" >&2
  exit 64
fi
exec docker compose --env-file "$here/.runtime.env" -f "$here/compose.yml" "$@"
