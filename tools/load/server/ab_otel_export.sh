#!/usr/bin/env bash
# Real load test on production (night, synthetic students only, real GPU), 2026-11-29.
# Every question is distinct and comes from the three courses; each step uses its own slice of the bank.
set -Eeuo pipefail
step() { printf '%s STEP %s\n' "$(date -u +%FT%TZ)" "$*"; }
trap 'printf "%s FAILED at line %s: %s\n" "$(date -u +%FT%TZ)" "$LINENO" "$BASH_COMMAND"; window_off' ERR
source /opt/rag-assistant/ops/dc.sh
OUT=${OUT:-/opt/rag-assistant/load/run-20261129ab2}
PREV="/opt/rag-assistant/load/run-20261129 /opt/rag-assistant/load/run-20261129b /opt/rag-assistant/load/run-20261129c /opt/rag-assistant/load/run-20261129d /opt/rag-assistant/load/run-20261129ab"
ENV=/opt/rag-assistant/config/.env.production
COURSES=geometrical-optics,human-anatomy-and-physiology,microbiology
STEPS="${STEPS:-500 501}"
mkdir -p "$OUT"; chmod 700 "$OUT"
OBS=/opt/rag-assistant/current/tools/production/observability_up.sh
# Recreate a service keeping the observability overlay (RUNBOOK: plain dc would drop its env).
obs_compose() { docker compose --project-name rag-assistant --project-directory /opt/rag-assistant/current/infrastructure/production \
  --env-file "$ENV" --env-file /opt/rag-assistant/current/infrastructure/production/release.env \
  -f /opt/rag-assistant/current/infrastructure/production/compose.yml \
  -f /opt/rag-assistant/current/infrastructure/production/observability/compose.observability.yml "$@"; }

window_off() {
  step "window off: synthetic students refused again"
  sed -i '/^RAG_LOAD_TEST_ACTORS_ENABLED=/d;/^RAG_LOAD_TEST_COURSES=/d' "$ENV" || true
  obs_compose up -d --no-deps dispatcher || true
  docker exec rag-assistant-dispatcher-1 printenv RAVEN_LOAD_TEST_ACTORS_ENABLED || true
}


# Auto-stop (plan F4): a real student's question, or host load above LOAD_MAX, ends the test.
LOAD_MAX=${LOAD_MAX:-14}
real_students() { dc exec -T mariadb-rag sh -ec 'export MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)"; mariadb --user=root -N -e "SELECT COUNT(*) FROM rag_assistant.rag_chat_jobs WHERE accepted_at > UTC_TIMESTAMP() - INTERVAL 2 MINUTE AND owner_user_id NOT LIKE \"%@load-test.invalid\""' 2>/dev/null || echo 0; }
guard() {
  while sleep 10; do
    load=$(cut -d" " -f1 /proc/loadavg); real=$(real_students)
    if awk -v l="$load" -v m="$LOAD_MAX" 'BEGIN{exit !(l>m)}' || [ "${real:-0}" -gt 0 ]; then
      printf '%s GUARD STOP load=%s real_students=%s\n' "$(date -u +%FT%TZ)" "$load" "$real"
      docker ps -q --filter name=rag-assistant-api-run | xargs -r docker kill >/dev/null 2>&1 || true
      window_off; kill -TERM $$ 2>/dev/null; exit 0
    fi
  done
}

step "0 real students in the last 30 minutes (must be few; synthetic rows are *.invalid)"
dc exec -T mariadb-rag sh -ec 'export MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)"; mariadb --user=root -N -e "SELECT COUNT(*) FROM rag_assistant.rag_chat_jobs WHERE accepted_at > UTC_TIMESTAMP() - INTERVAL 30 MINUTE AND owner_user_id NOT LIKE \"%@load-test.invalid\""' || true

step "1 export the three courses' excerpts (read-only) and build the distinct question bank"
dc exec -T api python - --out /tmp/chunks.jsonl < /opt/rag-assistant/incoming/export_chunks_fixed.py
dc exec -T api python -m tools.load.question_bank.build /tmp/chunks.jsonl --out /tmp/questions.jsonl --count 30000 --seed 47 --typo-rate 0.05 --harness /dev/null
dc exec -T api cat /tmp/questions.jsonl > "$OUT/questions.jsonl"
dc exec -T api cat /tmp/chunks.jsonl > "$OUT/chunks.jsonl"
python3 - "$OUT/questions.jsonl" <<'PY'
import json, sys, collections
rows=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]
texts=[r['text'] for r in rows]
print('questions', len(rows), 'distinct', len(set(texts)), 'courses', dict(collections.Counter(r['course'] for r in rows)))
assert len(set(texts)) == len(texts)
PY

