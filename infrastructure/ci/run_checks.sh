#!/usr/bin/env bash
# The whole quality gate, run by the CI runner on our server (owner, 2026-11-24).
#
#   infrastructure/ci/run_checks.sh <checkout-dir>
#
# Builds (or reuses) the CI test image keyed by the requirement files, starts a
# disposable MariaDB on loopback (tmpfs, random password, removed on exit),
# then runs inside the test image, on the host network:
#   make lint-ratchet, make check-workflows, make secret-scan,
#   and the whole suite on MariaDB (0 failed is the bar).
# CPU is capped so the university MariaDB on the same host keeps its share.
set -euo pipefail

CHECKOUT=$(cd "${1:?checkout dir}" && pwd)
CPUS=${RAG_CI_CPUS:-3}
PORT=${RAG_CI_MARIADB_PORT:-3399}
RUN_ID=${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-0}
DB_CONTAINER=rag-ci-mariadb-$RUN_ID

cd "$CHECKOUT"
MARIADB_IMAGE=$(sed -nE 's/^[[:space:]]*image:[[:space:]]*[$][{]RAG_MARIADB_IMAGE:-(mariadb:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@sha256:[0-9a-f]{64})[}][[:space:]]*$/\1/p' infrastructure/production/compose.yml)
[[ "$MARIADB_IMAGE" =~ ^mariadb:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@sha256:[0-9a-f]{64}$ ]] || { echo "no unique digest-pinned production mariadb image" >&2; exit 1; }

key=$( { cat requirements-api.txt requirements-chat.txt requirements-test.txt infrastructure/ci/test.Dockerfile;
         git ls-files -s scr/shared; } | sha256sum | cut -c1-16)
IMAGE=rag-assistant-ci-test:$key
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  # The host firewall gives containers no internet; the build alone uses the host network.
  docker build --network host --file infrastructure/ci/test.Dockerfile --tag "$IMAGE" .
fi

PASSWORD=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)

cleanup() { docker rm -f "$DB_CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run --detach --name "$DB_CONTAINER" --cpus 1 --publish "127.0.0.1:$PORT:3306" --tmpfs /var/lib/mysql \
  --env "MARIADB_ROOT_PASSWORD=$PASSWORD" "$MARIADB_IMAGE" \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci --skip-character-set-client-handshake >/dev/null

docker run --rm --network host --cpus "$CPUS" \
  --user "$(stat -c %u "$CHECKOUT"):$(stat -c %g "$CHECKOUT")" \
  --volume "$CHECKOUT:/work" --workdir /work \
  --env "MARIADB_ROOT_PASSWORD=$PASSWORD" --env HOME=/tmp \
  "$IMAGE" bash -euo pipefail -c "
    git config --global --add safe.directory /work
    make PY=python lint-ratchet
    make PY=python check-workflows
    make PY=python secret-scan
    python tools/dev/provision_non_rag_mariadb.py up --no-container --port $PORT
    export NON_RAG_MARIADB_CONFIG=/work/test/.non_rag_mariadb.json NON_RAG_MARIADB_CONFIRM=synthetic-only NON_RAG_MARIADB_REQUIRED=1
    python -m pytest -q -p no:cacheprovider
    python tools/dev/provision_non_rag_mariadb.py down
  "
