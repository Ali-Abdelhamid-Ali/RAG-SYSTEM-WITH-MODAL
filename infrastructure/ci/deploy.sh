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

ROOT=/opt/rag-assistant
STATE=$ROOT/ci/state
TOKENIZER=${RAG_SEMANTIC_TOKENIZER:-$ROOT/public/bge-m3-tokenizer-5617a9f6.json}
mkdir -p "$STATE"
exec 9>"$STATE/lock"; flock -n 9 || { echo "deploy: another deploy is running" >&2; exit 3; }
valid_gpu() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }
if [[ "${1:-}" == --begin-gpu ]]; then
  live_gpu=$(cat "$STATE/live-gpu" 2>/dev/null || true)
  valid_gpu "$live_gpu" || { echo "deploy: initialize state/live-gpu with verified GPU commit" >&2; exit 2; }
  [[ ! -e "$STATE/gpu-transition" ]] || { echo "deploy: GPU transition requires operator reconciliation" >&2; exit 5; }
  current_release=$(basename "$(readlink -f "$ROOT/current")")
  [[ "$current_release" =~ ^[0-9a-f]{40}$ ]] || { echo "deploy: invalid live release identity" >&2; exit 2; }
  mkdir -p "$STATE/gpu-releases"
  recorded=$(cat "$STATE/gpu-releases/$current_release" 2>/dev/null || true)
  [[ -z "$recorded" || "$recorded" == "$live_gpu" ]] || { echo "deploy: live GPU differs from release record" >&2; exit 5; }
  printf '%s\n' "$live_gpu" > "$STATE/gpu-releases/$current_release"
  printf '%s\n' "$live_gpu" > "$STATE/previous-gpu"
  printf '%s\n' "$live_gpu" > "$STATE/gpu-transition"
  exit 0
fi
if [[ "${1:-}" == --finish-gpu ]]; then
  gpu=${2:-}
  valid_gpu "$gpu" && [[ -f "$STATE/gpu-transition" ]] || { echo "deploy: invalid GPU transition" >&2; exit 2; }
  printf '%s\n' "$gpu" > "$STATE/live-gpu"
  rm -f -- "$STATE/gpu-transition"
  exit 0
fi
BUNDLE=$(cd "${1:?bundle dir}" && pwd)
SUMS=${2:?sha256 of SHA256SUMS}
gpu=${3:?GPU revision}
[[ "$SUMS" =~ ^[0-9a-f]{64}$ ]] || { echo "deploy: bad checksum" >&2; exit 2; }
valid_gpu "$gpu" && [[ ! -e "$STATE/gpu-transition" && "$(cat "$STATE/live-gpu" 2>/dev/null || true)" == "$gpu" ]] || {
  echo "deploy: GPU revision is unknown or does not match recorded live GPU" >&2; exit 5;
}
name=$(basename "$BUNDLE")
[[ "$name" =~ ^release-[0-9a-f]{40}$ ]] || { echo "deploy: unexpected bundle name $name" >&2; exit 2; }
commit=${name#release-}
if [[ -e "$STATE/schema-transition" || "$(cat "$STATE/deploy-phase" 2>/dev/null || true)" == schema-recovery-required ]]; then
  echo "deploy: schema recovery required; operator must restore and clear deploy-phase" >&2
  exit 5
fi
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
phase=prepared
schema_changed=false
set_phase() { phase=$1; printf '%s\n' "$phase" > "$STATE/deploy-phase"; }
start_services() {
  source "$ROOT/ops/dc.sh"
  dc up -d --no-deps auth-replay redis qdrant mariadb-rag || return
  dc up -d --no-deps gateway api raven-inbox library-worker || return
  dc up -d --no-deps dispatcher || return
}
# Compose emits either newline-delimited JSON objects or a JSON array.
services_healthy() {
  dc ps --all --format json | python3 -c '
import json, sys
required = {"auth-replay", "redis", "qdrant", "mariadb-rag", "gateway", "api", "raven-inbox", "library-worker", "dispatcher"}
try:
    raw = sys.stdin.read().strip()
    if raw.startswith("["):
        rows = json.loads(raw)
    else:
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    found = {}
    for row in rows:
        name = row.get("Service")
        if name in required:
            if name in found:
                sys.exit(1)
            found[name] = row
    if set(found) != required or any(row.get("State") != "running" or row.get("Health") != "healthy" for row in found.values()):
        sys.exit(1)
except (ValueError, TypeError, AttributeError):
    sys.exit(1)
'
}
wait_services_healthy() {
  for _ in $(seq 1 30); do
    if services_healthy; then return 0; fi
    sleep 10
  done
  dc ps --all --format '{{.Service}} {{.Status}}' || true
  return 1
}
recover() {
  status=$?
  trap - EXIT
  if ((status != 0)); then
    echo "deploy: failed during $phase" >&2
    if [[ "$(cat "$STATE/previous-gpu" 2>/dev/null || true)" != "$gpu" ]]; then
      dc stop $writers || true
      echo "deploy: restore previous GPU revision $(cat "$STATE/previous-gpu" 2>/dev/null || true) before restarting the previous release" >&2
      set_phase gpu-recovery-required
    elif $schema_changed && [[ "$phase" != prepared && "$phase" != stopping && "$phase" != backup ]]; then
      # A failed migration can be partially applied even when Alembic's head
      # did not advance. Never restart writers against an uncertain schema.
      dc stop $writers || true
      echo "deploy: schema may have changed; keep writers stopped and restore the labelled backup" >&2
      set_phase schema-recovery-required
    else
      if [[ "$(readlink -f "$ROOT/current")" != "$previous" ]]; then
        bash "$previous/tools/production/install_release.sh" "$previous" --activate --semantic-tokenizer "$TOKENIZER" || {
          echo "deploy: failed to reactivate previous release" >&2; exit "$status";
        }
      fi
      if start_services && wait_services_healthy; then
        set_phase recovered
      else
        echo "deploy: previous services failed health checks; manual recovery required" >&2
        set_phase recovery-failed
      fi
    fi
  fi
  exit "$status"
}
writers=$(source "$ROOT/current/tools/production/backup-lib.sh"; printf '%s' "$WRITER_SERVICES")
if [ "$previous" = "$R" ]; then
  # A prior activation may have died before all services were healthy.
  set_phase resuming
  trap recover EXIT
else
  echo "$previous" > "$STATE/previous-release"
  new_head=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["alembic_head"])' "$R/release-manifest.json")
  old_head=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["alembic_head"])' "$previous/release-manifest.json")
  [ "$new_head" = "$old_head" ] || schema_changed=true
  trap recover EXIT
  set_phase stopping
  # Intentional word splitting: this root-owned inventory contains service names.
  dc stop $writers
  set_phase backup
  sudo -u ragsvc "$ROOT/current/tools/production/backup.sh" --stop-writers --label "pre-${commit:0:7}"
  if $schema_changed; then
    : > "$STATE/schema-transition"
    set_phase migrating
    dcr "$R" --profile migrate run --rm migrate
  fi
  set_phase activating
  bash "$R/tools/production/install_release.sh" "$R" --activate --semantic-tokenizer "$TOKENIZER"
fi
set_phase starting
start_services
if ! wait_services_healthy; then
  echo "deploy: services not healthy" >&2; exit 4
fi
set_phase live
rm -f -- "$STATE/schema-transition"
trap - EXIT
mkdir -p "$STATE/gpu-releases"
printf '%s\n' "$gpu" > "$STATE/gpu-releases/$commit"
echo "$R" > "$STATE/live-release"
echo "deploy: $commit live (previous: $(basename "$previous"))"
