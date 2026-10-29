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
offline_acceptance=${RAVEN_ISOLATED_OFFLINE_ACCEPTANCE:-0}
if [ "$offline_acceptance" = "1" ]; then
  # Never bootstrap a new site or resolve network dependencies in this mode.
  [ -f "$bench_root/.isolated-frappe-ready" ] && [ -f "$bench_root/.isolated-raven-ready" ] || exit 78
  export PIP_NO_INDEX=1
fi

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
bench set-mariadb-host mariadb
# Frappe v16 reads these as URLs, not bare host:port values.
bench set-config -g redis_cache "redis://redis:6379"
bench set-config -g redis_queue "redis://redis:6379"
bench set-config -g redis_socketio "redis://redis:6379"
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

# `.cache/raven-source` on the host is a gitignored cache, so a clean clone
# has nothing there and Docker materialises the absent bind-mount source as an
# empty directory.  Say so once, explicitly, before the initial copy fails
# inside git.  This bootstrap deliberately
# performs NO Raven fetch of its own: an operator who believes they are
# running an offline start must never silently trigger one.
if [ ! -d "$source_root/.git" ]; then
  echo "raven-isolated: $source_root is not a Raven checkout" >&2
  echo "raven-isolated: run the explicit host network step first, then restart:" >&2
  echo "raven-isolated:   tools/dev/fetch_raven_source.sh" >&2
  exit 79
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
  # Record the pinned baseline of this copied source (no patches are applied).
  git -C apps/raven init -q
  git -C apps/raven config user.name raven-isolated
  git -C apps/raven config user.email raven-isolated@localhost
  git -C apps/raven add -A
  git -C apps/raven commit -qm 'Pinned Raven baseline'
  touch .isolated-raven-source-copied
fi

# The Raven frontend is built from the pinned, unpatched Raven source.
asset_fingerprint=$(printf '%s\n19000\n' "$raven_ref" | shasum -a 256 | awk '{print $1}')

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
# Keep Frappe-native timestamps on one synthetic-site zone.
bench --site "$site" execute frappe.db.set_single_value --kwargs '{"doctype":"System Settings","fieldname":"time_zone","value":"Africa/Khartoum"}' >/dev/null
# Keep Raven's native multipart admission aligned with the isolated library
# source ceiling. Image handling remains independently constrained downstream.
bench --site "$site" execute frappe.db.set_single_value --kwargs '{"doctype":"System Settings","fieldname":"max_file_size","value":50}' >/dev/null
bench use "$site"

if [ ! -f .isolated-raven-assets-built ] || [ "$(cat .isolated-raven-asset-fingerprint 2>/dev/null || true)" != "$asset_fingerprint" ]; then
  disk_gate "Raven asset build"
  # Raven owns a Vite monorepo frontend. `bench build --app raven` instead
  # tries to bundle retired public React assets through Frappe's esbuild.
  # Build the pinned Raven frontend with its own locked workspace scripts.
  (
    cd apps/raven
    if [ "$offline_acceptance" = "1" ]; then
      yarn check --integrity || { yarn install --offline --frozen-lockfile && yarn check --integrity; }
    else
      yarn install --frozen-lockfile
    fi
    VITE_SOCKET_PORT=19000 yarn build
  )
  touch .isolated-raven-assets-built
  printf '19000\n' > .isolated-raven-assets-socket-port
  printf '%s\n' "$asset_fingerprint" > .isolated-raven-asset-fingerprint
fi

# All ports are loopback-only. This runs the native, unpatched Raven UI only;
# the old raven_chat_bridge was removed on 2026-10-29 and the new bridge is
# not built yet.
if [ "$offline_acceptance" = "1" ]; then
  # Use a temporary process manifest; preserve normal startup for paid acceptance.
  offline_procfile=$(mktemp "$bench_root/.Procfile.offline.XXXXXX")
  awk '!/^(schedule|.*worker):/' Procfile > "$offline_procfile"
  exec bench start --procfile "$offline_procfile"
fi
exec bench start
