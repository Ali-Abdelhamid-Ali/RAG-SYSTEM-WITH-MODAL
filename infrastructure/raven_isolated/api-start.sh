#!/usr/bin/env bash
# Start only the isolated API/worker overlay.  The synthetic Raven site is a
# pre-existing external network; do not combine this file with the main Compose.
set -Eeuo pipefail
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ ! -f "$here/.api.runtime.env" ]; then
  echo "raven-isolated-api: create mode-0600 .api.runtime.env first" >&2
  exit 64
fi
if [ -f "$here/.auth.runtime.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$here/.auth.runtime.env"
  set +a
  # The cursor secret is created only with the signed-service-auth material.
  # Treat its presence as an activation contract: compose must mount the
  # keyrings and set signed mode, never silently fall back to legacy auth.
  exec docker compose --env-file "$here/.api.runtime.env" \
    -f "$here/api.compose.yml" -f "$here/auth.activate.compose.yml" "$@"
fi
exec docker compose --env-file "$here/.api.runtime.env" -f "$here/api.compose.yml" "$@"
