#!/usr/bin/env bash
# Refresh only the isolated copied app. Preserve every prior tree for rollback.
set -Eeuo pipefail
source_root=${1:?source checkout}
runtime_root=${2:?copied app}
installer=${3:?patch installer}
expected_ref=${4:?reviewed commit}
marker=${5:?fingerprint marker}
actual_ref=$(git -C "$source_root" rev-parse HEAD)
[ "$actual_ref" = "$expected_ref" ] || { echo 'Raven base mismatch' >&2; exit 72; }
patch_dir=$(dirname "$installer")/patches
fingerprint=$({ printf '%s\n' "$expected_ref"; cat "$installer"; for file in "$patch_dir"/*.patch; do printf '%s\n' "$(basename "$file")"; cat "$file"; done; } | shasum -a 256 | awk '{print $1}')
if [ -d "$runtime_root" ] && [ "$(cat "$marker" 2>/dev/null || true)" = "$fingerprint" ]; then
  printf '%s\n' "$fingerprint"
  exit 0
fi
parent=$(dirname "$runtime_root")
mkdir -p "$parent"
stage=$(mktemp -d "$parent/.raven-patch-stage.XXXXXX")
trap 'if [ -n "${stage:-}" ] && [ -d "$stage" ]; then rm -rf "$stage"; fi' EXIT
git -C "$source_root" archive "$expected_ref" | tar -C "$stage" -xf -
git -C "$stage" init -q
RAVEN_PATCH_REFERENCE_SOURCE="$source_root" bash "$installer" "$stage"
# Do not replace the app until the entire patch chain has applied successfully.
if [ -d "$runtime_root" ]; then
  backup=$(mktemp -d "$parent/.raven-before-refresh.XXXXXX")
  rmdir "$backup"
  mv "$runtime_root" "$backup"
  mv "$stage" "$runtime_root"
  stage=''
  # Dependencies are generated artifacts. Keep their path stable across refresh.
  while IFS= read -r -d '' dependencies; do
    relative=${dependencies#"$backup/"}
    mkdir -p "$runtime_root/$(dirname "$relative")"
    mv "$dependencies" "$runtime_root/$relative"
  done < <(find "$backup" -type d -name node_modules -prune -print0)
else
  mv "$stage" "$runtime_root"
  stage=''
fi
printf '%s\n' "$fingerprint" > "$marker.tmp"
mv "$marker.tmp" "$marker"
printf '%s\n' "$fingerprint"
