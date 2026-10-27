#!/usr/bin/env bash
set -euo pipefail
umask 077

# Host-only: neither the acceptance container nor the laptop owns this process.
action=${1:-}
run8=${2:-}
if [[ ! "$run8" =~ ^[a-f0-9]{8}$ ]]; then
    echo 'usage: install_deadman.sh {install|uninstall|commands} <run8:8 hex> [env-file]' >&2
    exit 2
fi
run_root="/srv/rag/.tools/ac8p12-$run8"
env_file=${3:-"$run_root/deadman.env"}
state_dir="$run_root/deadman"
heartbeat="$run_root/laptop-heartbeat"
unit="deadman-$run8"
script=$(readlink -f -- "$0")
source_dir=$(dirname -- "$script")
[[ "$env_file" = /* ]] || { echo 'env_file_requires_absolute_path' >&2; exit 2; }

commands() {
    local JUMP='ssh -o BatchMode=yes root@72.60.95.72'
    local remote_script=/srv/rag/tools/modal_ops/install_deadman.sh
    local install_command heartbeat_command uninstall_command inner_command
    printf -v install_command '%q install %q %q' "$remote_script" "$run8" "$env_file"
    printf -v heartbeat_command 'touch -- %q' "$heartbeat"
    printf -v uninstall_command '%q uninstall %q %q' "$remote_script" "$run8" "$env_file"
    printf -v inner_command 'ssh -o BatchMode=yes root@100.84.70.7 %q' "$install_command"
    printf '%s %q\n' "$JUMP" "$inner_command"
    printf -v inner_command 'ssh -o BatchMode=yes root@100.84.70.7 %q' "$heartbeat_command"
    printf 'while :; do %s %q; sleep 30; done\n' "$JUMP" "$inner_command"
    printf -v inner_command 'ssh -o BatchMode=yes root@100.84.70.7 %q' "$uninstall_command"
    printf '%s %q\n' "$JUMP" "$inner_command"
}

if [[ "$action" = commands ]]; then commands; exit 0; fi
[[ $EUID = 0 ]] || { echo 'run_with_sudo_on_db_server' >&2; exit 2; }

case "$action" in
    install)
        [[ -d "$run_root" && -f "$env_file" && ! -L "$env_file" ]] || {
            echo 'run_root_or_private_env_missing' >&2; exit 2;
        }
        [[ $(stat -c %a -- "$env_file") = 600 ]] || { echo 'env_file_requires_0600' >&2; exit 2; }
        if systemctl is-active --quiet "$unit.service"; then
            echo 'deadman_already_active' >&2; exit 2
        fi
        python_bin=''
        acceptance_pythons=()
        while IFS= read -r candidate; do
            acceptance_pythons+=("$candidate")
        done < <(ls -1dt -- /opt/rag-assistant-acceptance-*/.venv/bin/python3 2>/dev/null || true)
        for candidate in "${DEADMAN_PYTHON:-}" "${acceptance_pythons[@]}" /srv/rag/.venv312/bin/python3 /srv/rag/.venv/bin/python3 /srv/rag/venv/bin/python3 /srv/rag/bin/python3 /usr/bin/python3.12 /usr/bin/python3; do
            [[ -x "$candidate" ]] || continue
            if "$candidate" -B -c 'import sys; assert sys.version_info >= (3,12); from modal.client import _Client; from modal._workspace import _Workspace; from modal_proto import api_pb2; assert api_pb2.APP_STATE_STOPPED' >/dev/null 2>&1; then
                python_bin=$candidate; break
            fi
        done
        [[ -n "$python_bin" ]] || { echo 'host_python312_with_modal_required_set_DEADMAN_PYTHON' >&2; exit 2; }
        install -d -m 700 -- "$state_dir"
        install -m 600 -- "$source_dir/deadman_guard.py" "$state_dir/deadman_guard.py"
        # Validate credentials without any RPC, before arming the host service.
        "$python_bin" -B - "$state_dir/deadman_guard.py" "$env_file" <<'PY'
import runpy
import sys
try:
    runpy.run_path(sys.argv[1])["load_credentials"](sys.argv[2], "main")
except Exception:
    print("invalid_private_modal_env", file=sys.stderr)
    sys.exit(2)
PY
        touch -- "$heartbeat"
        chmod 600 -- "$heartbeat"
        systemd-run --unit "$unit" --collect \
            -p Type=exec -p Restart=on-failure -p RestartSec=5 -p RestartPreventExitStatus=3 -p StartLimitIntervalSec=0 \
            -p UMask=0077 -p NoNewPrivileges=yes -p PrivateTmp=yes \
            -p ProtectSystem=strict -p ProtectHome=read-only -p "ReadWritePaths=$state_dir" \
            -p Environment=PYTHONDONTWRITEBYTECODE=1 -p StandardOutput=journal -p StandardError=null \
            "$python_bin" -B "$state_dir/deadman_guard.py" \
            --run-root "$run_root" --app-name university-assistant-generation-prod \
            --environment main --workspace bdccoworking --env-file "$env_file" \
            --heartbeat-file "$heartbeat" --heartbeat-max-age 300 \
            --gpu-minutes-cap 120 --usd-cap 29 --tool-timeout 900 --poll 15 --state-dir "$state_dir"
        printf 'host_python=%s\n' "$python_bin"
        commands
        ;;
    uninstall)
        systemctl stop "$unit.service" || {
            if systemctl is-active --quiet "$unit.service"; then exit 3; fi
        }
        if systemctl is-active --quiet "$unit.service"; then exit 3; fi
        if [[ -e "$env_file" || -L "$env_file" ]]; then
            [[ -f "$env_file" && ! -L "$env_file" ]] || { echo 'env_file_requires_regular_file' >&2; exit 2; }
            shred --iterations=3 --zero --remove -- "$env_file"
        fi
        ;;
    *) echo 'unknown_action' >&2; exit 2 ;;
esac
