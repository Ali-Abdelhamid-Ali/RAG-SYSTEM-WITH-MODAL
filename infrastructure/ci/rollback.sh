#!/usr/bin/env bash
# Put back the release deploy.sh replaced (root, via one sudoers rule).
# The database is not restored: a release with a migration needs the operator
# and the labelled backup (RUNBOOK §5); this script refuses that case.
set -euo pipefail
ROOT=/opt/rag-assistant
STATE=$ROOT/ci/state
exec 9>"$STATE/lock"; flock -n 9 || { echo "rollback: a deploy is running" >&2; exit 3; }
previous=$(cat "$STATE/previous-release" 2>/dev/null || true)
[ -n "$previous" ] && [ -d "$previous" ] || { echo "rollback: no previous release recorded" >&2; exit 2; }
current=$(readlink -f "$ROOT/current")
[ "$current" != "$previous" ] || { echo "rollback: $previous is already live"; exit 0; }
head() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["alembic_head"])' "$1/release-manifest.json"; }
[ "$(head "$current")" = "$(head "$previous")" ] || { echo "rollback: the schema changed; restore by hand (RUNBOOK §5)" >&2; exit 5; }

source "$ROOT/ops/dc.sh"
cd "$ROOT"
dc stop api dispatcher library-worker
bash "$previous/tools/production/install_release.sh" "$previous" --activate \
  --semantic-tokenizer "${RAG_SEMANTIC_TOKENIZER:-$ROOT/public/bge-m3-tokenizer-5617a9f6.json}"
source "$ROOT/ops/dc.sh"
dc up -d --no-deps auth-replay redis qdrant mariadb-rag
dc up -d --no-deps gateway api raven-inbox library-worker
dc up -d --no-deps dispatcher
echo "$previous" > "$STATE/live-release"
echo "rollback: $(basename "$previous") is live again (was $(basename "$current"))"
