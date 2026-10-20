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
# Keep the bridge interpreter on the current canonical service-auth package on
# every isolated restart. The source mount is read-only; setuptools needs a
# writable copy for its egg-info metadata and must never write into the source.
auth_package_dir=$(mktemp -d /tmp/raven-service-auth.XXXXXX)
trap 'rm -rf "$auth_package_dir"' EXIT
# Copy package source only. A host-side `pip install ./scr/shared` leaves a
# `build/lib` tree and egg-info in the mount; setuptools reuses that build
# directory without pruning it, so a module deleted from source would survive
# there and be republished into the bench wheel. `pipefail` fails bootstrap if
# either half of this pipe fails.
tar --exclude="build" --exclude="*.egg-info" \
  --exclude="__pycache__" --exclude="*.pyc" \
  -C /workspace/raven-service-auth -cf - . | tar -C "$auth_package_dir" -xf -
if [ "$offline_acceptance" = "1" ]; then
  auth_wheel=$("$bench_root/env/bin/python" - "$auth_package_dir" <<'PY_WHEEL'
from pathlib import Path
import sys, zipfile
source = Path(sys.argv[1])
wheels = list(Path("/workspace/offline-auth-wheels").glob("raven_service_auth-*-py3-none-any.whl"))
if len(wheels) != 1:
    raise SystemExit("offline service-auth wheel is missing or ambiguous")
with zipfile.ZipFile(wheels[0]) as wheel:
    expected = {"raven_service_auth/" + path.relative_to(source).as_posix(): path.read_bytes()
                for path in source.glob("*.py")}
    actual = {name: wheel.read(name) for name in wheel.namelist()
              if name.startswith("raven_service_auth/") and name.endswith(".py")}
    if actual != expected:
        raise SystemExit("offline service-auth wheel does not match mounted source")
print(wheels[0])
PY_WHEEL
)
  "$bench_root/env/bin/pip" install --no-index --no-deps --force-reinstall "$auth_wheel" >/dev/null
else
  "$bench_root/env/bin/pip" install "$auth_package_dir" >/dev/null
fi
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

# `.cache/raven-source` on the host is a gitignored cache, so a clean clone
# has nothing there and Docker materialises the absent bind-mount source as an
# empty directory.  Say so once, explicitly, before either the initial copy or
# the per-start patch refresh fails inside git.  This bootstrap deliberately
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
  # Apply reviewed patches only to this copied source. The installer verifies
  # the read-only source checkout before touching the local application tree.
  git -C apps/raven init -q
  git -C apps/raven config user.name raven-isolated
  git -C apps/raven config user.email raven-isolated@localhost
  git -C apps/raven add -A
  git -C apps/raven commit -qm 'Pinned Raven baseline'
  touch .isolated-raven-source-copied
fi

# Markers from older releases do not prove which patches/assets are installed.
# The helper stages the complete chain and retains the previous app tree.
patch_fingerprint=$(bash /workspace/refresh_raven_patch_tree.sh "$source_root" apps/raven \
  /workspace/apply_raven_bridge_patch.sh "$raven_ref" .isolated-raven-patch-fingerprint)
touch .isolated-raven-patched
asset_fingerprint=$(printf '%s\n19000\n' "$patch_fingerprint" | shasum -a 256 | awk '{print $1}')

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
# Keep Raven's native multipart admission aligned with the isolated library
# source ceiling. Image handling remains independently constrained downstream.
bench --site "$site" execute frappe.db.set_single_value --kwargs '{"doctype":"System Settings","fieldname":"max_file_size","value":50}' >/dev/null
bench use "$site"

