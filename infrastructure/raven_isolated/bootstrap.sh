#!/usr/bin/env bash
# Bootstraps a throwaway local Frappe/Raven v16 site only.  It never reads the
# repository's main .env or connects to any non-compose database.
set -Eeuo pipefail

site=${RAVEN_ISOLATED_SITE:?}
frappe_ref=${RAVEN_ISOLATED_FRAPPE_REF:?}
raven_ref=fac2b927982cd2fb84c032715ebd6e4aafc9ea3f
bench_root=/home/frappe/frappe-bench
source_root=/workspace/raven-source
min_kib=$((3 * 1024 * 1024))

disk_gate() {
  local free_kib
  free_kib=$(df -Pk /home/frappe | awk 'NR == 2 { print $4 }')
  if [ "${free_kib:-0}" -lt "$min_kib" ]; then
    echo "raven-isolated: stopping before ${1}; fewer than 3 GiB remain" >&2
    exit 70
  fi
}

: "${RAVEN_ISOLATED_MARIADB_ROOT_PASSWORD:?}"
: "${RAVEN_ISOLATED_ADMIN_PASSWORD:?}"

# Use completion markers, rather than a directory check, so interrupted
# initialization reruns the idempotent dependency/configuration steps.
if [ ! -f "$bench_root/.isolated-frappe-ready" ]; then
  if [ ! -d "$bench_root/apps/frappe" ]; then
    disk_gate "Frappe checkout"
    bench init --ignore-exist --frappe-branch version-16 --skip-redis-config-generation "$bench_root"
  fi
  cd "$bench_root"
  # `bench init --depth 1` may only have the branch tip. Fetch the immutable
  # reviewed ref explicitly before checkout rather than accidentally using it.
  if ! git -C apps/frappe rev-parse --verify --quiet "${frappe_ref}^{commit}" >/dev/null; then
    git -C apps/frappe fetch --depth 1 upstream "$frappe_ref"
  fi
  git -C apps/frappe checkout --detach "$frappe_ref"
  # `bench init` resolves requirements before checkout; resolve once more
  # against the pinned Frappe tree rather than retain branch-head dependencies.
  bench setup requirements --dev
  printf '%s\n' "$frappe_ref" > .isolated-frappe-ref
  touch .isolated-frappe-ready
fi

cd "$bench_root"
# Keep the bridge interpreter on the current canonical service-auth package on
# every isolated restart. The source mount is read-only; setuptools needs a
# writable copy for its egg-info metadata and must never write into the source.
auth_package_dir=$(mktemp -d /tmp/raven-service-auth.XXXXXX)
trap 'rm -rf "$auth_package_dir"' EXIT
cp -a /workspace/raven-service-auth/. "$auth_package_dir/"
"$bench_root/env/bin/pip" install "$auth_package_dir" >/dev/null
rm -rf "$auth_package_dir"
trap - EXIT
bench set-mariadb-host mariadb
# Frappe v16 reads these as URLs, not bare host:port values.
bench set-config -g redis_cache "redis://redis:6379"
bench set-config -g redis_queue "redis://redis:6379"
bench set-config -g redis_socketio "redis://redis:6379"
# Frappe v16 validates custom queues from common_site_config.workers.
bench set-config -g --parse workers '{"ai_chat":{"timeout":600}}'
sed -i '/redis/d; /watch/d' Procfile

# Keep the isolated app registry well-formed across interrupted bootstrap
# attempts. Frappe itself is always present; Raven is installed below.
if grep -qxF frapperaven sites/apps.txt; then
  sed -i 's/^frapperaven$/frappe/' sites/apps.txt
fi
if ! grep -qxF raven sites/apps.txt; then
  printf '\n' >> sites/apps.txt
  printf 'raven\n' >> sites/apps.txt
fi

