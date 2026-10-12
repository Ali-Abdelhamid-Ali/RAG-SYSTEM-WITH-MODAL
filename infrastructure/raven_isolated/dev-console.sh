#!/usr/bin/env bash
# Start, stop or inspect the local dev signing console (development only).
#
#   infrastructure/raven_isolated/dev-console.sh up      # build, copy keyrings, start
#   infrastructure/raven_isolated/dev-console.sh down    # stop and remove the console only
#   infrastructure/raven_isolated/dev-console.sh logs
#   infrastructure/raven_isolated/dev-console.sh status
#
# It layers dev-console.compose.yml on exactly the files api-start.sh selects,
# and starts the console services with --no-deps: it never starts, rebuilds or
# recreates the API, the gateway, the workers or anything that reaches a model.
# It prints no key, no runtime-file value and no request.
set -Eeuo pipefail
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
action=${1:-up}
case "$action" in
  up|down|logs|status) ;;
  *)
    echo "usage: dev-console.sh [up|down|logs|status]" >&2
    exit 64
    ;;
esac
if [ ! -f "$here/.auth.runtime.env" ]; then
  echo "raven-dev-console: the isolated API must run in signed mode (.auth.runtime.env is missing)" >&2
  exit 64
fi
for name in bridge-outbound bridge-library bridge-admin; do
  if [ ! -f "$here/.service-auth/$name.json" ]; then
    echo "raven-dev-console: a bridge keyring is missing; run python3 infrastructure/raven_isolated/prepare_service_auth_keyrings.py" >&2
    exit 64
  fi
done

compose() {
  "$here/api-start.sh" -f "$here/dev-console.compose.yml" --profile dev-console "$@"
}

services=(raven-dev-console raven-dev-console-ingress)
case "$action" in
  up)
    compose build raven-dev-console
    compose run --rm --no-deps raven-dev-console-init
    compose up -d --no-deps --force-recreate "${services[@]}"
    echo "raven-dev-console: open http://127.0.0.1:18090/docs"
    ;;
  down)
    compose rm --stop --force "${services[@]}"
    ;;
  logs)
    compose logs --tail 200 "${services[@]}"
    ;;
  status)
    compose ps "${services[@]}"
    ;;
esac