# Signed S2S auth is an explicit activation overlay.  Its bridge key files are
# copied by a root-only initializer into a UID-1000 volume before this script
# runs; this process sees only the four bridge scopes, never API/Gateway keys.
if [ "${RAVEN_ISOLATED_ENABLE_SIGNED_AUTH:-0}" = "1" ]; then
  raven_stream_auth_ttl_seconds=60
  bridge_auth_dir="$bench_root/sites/$site/private/service-auth"
  install -d -m 0700 "$bridge_auth_dir"
  for keyring in bridge-outbound bridge-library bridge-result bridge-read bridge-stream bridge-native-feedback; do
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
  bench --site "$site" set-config raven_service_auth_library_keyring_file "$bridge_auth_dir/bridge-library.json"
  bench --site "$site" set-config raven_service_auth_result_keyring_file "$bridge_auth_dir/bridge-result.json"
  bench --site "$site" set-config raven_service_auth_read_keyring_file "$bridge_auth_dir/bridge-read.json"
  bench --site "$site" set-config raven_service_auth_stream_keyring_file "$bridge_auth_dir/bridge-stream.json"
  bench --site "$site" set-config raven_service_auth_native_feedback_keyring_file "$bridge_auth_dir/bridge-native-feedback.json"
  feedback_key_id="$(./env/bin/python - "$bridge_auth_dir/bridge-native-feedback.json" <<'PYCODE'
import json, re, sys
from pathlib import Path
records = json.loads(Path(sys.argv[1]).read_text())
assert len(records) == 1 and records[0]['purpose'] == 'native-feedback' and records[0]['status'] == 'active'
key_id = records[0]['key_id']
assert isinstance(key_id, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', key_id)
print(key_id)
PYCODE
)"
  bench --site "$site" set-config raven_chat_bridge_native_feedback_key_id "$feedback_key_id"

  # The identity-retirement audit path is a SECOND, separate opt-in on top of
  # signed auth, because the endpoint it posts to deletes rows.  Two things
  # have to be true for it to be live, and this block is the only place that
  # makes either true:
  #
  #   * raven_service_auth_admin_keyring_file -- the one key the bridge may use
  #     to sign ``POST /v1/admin/identity-retirements``.  Its site_config key
  #     is OPTIONAL in the bridge adapter, so a bench that never had it keeps
  #     passing verify_runtime_configuration; an absent key means the bridge
  #     refuses to sign rather than reaching for the jobs keyring.
  #   * raven_chat_bridge_identity_retirement_enabled -- a STRICT boolean the
  #     adapter compares with ``is True``, so "yes", "1" and "true" do not
  #     enable it.  ``set-config --parse`` is what writes a real JSON boolean.
  #
  # Turning it on means: every committed deletion of a Frappe ``User`` makes
  # the bridge post one ADMIN-signed confirmation, and our API then applies
  # this project's retention rules to the 13 tables in our own database and
  # logs the report.  That report is the audit record the removed ON DELETE
  # CASCADE foreign keys never produced.
  if [ "${RAVEN_ISOLATED_ENABLE_IDENTITY_RETIREMENT:-0}" = "1" ]; then
    if [ ! -r "/workspace/service-auth/bridge-admin.json" ]; then
      # Fail closed and loudly.  Proceeding would leave the hook enabled with
      # no key, which posts nothing and only writes "unsigned" to a log.
      echo "raven-isolated: signed bridge admin keyring is unavailable" >&2
      exit 77
    fi
    install -m 0600 "/workspace/service-auth/bridge-admin.json" "$bridge_auth_dir/bridge-admin.json"
    bench --site "$site" set-config raven_service_auth_admin_keyring_file "$bridge_auth_dir/bridge-admin.json"
    bench --site "$site" set-config --parse raven_chat_bridge_identity_retirement_enabled True
  else
    # Written explicitly, not left absent: site_config.json survives restarts,
    # so a previous opt-in has to be revoked rather than merely not renewed.
    # The empty path is what the adapter's _optional_path_conf reads as absent,
    # and clearing it BEFORE removing the file is what stops
    # verify_runtime_configuration failing bootstrap on a path that is gone.
    bench --site "$site" set-config --parse raven_chat_bridge_identity_retirement_enabled False
    bench --site "$site" set-config raven_service_auth_admin_keyring_file ""
    rm -f "$bridge_auth_dir/bridge-admin.json"
  fi
