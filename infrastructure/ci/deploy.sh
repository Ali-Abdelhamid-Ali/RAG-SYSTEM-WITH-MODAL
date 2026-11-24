#!/usr/bin/env bash
# Deploy one built release bundle (owner, 2026-11-24: a push to main deploys).
# Runs as root through one sudoers rule; installed root-owned at
# /opt/rag-assistant/ci/deploy.sh by install_runner.sh, never run from a checkout.
#
#   deploy.sh <bundle-dir> <sha256-of-SHA256SUMS>
#
# The RUNBOOK §4 upgrade, the same steps an operator runs by hand:
#   copy + verify + install (no activate) -> stop the writers -> labelled backup
#   -> migrate when the Alembic head differs -> activate -> services -> the
#   dispatcher alone (RCA #17: never with other services). The release it
#   replaced is recorded for rollback.sh.
set -euo pipefail

BUNDLE=$(cd "${1:?bundle dir}" && pwd)
SUMS=${2:?sha256 of SHA256SUMS}
[[ "$SUMS" =~ ^[0-9a-f]{64}$ ]] || { echo "deploy: bad checksum" >&2; exit 2; }
ROOT=/opt/rag-assistant
STATE=$ROOT/ci/state
TOKENIZER=${RAG_SEMANTIC_TOKENIZER:-$ROOT/public/bge-m3-tokenizer-5617a9f6.json}
name=$(basename "$BUNDLE")
[[ "$name" =~ ^release-[0-9a-f]{40}$ ]] || { echo "deploy: unexpected bundle name $name" >&2; exit 2; }
commit=${name#release-}
mkdir -p "$STATE"
exec 9>"$STATE/lock"; flock -n 9 || { echo "deploy: another deploy is running" >&2; exit 3; }

source "$ROOT/ops/dc.sh"
cd "$ROOT"

# 1. Copy into incoming as root, then verify there (the runner cannot touch it after this).
rm -rf "$ROOT/incoming/$name"
cp -a "$BUNDLE" "$ROOT/incoming/$name"
cd "$ROOT/incoming/$name"
printf '%s  SHA256SUMS\n' "$SUMS" | sha256sum --check --strict -
sha256sum --check --strict --quiet SHA256SUMS
R=$ROOT/releases/$commit
if [ ! -d "$R" ]; then
  bash files/tools/production/install_release.sh "$PWD" --expect-sums-sha256 "$SUMS"
fi
cd "$ROOT"

previous=$(readlink -f "$ROOT/current")
if [ "$previous" = "$R" ]; then
  echo "deploy: $commit is already live"; exit 0
fi
echo "$previous" > "$STATE/previous-release"

# 2. Writers down, backup.
dc stop api dispatcher library-worker
sudo -u ragsvc "$ROOT/current/tools/production/backup.sh" --stop-writers --label "pre-${commit:0:7}"

# 3. Migrate only when the head changes.
new_head=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["alembic_head"])' "$R/release-manifest.json")
old_head=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["alembic_head"])' "$previous/release-manifest.json")
if [ "$new_head" != "$old_head" ]; then
  dcr "$R" --profile migrate run --rm migrate
fi

# 4. Activate, then services, then the dispatcher alone.
bash "$R/tools/production/install_release.sh" "$R" --activate --semantic-tokenizer "$TOKENIZER"
source "$ROOT/ops/dc.sh"
dc up -d --no-deps auth-replay redis qdrant mariadb-rag
dc up -d --no-deps gateway api raven-inbox library-worker
dc up -d --no-deps dispatcher
for _ in $(seq 1 30); do
  unhealthy=$(dc ps --format '{{.Service}} {{.Status}}' | grep -vc '(healthy)' || true)
  [ "$unhealthy" = "0" ] && break
  sleep 10
done
dc ps --format '{{.Service}} {{.Status}}'
[ "$unhealthy" = "0" ] || { echo "deploy: services not healthy" >&2; exit 4; }
echo "$R" > "$STATE/live-release"
echo "deploy: $commit live (previous: $(basename "$previous"))"
