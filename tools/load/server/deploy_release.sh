#!/usr/bin/env bash
# Release ${C}: keep-alive windows below the servers (2026-11-29 burst fix).
set -Eeuo pipefail
C=${C:?}
SUMS=${SUMS:?}
BUNDLE=/opt/rag-assistant/incoming/release-$C
R=/opt/rag-assistant/releases/$C
TOKENIZER=/opt/rag-assistant/public/bge-m3-tokenizer-5617a9f6.json
OBS_BACKUP=/opt/rag-assistant/backups/20261129T173150Z
step() { printf '%s STEP %s\n' "$(date -u +%FT%TZ)" "$*"; }
trap 'printf "%s FAILED at line %s: %s\n" "$(date -u +%FT%TZ)" "$LINENO" "$BASH_COMMAND"' ERR
source /opt/rag-assistant/ops/dc.sh

step "0 backup (code-only release, no migration)"
bash /opt/rag-assistant/current/tools/production/backup.sh --label pre-${C:0:7} 2>&1 | tail -3

step "1 verify and install"
cd "$BUNDLE"
printf '%s  SHA256SUMS\n' "$SUMS" | sha256sum --check --strict -
sha256sum --check --strict --quiet SHA256SUMS
test -f files/infrastructure/production/observability/compose.observability.yml
[ -d "$R" ] || bash files/tools/production/install_release.sh "$PWD" --expect-sums-sha256 "$SUMS"

step "2 activate (no migration: the database is already at the release head)"
bash "$R/tools/production/install_release.sh" "$R" --activate --semantic-tokenizer "$TOKENIZER"
readlink /opt/rag-assistant/current

step "3 pull the pinned observability images"
for image in $(grep -hoE '^\s+image: *[a-z0-9./_-]+:[A-Za-z0-9._-]+' "$R/infrastructure/production/observability/compose.observability.yml" | awk '{print $2}' | sort -u); do
  docker pull -q "$image"
done

step "4 observability prepare"
RAG_OBSERVABILITY_BACKUP="$OBS_BACKUP" "$R/tools/production/observability_up.sh" prepare

step "5 observability up (recreates the application services with export on)"
RAG_OBSERVABILITY_BACKUP="$OBS_BACKUP" "$R/tools/production/observability_up.sh" up

step "6 observability check"
"$R/tools/production/observability_up.sh" check

step "7 health"
docker ps --format '{{.Names}} {{.Status}}' | grep rag-assistant | sort
API_IP=$(grep -m1 '^RAG_API_BIND_IP=' /opt/rag-assistant/config/.env.production | cut -d= -f2-)
API_PORT=$(grep -m1 '^RAG_API_PORT=' /opt/rag-assistant/config/.env.production | cut -d= -f2-)
curl -sk -o /dev/null -w 'health/live %{http_code}\n' "https://${API_IP}:${API_PORT}/v1/health/live"
curl -sk -o /dev/null -w 'health/ready %{http_code}\n' "https://${API_IP}:${API_PORT}/v1/health/ready"
step "DONE"