fi

# The legacy isolated bridge uses a longer development lease only when signed
# service authentication is explicitly disabled.  A signed startup must not
# be overwritten later by the installer defaults.
: "${raven_stream_auth_ttl_seconds:=120}"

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

if [ ! -d apps/raven_chat_bridge ]; then
  mkdir -p apps/raven_chat_bridge
  tar --exclude="__pycache__" --exclude="*.pyc" --exclude="*.egg-info" \
    --exclude="raven_chat_bridge/wsgi_s2s_guard.py" \
    -C /workspace/raven-chat-bridge -cf - . | tar -C apps/raven_chat_bridge -xf -
fi

# Keep the runnable bridge aligned with the reviewed, read-only source on
# every isolated restart.  The initial app copy above is intentionally
# one-time, so it cannot on its own deliver a later hook fix.  This explicit
# manifest owns bridge code, package metadata and pinned runtime assets; it never copies runtime config,
# keyrings, site data, or any Raven source.  The staged WSGI body guard is
# deliberately excluded both here and in the initial archive until a separate
# ingress decision wires it in.  Every other Python file of the bridge
# package is listed: native_reader.py and lms_entry.py import lms_read at
# module level and hooks.py names lms_sync_notify and identity_retirement by
# dotted path, so one missing file is an ImportError in a bench process
# (test_bootstrap.py pins this list to the package by set equality).
bridge_source_root=/workspace/raven-chat-bridge
bridge_runtime_root=apps/raven_chat_bridge
bridge_python_files=(
  setup.py
  raven_chat_bridge/__init__.py
  raven_chat_bridge/api.py
  raven_chat_bridge/browser_auth.py
  raven_chat_bridge/browser_handoff.py
  raven_chat_bridge/browser_library.py
  raven_chat_bridge/browser_submit.py
  raven_chat_bridge/commissioning.py
  raven_chat_bridge/config.py
  raven_chat_bridge/control.py
  raven_chat_bridge/doctype_guard.py
  raven_chat_bridge/events.py
  raven_chat_bridge/files.py
  raven_chat_bridge/hooks.py
  raven_chat_bridge/identity_retirement.py
  raven_chat_bridge/library_actions.py
  raven_chat_bridge/library_fixture.py
  raven_chat_bridge/library_selection.py
  raven_chat_bridge/lms_access.py
  raven_chat_bridge/lms_compatibility.py
  raven_chat_bridge/lms_entry.py
  raven_chat_bridge/lms_fixture.py
  raven_chat_bridge/lms_placement.py
  raven_chat_bridge/lms_policy.py
  raven_chat_bridge/lms_read.py
  raven_chat_bridge/lms_sync_notify.py
  raven_chat_bridge/managed_visibility.py
  raven_chat_bridge/native_feedback.py
  raven_chat_bridge/native_reader.py
  raven_chat_bridge/notice_manifest.py
  raven_chat_bridge/notice_scope.py
  raven_chat_bridge/overrides.py
  raven_chat_bridge/pilot_scope.py
  raven_chat_bridge/policy.py
  raven_chat_bridge/provisioning.py
  raven_chat_bridge/raven_chat_bridge/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_answer_vault/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_answer_vault/assistant_answer_vault.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_inbox_receipt/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_inbox_receipt/assistant_inbox_receipt.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_outbox/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_outbox/assistant_outbox.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_policy_lock/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_policy_lock/assistant_policy_lock.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_tombstone/__init__.py
  raven_chat_bridge/raven_chat_bridge/doctype/assistant_tombstone/assistant_tombstone.py
  raven_chat_bridge/raven_message_guard.py
  raven_chat_bridge/service_auth.py
  raven_chat_bridge/storage.py
  raven_chat_bridge/stream_adapter.py
  raven_chat_bridge/stream_relay.py
  raven_chat_bridge/timing.py
  raven_chat_bridge/transport.py
  raven_chat_bridge/transport_tls.py
  raven_chat_bridge/ui_actions.py
  raven_chat_bridge/v2_models.py
  raven_chat_bridge/v2_rules.py
  raven_chat_bridge/vault.py
)
bridge_runtime_assets=(
  raven_chat_bridge/modules.txt
  raven_chat_bridge/patches.txt
  raven_chat_bridge/public/js/SOCKET_IO_LICENSE.txt
  raven_chat_bridge/public/js/browser_auth.js
  raven_chat_bridge/public/js/library_panel.css
  raven_chat_bridge/public/js/library_panel.js
  raven_chat_bridge/public/js/socket_client.js
  pyproject.toml
  MANIFEST.in
  vendor/raven_service_auth-0.2.0-py3-none-any.whl
)
bridge_source_changed=0
for bridge_file in "${bridge_python_files[@]}" "${bridge_runtime_assets[@]}"; do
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
  # Before install-app, so after_install already creates the patch-only state.
  bench --site "$site" set-config --parse raven_chat_bridge_patch_features True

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

