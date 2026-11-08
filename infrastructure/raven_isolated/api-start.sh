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
  if [ -f "$here/.library.runtime.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$here/.library.runtime.env"
    set +a
    # The query policy is chosen here, once, and never by which private files
    # happen to exist.  Hybrid is the only policy (release track D1 removed the
    # dense opt-in) and its overlay is loaded LAST with literal values, so
    # nothing sourced above can change it.
    case "${RAVEN_ISOLATED_QUERY_POLICY:-hybrid}" in
      hybrid)
        exec docker compose --env-file "$here/.api.runtime.env" \
          -f "$here/api.compose.yml" -f "$here/auth.activate.compose.yml" \
          -f "$here/library.activate.compose.yml" -f "$here/library.hybrid.policy.activate.compose.yml" \
          --profile library "$@"
        ;;
      *)
        echo "raven-isolated-api: RAVEN_ISOLATED_QUERY_POLICY must be hybrid" >&2
        exit 64
        ;;
    esac
  fi
  exec docker compose --env-file "$here/.api.runtime.env" \
    -f "$here/api.compose.yml" -f "$here/auth.activate.compose.yml" "$@"
fi
if [ -f "$here/.library.runtime.env" ]; then
  echo "raven-isolated-api: library activation requires signed auth" >&2
  exit 64
fi
exec docker compose --env-file "$here/.api.runtime.env" -f "$here/api.compose.yml" "$@"
