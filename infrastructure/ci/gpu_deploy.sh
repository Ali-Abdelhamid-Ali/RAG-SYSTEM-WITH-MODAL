#!/usr/bin/env bash
# Redeploy the Modal GPU app when the GPU code changed (runs as the runner user).
#
#   gpu_deploy.sh <checkout-dir> <live-commit>
#
# Compares the GPU code of the checkout with the commit that is live now. Only
# when it differs does it run prepare2 (the one approved deploy path, CLAUDE.md
# §6) with the tracked profile, from the CI test image (which has modal), with
# the runner user's own Modal login mounted read-only. The account is the
# profile named in /opt/rag-assistant/ci/modal-profile (a name, not a secret).
set -euo pipefail
CHECKOUT=$(cd "${1:?checkout dir}" && pwd)
LIVE=${2:?live GPU commit}
OUTPUT=${GPU_REVISION_FILE:?GPU revision output file}
[[ "$LIVE" =~ ^[0-9a-f]{40}$ ]] || { echo "gpu_deploy: invalid previous GPU commit" >&2; exit 2; }
PROFILE_FILE=${RAG_CI_MODAL_PROFILE_FILE:-/opt/rag-assistant/ci/modal-profile}
DEPLOY_PROFILE=${RAG_CI_GPU_DEPLOY_PROFILE:-burst-3500}
GPU_PATHS=(scr/gpu_modal/query_path_inference scr/gpu_modal/shared scr/gpu_modal/prepare2.py scr/gpu_modal/account_names.py)

cd "$CHECKOUT"
commit=$(git rev-parse HEAD)
[[ "$commit" =~ ^[0-9a-f]{40}$ && "$commit" == "${GITHUB_SHA:-$commit}" ]] || { echo "gpu_deploy: checkout revision mismatch" >&2; exit 2; }
git cat-file -e "$LIVE^{commit}" 2>/dev/null || { echo "gpu_deploy: previous GPU commit absent from checkout" >&2; exit 2; }
if git cat-file -e "$LIVE^{commit}" 2>/dev/null && git diff --quiet "$LIVE" HEAD -- "${GPU_PATHS[@]}"; then
  printf '%s\n' "$LIVE" > "$OUTPUT"
  echo "gpu_deploy: GPU code unchanged since ${LIVE:0:7}; no Modal deploy"
  exit 0
fi
profile=$(tr -d ' \t\r\n' < "$PROFILE_FILE")
[[ "$profile" =~ ^[a-z0-9-]+$ ]] || { echo "gpu_deploy: bad Modal profile name" >&2; exit 2; }
[ -r "$HOME/.modal.toml" ] || { echo "gpu_deploy: the runner user has no Modal login (modal token new)" >&2; exit 2; }
image=$(docker image ls --format '{{.Repository}}:{{.Tag}}' rag-assistant-ci-test | head -1)
[ -n "$image" ] || { echo "gpu_deploy: run the checks first (no CI test image)" >&2; exit 2; }
docker run --rm --volume "$CHECKOUT:/work" --workdir /work \
  --volume "$HOME/.modal.toml:/tmp/.modal.toml:ro" --env HOME=/tmp --env MODAL_PROFILE="$profile" \
  "$image" bash -euo pipefail -c "
    git config --global --add safe.directory /work
    python -m scr.gpu_modal.prepare2 run --yes --profile $DEPLOY_PROFILE
    python tools/check_modal_runtime_cost.py
  "

printf '%s\n' "$commit" > "$OUTPUT"
