#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../../.." && pwd)"
scenario="${1:-smoke}"
case "$scenario" in smoke|load|stress|spike|soak|burst|contract) ;; *) echo 'Invalid scenario' >&2; exit 2;; esac
base="${BASE_URL:-http://127.0.0.1:18080}"
python3 - "$base" "${RAG_K6_ALLOW_REMOTE:-0}" <<'PY'
import sys
from urllib.parse import urlsplit
try:
    u = urlsplit(sys.argv[1])
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError()
    _ = u.port
    if u.hostname.lower() not in ('localhost','127.0.0.1') and sys.argv[2] != '1':
        raise ValueError()
except ValueError:
    sys.exit('Invalid or remote BASE_URL (requires RAG_K6_ALLOW_REMOTE=1)')
PY
: "${TOKENS_FILE:?Set TOKENS_FILE to a file containing one token per line}"
[[ -f "$TOKENS_FILE" ]] || { echo 'TOKENS_FILE not found' >&2; exit 2; }
tokens="$(cd "$(dirname "$TOKENS_FILE")" && pwd)/$(basename "$TOKENS_FILE")"
results="${RESULTS_DIR:-$root/tools/load/k6/results/$(date +%F)/$scenario}"
mkdir -p "$results"
results="$(cd "$results" && pwd)"
env_args=()
for key in RATE DURATION VUS COURSE CONTRACT_FILES_WRITE POLL_TIMEOUT_SECONDS HTTP_TIMEOUT K6_INSECURE_SKIP_TLS_VERIFY; do
  if [[ -n "${!key:-}" ]]; then env_args+=(-e "$key=${!key}"); fi
done
exec docker run --rm --network host --user "$(id -u):$(id -g)" -v "$root/tools/load/k6:/suite:ro" -v "$tokens:/tokens:ro" -v "$results:/results" -w /results -e "BASE_URL=$base" -e TOKENS_FILE=/tokens "${env_args[@]}" grafana/k6:0.54.0 run "/suite/scenarios/$scenario.js"