step "2 slice the bank per step (no question is reused)"
PREV="$PREV" python3 - "$OUT" $STEPS <<'PY'
import json, sys
out=sys.argv[1]; steps=[int(x) for x in sys.argv[2:]]
import glob, os
used=set()
for f in [f for d in os.environ.get('PREV','').split() for f in glob.glob(d+'/q-*.jsonl')]:
    used.update(json.loads(l)['text'] for l in open(f) if l.strip())
rows=[l for l in open(out+'/questions.jsonl') if l.strip() and json.loads(l)['text'] not in used]
print('excluded', len(used), 'questions used in the earlier run')
start=0
for n in steps:
    assert start+n <= len(rows), 'bank too small'
    sel=[]
    for line in rows[start:start+n]:
        row=json.loads(line); row['lesson']=None  # whole-course asks: the library's lesson ref is not an LMS lesson name
        sel.append(json.dumps(row, ensure_ascii=False)+'\n')
    open(f'{out}/q-{n}.jsonl','w').writelines(sel); start+=n
print('used', start, 'of', len(rows))
PY

APP_UID=$(docker exec rag-assistant-api-1 id -u); APP_GID=$(docker exec rag-assistant-api-1 id -g)
chown -R "$APP_UID:$APP_GID" "$OUT"; echo "load dir owned by app uid $APP_UID"

step "3 window on: synthetic students for the three courses, dispatcher recreated alone"
cp -p "$ENV" "$ENV.bak-loadtest-20261129"
printf 'RAG_LOAD_TEST_ACTORS_ENABLED=true\nRAG_LOAD_TEST_COURSES=%s\n' "$COURSES" >> "$ENV"
obs_compose up -d --no-deps dispatcher
sleep 25
docker exec rag-assistant-dispatcher-1 printenv RAVEN_LOAD_TEST_ACTORS_ENABLED

guard & GUARD_PID=$!
trap 'kill $GUARD_PID 2>/dev/null || true' EXIT
cpu_used() { t=0; for c in $(docker ps -q --filter name=rag-assistant-dispatcher); do id=$(docker inspect -f '{{.Id}}' $c); u=$(awk '/^usage_usec/{print $2}' /sys/fs/cgroup/system.slice/docker-$id.scope/cpu.stat); t=$((t+u)); done; echo $t; }
EXPORT_OFF=/opt/rag-assistant/incoming/ab-export-off.yml
printf 'services:\n  dispatcher:\n    environment:\n      RAG_OTEL_EXPORT: "off"\n' > "$EXPORT_OFF"
burst() { n=$1; label=$2
  step "$label: send $n"
  dcr /opt/rag-assistant/current run --rm --no-deps -T -e QUESTIONS_FILE=/run/load/q-$n.jsonl -e RAVEN_LOAD_TEST_ACTORS_ENABLED=true -e RAVEN_LOAD_TEST_COURSES=$COURSES \
    -v "$OUT:/run/load" -v /opt/rag-assistant/incoming/burst_fixed.py:/app/tools/load/burst.py:ro --entrypoint python api -m tools.load.burst send --count $n --courses $COURSES \
    --label $label --processes 2 --out /run/load/sent-$label.jsonl 2>&1 | grep -E '"sent"'
  c0=$(cpu_used); t0=$(date +%s)
  dcr /opt/rag-assistant/current run --rm --no-deps -T -v "$OUT:/run/load" --entrypoint python api -m tools.load.burst \
    watch --sent /run/load/sent-$label.jsonl --deadline 480 --out /run/load/jobs-$label.jsonl >/dev/null 2>&1
  c1=$(cpu_used); t1=$(date +%s)
  dcr /opt/rag-assistant/current run --rm --no-deps -T -v "$OUT:/run/load" --entrypoint python api -m tools.load.burst \
    report --jobs /run/load/jobs-$label.jsonl --sent $n > "$OUT/report-$label.txt" || true
  delivered=$(python3 -c "import json;print(sum(1 for l in open('$OUT/jobs-$label.jsonl') if json.loads(l)['state']=='delivered'))")
  python3 -c "d=$delivered; c=($c1-$c0)/1e6; w=$t1-$t0; print('$label', 'delivered', d, 'dispatcher_core_seconds', round(c,1), 'per_answer', round(c/max(d,1),3), 'wall_s', w, 'answers_per_s', round(d/max(w,1),2))" | tee -a "$OUT/ab.txt"
  grep -E '"answered_in_time"|_p95_s' "$OUT/report-$label.txt" || true; uptime
}
step "A: export on (as deployed)"; burst 500 a2on
step "B: dispatcher export off"
obs_compose -f "$EXPORT_OFF" up -d --no-deps dispatcher 2>&1 | grep -v orphan | tail -1; sleep 30
docker exec rag-assistant-dispatcher-1 printenv RAG_OTEL_EXPORT
burst 501 a2off
step "restore the deployed dispatcher"
window_off
docker exec rag-assistant-dispatcher-1 printenv RAG_OTEL_EXPORT
cat "$OUT/ab.txt"
step DONE
