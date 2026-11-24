#!/usr/bin/env bash
# The production end-to-end check with the GPU (root, via one sudoers rule):
# mobile, images and Raven, as the test student, against the live site.
#
#   e2e.sh <checkout-dir>
#
# It runs tools/dev/assistant_e2e.py from the checkout inside the live app
# image (which has httpx, Pillow and scr/), so the host needs no Python
# packages. The student's credentials file is mounted read-only and never read
# by this script. Exit 0 only when every check passes, or when the only
# failures are named, one per line, in the root-owned known-failures file
# (each with its reason; today: the four-image ask, MedMO-8B-Next's image
# limitation of 2026-11-16).
set -euo pipefail
ROOT=/opt/rag-assistant
CHECKOUT=$(cd "${1:?checkout dir}" && pwd)
CREDENTIALS=${RAG_E2E_CREDENTIALS:-$ROOT/secrets/files/test-student.credentials}
SITE=${RAG_E2E_SITE:-https://motc.albasarcamp.org}
COURSE=${RAG_E2E_COURSE:-assistant-canary}
BOT=${RAG_E2E_BOT:-assistant-bot@motc.albasarcamp.org}
KNOWN=${RAG_E2E_KNOWN_FAILURES:-$ROOT/ci/e2e-known-failures}
[ -r "$CREDENTIALS" ] || { echo "e2e: no credentials file" >&2; exit 2; }
image=$(grep -E '^RAG_APP_IMAGE=' "$(readlink -f "$ROOT/current")/infrastructure/production/release.env" | cut -d= -f2-)
[ -n "$image" ] || { echo "e2e: no app image in release.env" >&2; exit 2; }

out=$(mktemp)
set +e
docker run --rm --network host --user 0 \
  --volume "$CHECKOUT/tools/dev:/app/tools/dev:ro" \
  --volume "$CREDENTIALS:/run/e2e/credentials:ro" \
  --workdir /app --entrypoint python "$image" \
  tools/dev/assistant_e2e.py --site "$SITE" --api "$SITE/assistant-api" \
  --credentials /run/e2e/credentials --course "$COURSE" --images --raven --bot "$BOT" | tee "$out"
code=${PIPESTATUS[0]}
set -e
[ "$code" = "0" ] && exit 0
grep -q '^RESULT:' "$out" || { echo "e2e: the run did not finish" >&2; exit 1; }
unexpected=0
while IFS= read -r line; do
  name=$(printf '%s\n' "$line" | sed -E 's/^FAIL  //; s/  .*$//')
  if [ -r "$KNOWN" ] && grep -vE '^\s*(#|$)' "$KNOWN" | grep -qxF "$name"; then
    echo "e2e: known failure: $name"
  else
    echo "e2e: UNEXPECTED failure: $name" >&2; unexpected=1
  fi
done < <(grep '^FAIL  ' "$out")
exit $unexpected