# A source refresh is not proof that a marked bench has its new dependencies.
# Do not install on every restart: fail closed before lifecycle if reconciliation
# of a changed declared requirement has not been performed explicitly.
"$bench_root/env/bin/python" - "$bridge_source_root/pyproject.toml" <<'PY_BRIDGE_DEPENDENCIES'
import sys,tomllib
from importlib.metadata import version,PackageNotFoundError
from packaging.requirements import Requirement
from pathlib import Path
for text in tomllib.loads(Path(sys.argv[1]).read_text())["project"]["dependencies"]:
    requirement=Requirement(text)
    if requirement.marker is not None and not requirement.marker.evaluate():
        continue
    try:
        installed=version(requirement.name)
    except PackageNotFoundError:
        raise SystemExit("isolated bridge dependency readiness failed: missing distribution")
    if requirement.url:
        if requirement.name != "raven-service-auth" or installed != "0.2.0":
            raise SystemExit("isolated bridge dependency readiness failed: pinned SDK")
    elif not requirement.specifier.contains(installed,prereleases=True):
        raise SystemExit("isolated bridge dependency readiness failed: version constraint")
PY_BRIDGE_DEPENDENCIES

# The bridge source can gain a lifecycle-owned reconciliation marker after
# the app was first installed.  Verify/repair that idempotent schema on every
# isolated startup, including the ready-marker recovery path, so a stale site
# fails during bootstrap rather than when a student submits a message.
#
# This bench applies the Raven patches, so it opts in to the patch-only
# selection fields and message actions (off by default, decision ق-O).
# Only the strict ``provision_lifecycle_schema`` runs here, never
# ``after_migrate``: on a provisioning error the latter writes
# ``raven_chat_bridge_enabled: false`` instead of failing, and the enable
# switch above is written only on the first start, so a later restart would
# come up green with the bridge silently off.  Once the strict call succeeds
# the switch is written again and any earlier switch-off reason removed
# (``set-config ... None`` deletes the key), so a repaired schema re-enables
# the bridge.
if grep -qxF raven_chat_bridge sites/apps.txt; then
  bench --site "$site" set-config --parse raven_chat_bridge_patch_features True
  bench --site "$site" execute raven_chat_bridge.provisioning.provision_lifecycle_schema
  bench --site "$site" set-config raven_chat_bridge_enabled 1
  bench --site "$site" set-config raven_chat_bridge_disabled_reason None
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
if [ "$offline_acceptance" = "1" ]; then
  # Use a temporary process manifest; preserve normal startup for paid acceptance.
  offline_procfile=$(mktemp "$bench_root/.Procfile.offline.XXXXXX")
  awk '!/^(schedule|.*worker|raven_stream_relay):/' Procfile > "$offline_procfile"
  exec bench start --procfile "$offline_procfile"
fi
exec bench start
