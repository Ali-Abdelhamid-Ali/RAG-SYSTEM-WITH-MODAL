#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../../.." && pwd)"
scenario="${1:-smoke}"
case "$scenario" in smoke|load|stress|spike|soak|burst|contract|contract-all|capacity-steps|breakpoint|burst-3500|protections|raven-load|mixed-channels|ingestion-under-load|cold-start|chaos|recovery|gateway) ;; *) echo 'Invalid scenario' >&2; exit 2;; esac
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
for key in RATE DURATION VUS COURSE LESSON COURSE_REF CHAPTER_REF MIX FRAPPE_URL GATEWAY_URL FAKE_LATENCY CAPACITY_RATES STEP_SECONDS POLL_TIMEOUT_SECONDS POLL_INTERVAL_SECONDS HTTP_TIMEOUT CHAT_ID CHAT_OWNER CHAT_CHANNEL CHAT_MESSAGE_ID CHAT_SOURCE_MESSAGE_ID OTHER_STUDENT_FILE_ID PROTECTION_QUEUE_FULL PROTECTION_MAX_BODY_BYTES AUTH_FAILURE_ATTEMPTS RAG_K6_ALLOW_REMOTE CHAT_MODEL EMBEDDING_MODEL RERANK_MODEL K6_INSECURE_SKIP_TLS_VERIFY QUESTIONS_OFFSET_RAVEN QUESTIONS_SCENARIO_OFFSETS; do
  if [[ -n "${!key:-}" ]]; then env_args+=(-e "$key=${!key}"); fi
done
if [[ -n "${QUESTIONS_FILE:-}" ]]; then
  [[ -f "$QUESTIONS_FILE" ]] || { echo 'QUESTIONS_FILE not found' >&2; exit 2; }
  questions="$(cd "$(dirname "$QUESTIONS_FILE")" && pwd)/$(basename "$QUESTIONS_FILE")"
  env_args+=(-v "$questions:/questions.jsonl:ro" -e QUESTIONS_FILE=/questions.jsonl)
fi
if [[ -n "${SERVICE_KEYS_FILE:-}" ]]; then
  keys="$(cd "$(dirname "$SERVICE_KEYS_FILE")" && pwd)/$(basename "$SERVICE_KEYS_FILE")"
  python3 - "$keys" <<'PYKEY'
import os, stat, sys
if stat.S_IMODE(os.stat(sys.argv[1]).st_mode) != 0o600:
    sys.exit('SERVICE_KEYS_FILE must have mode 0600')
PYKEY
  env_args+=(-v "$keys:/service-keys:ro" -e SERVICE_KEYS_FILE=/service-keys)
fi
exec docker run --rm --name "rag-load-k6-$$" --network host --user "$(id -u):$(id -g)" -v "$root/tools/load/k6:/suite:ro" -v "$tokens:/tokens:ro" -v "$results:/results" -w /results -e "BASE_URL=$base" -e TOKENS_FILE=/tokens "${env_args[@]}" grafana/k6:0.54.0 run --out json=/results/k6.jsonl "/suite/scenarios/$scenario.js"
