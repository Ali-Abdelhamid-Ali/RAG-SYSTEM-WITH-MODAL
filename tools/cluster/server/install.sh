#!/usr/bin/env bash
# Prepared only. Run on db-server ONLY after the owner's explicit command.
set -euo pipefail
umask 077
: "${OWNER_APPROVED_SERVER_SHADOW:?explicit owner authorization required}"
[[ "$OWNER_APPROVED_SERVER_SHADOW" == YES ]] || exit 1
: "${PREFLIGHT_RECEIPT:?fresh server preflight required}"
: "${BACKUP_RECEIPT:?fresh verified university/Compose backup receipt required}"
: "${MAINTENANCE_ACK:?record owner window and Ibrahim notification}"
: "${K3S_BINARY:?coordinator downloads reviewed v1.33.6+k3s1 binary}"
: "${K3S_SHA256:?reviewed binary checksum required}"
: "${K3S_INSTALLER:?reviewed official install.sh saved locally}"
: "${INSTALLER_SHA256:?reviewed installer checksum required}"
: "${CLUSTER_VERSIONS_VERIFIED:?review versions.lock.md first}"
[[ "$CLUSTER_VERSIONS_VERIFIED" == yes ]] || exit 1
[[ $(id -u) == 0 ]] || { echo 'SERVER INSTALL: FAIL (root required)' >&2; exit 1; }
[[ ! -e /etc/rancher/k3s/config.yaml && ! -e /usr/local/bin/k3s && ! -e /etc/systemd/system/k3s.service ]] || { echo 'SERVER INSTALL: FAIL (existing installation; refusing adoption)' >&2; exit 1; }
python3 - "$K3S_BINARY" "$K3S_SHA256" "$K3S_INSTALLER" "$INSTALLER_SHA256" "$PREFLIGHT_RECEIPT" "$BACKUP_RECEIPT" <<'PY'
import hashlib, pathlib, sys, time
for name, expected in [(sys.argv[1],sys.argv[2]),(sys.argv[3],sys.argv[4])]:
    if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest()!=expected:raise SystemExit('checksum gate failed')
for name in sys.argv[5:]:
    path=pathlib.Path(name)
    if not path.is_file() or time.time()-path.stat().st_mtime>3600:raise SystemExit('fresh (<1h) preflight/backup receipts required')
PY
# Compare the fresh resource/firewall/Compose state with the preflight baseline.
python3 - "$PREFLIGHT_RECEIPT" "$(dirname "$0")" <<'PY'
import json,sys
sys.path.insert(0,sys.argv[2])
from preflight import snapshot
baseline=json.load(open(sys.argv[1]));current=snapshot(baseline['compose_project'])
for key in ['docker_user','container_ids','tailnet_ip','firewall_active']:
    if current[key]!=baseline[key]:raise SystemExit('host changed since preflight')
PY
TAILNET_IP=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tailnet_ip"])' "$PREFLIGHT_RECEIPT")
"$K3S_BINARY" --version | head -1 | grep -F 'v1.33.6+k3s1' >/dev/null
install -m 0755 "$K3S_BINARY" /usr/local/bin/k3s
mkdir -p /etc/rancher/k3s
cat > /etc/rancher/k3s/config.yaml <<EOF
bind-address: 127.0.0.1
advertise-address: $TAILNET_IP
node-ip: $TAILNET_IP
flannel-iface: tailscale0
tls-san:
  - 127.0.0.1
  - $TAILNET_IP
disable:
  - traefik
  - servicelb
cluster-cidr: 10.42.0.0/16
service-cidr: 10.43.0.0/16
write-kubeconfig-mode: "0600"
kubelet-arg:
  - system-reserved=cpu=1000m,memory=1Gi,ephemeral-storage=2Gi
  - kube-reserved=cpu=500m,memory=512Mi,ephemeral-storage=1Gi
  - eviction-hard=memory.available<512Mi,nodefs.available<10%
  - pod-max-pids=1024
EOF
# Tailnet socket proxy exposes ONLY the tailnet address; k3s itself stays on loopback.
cat > /etc/systemd/system/rag-k3s-tailnet-api.service <<EOF
[Unit]
Description=RAG shadow API tailnet-only socket
After=k3s.service tailscaled.service
Requires=k3s.service tailscaled.service
[Service]
ExecStart=/usr/bin/socat TCP4-LISTEN:6443,bind=$TAILNET_IP,reuseaddr,fork TCP4:127.0.0.1:6443
User=nobody
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_VERSION='v1.33.6+k3s1' sh "$K3S_INSTALLER" >/dev/null 2>&1
systemctl daemon-reload
systemctl enable --now rag-k3s-tailnet-api.service >/dev/null
k3s kubectl wait --for=condition=Ready nodes --all --timeout=300s >/dev/null
k3s kubectl label nodes --all rag.bdc/local-storage=true --overwrite >/dev/null
systemctl is-active --quiet rag-firewall.service
python3 - "$PREFLIGHT_RECEIPT" <<'PY'
import json,subprocess,sys
before=json.load(open(sys.argv[1]))
after=subprocess.check_output(['iptables','-S','DOCKER-USER'],text=True)
if after!=before['docker_user']:raise SystemExit('DOCKER-USER changed: stop and follow rollback handoff')
PY
echo 'SERVER INSTALL: PASS (shadow only; application not deployed)'
