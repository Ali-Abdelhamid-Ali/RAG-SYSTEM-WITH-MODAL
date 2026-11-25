#!/usr/bin/env bash
# One-time setup of a self-hosted runner on its dedicated host. The OWNER
# runs it as root; the registration token is read from stdin and never stored:
#
#   sudo bash infrastructure/ci/install_runner.sh <ci|prod> <runner-tarball-url> <tarball-sha256> < token.txt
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
#     labels self-hosted,linux,rag-ci or rag-prod.
set -euo pipefail
ROLE=${1:?runner role: ci or prod}
case "$ROLE" in ci|prod) ;; *) echo "invalid runner role" >&2; exit 2;; esac
URL=${2:?runner tarball url}
SHA=${3:?runner tarball sha256}
REPO_URL=https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI
HERE=$(cd "$(dirname "$0")" && pwd)
CI=/opt/rag-assistant/ci
HOME_DIR=/home/ghrunner
read -r TOKEN
[ -n "$TOKEN" ] || { echo "no registration token on stdin" >&2; exit 2; }

id ghrunner >/dev/null 2>&1 || useradd --create-home --shell /bin/bash ghrunner
usermod -aG docker ghrunner

install -d -o root -g root -m 0755 "$CI" "$CI/state"
if [ -e "$CI/runner-role" ] && [ "$(cat "$CI/runner-role")" != "$ROLE" ]; then
  echo "runner role already fixed on this host; use a separate host" >&2; exit 2
fi
if [ "$ROLE" = ci ] && [ -e /etc/sudoers.d/rag-ghrunner ]; then
  echo "production runner privileges exist; use a separate host" >&2; exit 2
fi
printf '%s\n' "$ROLE" > "$CI/runner-role"
chmod 0644 "$CI/runner-role"
if [ "$ROLE" = prod ]; then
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
else
  install -o root -g root -m 0755 "$HERE/runner_guard.sh" "$CI/runner_guard.sh"
  [ -f "$CI/allowed-actors" ] || install -o root -g root -m 0644 "$HERE/allowed-actors.example" "$CI/allowed-actors"
fi
printf '#!/usr/bin/env bash\nexec %s/runner_guard.sh %s\n' "$CI" "$ROLE" > "$CI/runner-hook"
chmod 0755 "$CI/runner-hook"

RUNNER=$HOME_DIR/actions-runner
install -d -o ghrunner -g ghrunner "$RUNNER"
curl -fsSL -o /tmp/actions-runner.tgz "$URL"
echo "$SHA  /tmp/actions-runner.tgz" | sha256sum --check --strict
tar -xzf /tmp/actions-runner.tgz -C "$RUNNER" && rm /tmp/actions-runner.tgz
chown -R ghrunner:ghrunner "$RUNNER"
printf 'ACTIONS_RUNNER_HOOK_JOB_STARTED=%s\n' "$CI/runner-hook" > "$RUNNER/.env"
chown ghrunner:ghrunner "$RUNNER/.env"
sudo -u ghrunner "$RUNNER/config.sh" --unattended --url "$REPO_URL" --token "$TOKEN" \
  --name "rag-$ROLE-$(hostname)" --labels "rag-$ROLE" --work _work --replace
cd "$RUNNER" && ./svc.sh install ghrunner && ./svc.sh start
echo "runner installed. Next: put the allowed GitHub logins in $CI/allowed-actors,"
[ "$ROLE" != prod ] || echo "Configure the Modal profile separately on the production runner."
