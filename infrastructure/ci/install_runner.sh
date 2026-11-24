#!/usr/bin/env bash
# One-time setup of the self-hosted runner on the production host. The OWNER
# runs it as root; the registration token is read from stdin and never stored:
#
#   sudo bash infrastructure/ci/install_runner.sh <runner-tarball-url> <tarball-sha256> < token.txt
#
# (URL and SHA-256 from GitHub: repo Settings -> Actions -> Runners -> New
#  self-hosted runner -> Linux x64; the token is on the same page.)
#
# What it sets up:
#   * user `ghrunner` (docker group: it builds images and runs the test image);
#   * /opt/rag-assistant/ci/: root-owned copies of deploy.sh, rollback.sh,
#     e2e.sh and runner_guard.sh, the allowlist and the Modal profile name;
#   * sudoers: ghrunner may run exactly those three root scripts;
#   * the runner as a systemd service with the guard as its pre-job hook,
#     labels self-hosted,linux,rag-prod.
set -euo pipefail
URL=${1:?runner tarball url}
SHA=${2:?runner tarball sha256}
REPO_URL=https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI
HERE=$(cd "$(dirname "$0")" && pwd)
CI=/opt/rag-assistant/ci
HOME_DIR=/home/ghrunner
read -r TOKEN
[ -n "$TOKEN" ] || { echo "no registration token on stdin" >&2; exit 2; }

id ghrunner >/dev/null 2>&1 || useradd --create-home --shell /bin/bash ghrunner
usermod -aG docker ghrunner

install -d -o root -g root -m 0755 "$CI" "$CI/state"
for f in deploy.sh rollback.sh e2e.sh runner_guard.sh; do
  install -o root -g root -m 0755 "$HERE/$f" "$CI/$f"
done
[ -f "$CI/allowed-actors" ] || install -o root -g root -m 0644 "$HERE/allowed-actors.example" "$CI/allowed-actors"
[ -f "$CI/e2e-known-failures" ] || install -o root -g root -m 0644 "$HERE/e2e-known-failures.example" "$CI/e2e-known-failures"
[ -f "$CI/modal-profile" ] || install -o root -g root -m 0644 /dev/null "$CI/modal-profile"

cat > /etc/sudoers.d/rag-ghrunner <<EOF
ghrunner ALL=(root) NOPASSWD: $CI/deploy.sh *, $CI/rollback.sh, $CI/e2e.sh *
EOF
chmod 0440 /etc/sudoers.d/rag-ghrunner
visudo -cf /etc/sudoers.d/rag-ghrunner

RUNNER=$HOME_DIR/actions-runner
install -d -o ghrunner -g ghrunner "$RUNNER"
curl -fsSL -o /tmp/actions-runner.tgz "$URL"
echo "$SHA  /tmp/actions-runner.tgz" | sha256sum --check --strict
tar -xzf /tmp/actions-runner.tgz -C "$RUNNER" && rm /tmp/actions-runner.tgz
chown -R ghrunner:ghrunner "$RUNNER"
printf 'ACTIONS_RUNNER_HOOK_JOB_STARTED=%s\n' "$CI/runner_guard.sh" > "$RUNNER/.env"
chown ghrunner:ghrunner "$RUNNER/.env"
sudo -u ghrunner "$RUNNER/config.sh" --unattended --url "$REPO_URL" --token "$TOKEN" \
  --name "rag-prod-$(hostname)" --labels rag-prod --work _work --replace
cd "$RUNNER" && ./svc.sh install ghrunner && ./svc.sh start
echo "runner installed. Next: put the allowed GitHub logins in $CI/allowed-actors,"
echo "the Modal profile name in $CI/modal-profile, and log ghrunner in to Modal (sudo -u ghrunner modal token new)."
