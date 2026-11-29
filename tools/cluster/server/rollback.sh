#!/usr/bin/env bash
# No Compose mutation and no blind firewall restore. Owner executes during the agreed window.
set -euo pipefail
umask 077
[[ "${OWNER_APPROVED_SERVER_SHADOW:-}" == YES ]] || { echo 'SERVER ROLLBACK: FAIL (owner authorization required)' >&2; exit 1; }
: "${PREFLIGHT_RECEIPT:?baseline required}"
: "${E2E_COMMAND:?absolute executable emitting JSON with passed=39 failed=0 total=39}"
[[ $(id -u) == 0 && -x "$E2E_COMMAND" ]] || exit 1
systemctl disable --now rag-k3s-tailnet-api.service >/dev/null 2>&1 || true
if [[ -x /usr/local/bin/k3s-uninstall.sh ]]; then
    /usr/local/bin/k3s-uninstall.sh >/dev/null 2>&1
fi
rm -f /etc/systemd/system/rag-k3s-tailnet-api.service
systemctl daemon-reload
python3 - "$PREFLIGHT_RECEIPT" "$E2E_COMMAND" <<'PY'
import json,subprocess,sys
baseline=json.load(open(sys.argv[1]))
def call(args):return subprocess.check_output(args,text=True,stderr=subprocess.DEVNULL)
if call(['iptables','-S','DOCKER-USER'])!=baseline['docker_user']:raise SystemExit('DOCKER-USER: FAIL; human firewall review required')
if call(['systemctl','is-active','rag-firewall.service']).strip()!='active':raise SystemExit('rag-firewall: FAIL')
for container in baseline['container_ids']:
    state=json.loads(call(['docker','inspect','--format','{{json .State}}',container]))
    if not state['Running'] or state.get('Health',{}).get('Status','healthy')!='healthy':raise SystemExit('COMPOSE HEALTH: FAIL')
result=json.loads(call([sys.argv[2]]))
if (result.get('passed'),result.get('failed'),result.get('total'))!=(39,0,39):raise SystemExit('E2E 39/39: FAIL')
print('DOCKER-USER: PASS\nrag-firewall: PASS\nCOMPOSE HEALTH: PASS\nE2E 39/39: PASS')
PY
echo 'SERVER ROLLBACK: PASS'