if [ ! -f .isolated-raven-source-copied ]; then
  if [ -d apps/raven ] && [ "$(find apps/raven -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "raven-isolated: incomplete Raven copy; refusing to replace it automatically" >&2
    exit 71
  fi
  if [ ! -d apps/raven ]; then
    disk_gate "Raven source copy"
    mkdir -p apps/raven
    actual_raven_ref=$(git -C "$source_root" rev-parse HEAD)
    if [ "$actual_raven_ref" != "$raven_ref" ]; then
      echo "raven-isolated: cached Raven revision is not the reviewed pin" >&2
      exit 72
    fi
    # Archive the immutable commit, not the cache checkout's working tree.
    git -C "$source_root" archive "$raven_ref" | tar -C apps/raven -xf -
  fi
  # Apply reviewed patches only to this copied source. The installer verifies
  # the read-only source checkout before touching the local application tree.
  git -C apps/raven init -q
  git -C apps/raven config user.name raven-isolated
  git -C apps/raven config user.email raven-isolated@localhost
  git -C apps/raven add -A
  git -C apps/raven commit -qm 'Pinned Raven baseline'
  touch .isolated-raven-source-copied
fi

if [ ! -f .isolated-raven-patched ]; then
  RAVEN_PATCH_REFERENCE_SOURCE="$source_root" \
    /workspace/apply_raven_bridge_patch.sh apps/raven
  touch .isolated-raven-patched
fi

if [ ! -f .isolated-raven-ready ]; then
  # A copied local app is not registered by bench automatically.  Register it
  # and install it into the bench virtualenv before `install-app`.
  git -C "$source_root" rev-parse HEAD > .isolated-raven-ref
  "$bench_root/env/bin/pip" install --editable apps/raven
  bench setup requirements --dev
  touch .isolated-raven-ready
fi

if [ ! -f "sites/$site/site_config.json" ]; then
  disk_gate "synthetic site creation"
  bench new-site "$site" --force \
    --mariadb-root-password "$RAVEN_ISOLATED_MARIADB_ROOT_PASSWORD" \
    --admin-password "$RAVEN_ISOLATED_ADMIN_PASSWORD" --no-mariadb-socket
fi
# Site creation and Raven installation are separately retryable. A partially
# created site must not be mistaken for a completed native UI baseline.
if ! bench --site "$site" list-apps | awk '{print $1}' | grep -qxF raven; then
  disk_gate "Raven app installation"
  bench --site "$site" install-app raven
fi
# Keep Frappe-native timestamps and bridge parsing on the same synthetic-site zone.
bench --site "$site" execute frappe.db.set_single_value --kwargs '{"doctype":"System Settings","fieldname":"time_zone","value":"Africa/Khartoum"}' >/dev/null
bench use "$site"

# Signed S2S auth is an explicit activation overlay.  Its bridge key files are
# copied by a root-only initializer into a UID-1000 volume before this script
# runs; this process sees only the four bridge scopes, never API/Gateway keys.
if [ "${RAVEN_ISOLATED_ENABLE_SIGNED_AUTH:-0}" = "1" ]; then
  raven_stream_auth_ttl_seconds=60
  bridge_auth_dir="$bench_root/sites/$site/private/service-auth"
  install -d -m 0700 "$bridge_auth_dir"
  for keyring in bridge-outbound bridge-result bridge-read bridge-stream; do
    if [ ! -r "/workspace/service-auth/$keyring.json" ]; then
      echo "raven-isolated: signed bridge keyring is unavailable" >&2
      exit 76
    fi
    install -m 0600 "/workspace/service-auth/$keyring.json" "$bridge_auth_dir/$keyring.json"
  done
  bench --site "$site" set-config raven_service_auth_mode signed
  bench --site "$site" set-config raven_service_auth_environment isolated
  bench --site "$site" set-config raven_service_auth_api_authority rag-chat-api:8080
  bench --site "$site" set-config raven_service_auth_bridge_authority raven.localhost
  bench --site "$site" set-config raven_service_auth_replay_redis_url redis://raven-service-auth-replay:6379/0
  bench --site "$site" set-config --parse raven_service_auth_allow_insecure_same_host_http True
  bench --site "$site" set-config raven_service_auth_outbound_keyring_file "$bridge_auth_dir/bridge-outbound.json"
  bench --site "$site" set-config raven_service_auth_result_keyring_file "$bridge_auth_dir/bridge-result.json"
  bench --site "$site" set-config raven_service_auth_read_keyring_file "$bridge_auth_dir/bridge-read.json"
  bench --site "$site" set-config raven_service_auth_stream_keyring_file "$bridge_auth_dir/bridge-stream.json"
fi

# The legacy isolated bridge uses a longer development lease only when signed
# service authentication is explicitly disabled.  A signed startup must not
# be overwritten later by the installer defaults.
: "${raven_stream_auth_ttl_seconds:=120}"

if [ ! -f .isolated-raven-assets-built ] || [ "$(cat .isolated-raven-assets-socket-port 2>/dev/null || true)" != "19000" ]; then
  disk_gate "Raven asset build"
  # Raven owns a Vite monorepo frontend. `bench build --app raven` instead
  # tries to bundle retired public React assets through Frappe's esbuild.
  # Build the pinned Raven frontend with its own locked workspace scripts.
  (
    cd apps/raven
    yarn install --frozen-lockfile
    VITE_SOCKET_PORT=19000 yarn build
  )
  touch .isolated-raven-assets-built
  printf '19000\n' > .isolated-raven-assets-socket-port
fi

# Synthetic-only legacy bridge stage. Its installer creates Raven Custom Fields;
# it must never be used as the immutable-native production migration path.
if [ ! -f .isolated-raven-bridge-ready ]; then
  if [ ! -f /workspace/api.runtime.env ]; then
    echo "raven-isolated: isolated API runtime configuration is unavailable" >&2
    exit 73
  fi
  set -a
  # shellcheck disable=SC1091
  . /workspace/api.runtime.env
  set +a
  : "${RAVEN_ISOLATED_CHAT_SERVICE_TOKEN:?}"
  : "${RAVEN_ISOLATED_BRIDGE_CALLBACK_TOKEN:?}"
  : "${RAVEN_ISOLATED_STREAM_TOKEN:?}"

  if [ ! -d apps/raven_chat_bridge ]; then
    mkdir -p apps/raven_chat_bridge
    tar --exclude="__pycache__" --exclude="*.pyc" --exclude="*.egg-info" \
      --exclude="raven_chat_bridge/wsgi_s2s_guard.py" \
      -C /workspace/raven-chat-bridge -cf - . | tar -C apps/raven_chat_bridge -xf -
  fi
  "$bench_root/env/bin/pip" install --editable apps/raven_chat_bridge
  if ! grep -qxF raven_chat_bridge sites/apps.txt; then
    printf 'raven_chat_bridge\n' >> sites/apps.txt
  fi

  # Configure the internal-only service path before the legacy installer runs.
  bench --site "$site" set-config raven_chat_bridge_enabled 1
  bench --site "$site" set-config raven_chat_bridge_queue ai_chat
  bench --site "$site" set-config raven_chat_service_url http://rag-chat-api:8080
  bench --site "$site" set-config raven_chat_bridge_allow_private_http 1
  bench --site "$site" set-config raven_chat_bridge_private_http_host rag-chat-api
  bench --site "$site" set-config raven_chat_service_token "$RAVEN_ISOLATED_CHAT_SERVICE_TOKEN"
  bench --site "$site" set-config raven_chat_callback_token "$RAVEN_ISOLATED_BRIDGE_CALLBACK_TOKEN"
  bench --site "$site" set-config raven_chat_bridge_student_roles Student
  bench --site "$site" set-config raven_chat_bridge_timezone Africa/Khartoum
  bench --site "$site" set-config raven_chat_stream_url ws://rag-chat-api:8080/v1/raven/stream
  bench --site "$site" set-config raven_chat_stream_service_token "$RAVEN_ISOLATED_STREAM_TOKEN"
  bench --site "$site" set-config raven_chat_stream_control_socket "/home/frappe/frappe-bench/sites/$site/private/raven-stream.sock"
  bench --site "$site" set-config raven_chat_stream_auth_ttl_seconds "$raven_stream_auth_ttl_seconds"
  bench --site "$site" set-config raven_chat_bridge_local_model medmo-8b-fp8

  if ! bench --site "$site" list-apps | awk '{print $1}' | grep -qxF raven_chat_bridge; then
    disk_gate "synthetic bridge installation"
    bench --site "$site" install-app raven_chat_bridge
  fi
  if ! grep -q "^ai_chat_worker:" Procfile; then
    printf 'ai_chat_worker: bench worker --queue ai_chat --quiet\n' >> Procfile
  fi
  if ! grep -q "^raven_stream_relay:" Procfile; then
    printf 'raven_stream_relay: bench --site %s execute raven_chat_bridge.stream_relay.main\n' "$site" >> Procfile
  fi
  touch .isolated-raven-bridge-ready
fi

# Keep the runnable bridge aligned with the reviewed, read-only source on
# every isolated restart.  The initial app copy above is intentionally
# one-time, so it cannot on its own deliver a later hook fix.  This explicit
# manifest owns only bridge Python code; it never copies runtime config,
# keyrings, site data, or any Raven source.  The staged WSGI body guard is
# deliberately excluded both here and in the initial archive until a separate
# ingress decision wires it in.
bridge_source_root=/workspace/raven-chat-bridge
bridge_runtime_root=apps/raven_chat_bridge
bridge_python_files=(
  setup.py
  raven_chat_bridge/__init__.py
  raven_chat_bridge/events.py
  raven_chat_bridge/hooks.py
  raven_chat_bridge/lms_entry.py
  raven_chat_bridge/native_reader.py
  raven_chat_bridge/overrides.py
  raven_chat_bridge/provisioning.py
  raven_chat_bridge/service_auth.py
  raven_chat_bridge/stream_adapter.py
  raven_chat_bridge/stream_relay.py
  raven_chat_bridge/timing.py
  raven_chat_bridge/ui_actions.py
)
bridge_source_changed=0
for bridge_file in "${bridge_python_files[@]}"; do
  source_file="$bridge_source_root/$bridge_file"
  runtime_file="$bridge_runtime_root/$bridge_file"
  if [ ! -r "$source_file" ]; then
    echo "raven-isolated: reviewed bridge source is unavailable: $bridge_file" >&2
    exit 77
  fi
  if [ ! -f "$runtime_file" ] || ! cmp -s "$source_file" "$runtime_file"; then
    bridge_source_changed=1
  fi
  install -D -m 0644 "$source_file" "$runtime_file"
done
if [ "$bridge_source_changed" -eq 1 ]; then
  # Frappe persists app-hook lookups beyond a container process.  Clear only
  # this synthetic site's cache when the explicit bridge manifest changes.
  bench --site "$site" clear-cache
fi

# The bridge source can gain a lifecycle-owned reconciliation marker after
# the app was first installed.  Verify/repair that idempotent schema on every
# isolated startup, including the ready-marker recovery path, so a stale site
# fails during bootstrap rather than when a student submits a message.
if grep -qxF raven_chat_bridge sites/apps.txt; then
  bench --site "$site" execute raven_chat_bridge.provisioning.after_migrate
fi

# A container restart can leave the relay's known Unix socket in the named
# volume. Remove it only when it is a socket and a bounded connect proves no
# listener remains; never replace an active or non-socket path.
relay_socket="$bench_root/sites/$site/private/raven-stream.sock"
if [ -e "$relay_socket" ]; then
  if [ ! -S "$relay_socket" ]; then
    echo "raven-isolated: relay control path is not a socket" >&2
    exit 74
  fi
  if "$bench_root/env/bin/python" - "$relay_socket" <<'PY_SOCKET'
import socket
import sys
path = sys.argv[1]
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.settimeout(0.2)
try:
    client.connect(path)
except OSError:
    raise SystemExit(0)
else:
    raise SystemExit(1)
finally:
    client.close()
PY_SOCKET
  then
    rm -f "$relay_socket"
  else
    echo "raven-isolated: relay control socket is active" >&2
    exit 75
  fi
fi

# All ports are loopback-only. This runs the native Raven UI; bridge/API and
# streaming installation are separate explicit stages once their isolated
# service composition is ready.
exec bench start
