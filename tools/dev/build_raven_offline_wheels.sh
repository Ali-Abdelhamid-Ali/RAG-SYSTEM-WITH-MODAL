#!/usr/bin/env bash
# Reproduce `.cache/raven-offline-wheels` from this repository's own source.
#
# WHY THIS EXISTS
# ---------------
# `infrastructure/raven_isolated/gpu-free.bench.compose.yml:7` mounts
# `../../.cache/raven-offline-wheels` read-only, and `.cache` is gitignored,
# so a clean clone had nothing at that path.  The recipe existed only inside
# an implementation receipt
# (`docs/implementation/isolated-rollout-20261012-gpu-free.md`), which is a
# record of one rollout rather than a step an operator can run.
#
# HOW THIS DIFFERS FROM `fetch_raven_source.sh`
# ---------------------------------------------
# It is a WEAKER defect of the same class.  The content here is built from
# `scr/shared`, which IS tracked in this repository, so the bytes were always
# reproducible from a clean checkout -- only the command was undocumented.
# `.cache/raven-source` was the serious case: its content came from a third
# party and existed nowhere in the repository.
#
# NETWORK
# -------
# THIS STEP NEEDS NO NETWORK.  `--no-index --no-build-isolation` means pip
# resolves nothing and downloads nothing; it requires a setuptools build
# backend already present in `.venv`.  If that is missing, this fails rather
# than reaching for PyPI.
#
# WHAT IS AND IS NOT VERIFIED
# ---------------------------
# VERIFIED: `bootstrap.sh` (offline-acceptance mode) compares every `*.py`
#   member of the built wheel byte-for-byte against the read-only mounted
#   `scr/shared` source before installing it, and refuses a missing,
#   ambiguous or stale wheel.  That check is the real gate; this script only
#   produces the input to it.
# NOT VERIFIED: no signature, and no provenance claim beyond "built from this
#   working tree".  A dirty `scr/shared` produces a wheel matching the dirty
#   tree, which the bootstrap comparison will accept -- it proves agreement
#   with the mounted source, not agreement with a reviewed revision.
#
# IDEMPOTENCE
# -----------
# The staging copy and any previously built wheels for this version are
# removed first, so a stale wheel can never make the bootstrap's
# "missing or ambiguous" check fire. Re-running is always safe.
set -Eeuo pipefail

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(CDPATH= cd -- "$here/../.." && pwd)
py=${PY:-$root/.venv/bin/python}
wheel_dir="$root/.cache/raven-offline-wheels"
stage="$root/.cache/raven-offline-auth-source"

if [ ! -x "$py" ]; then
  echo "offline-wheels: interpreter $py is unavailable" >&2
  exit 66
fi
if ! "$py" -c 'import setuptools' >/dev/null 2>&1; then
  echo "offline-wheels: the host interpreter has no setuptools build backend" >&2
  echo "offline-wheels: install it deliberately; this script never resolves from the network" >&2
  exit 69
fi

rm -rf "$stage"
mkdir -p "$stage" "$wheel_dir"
# Package source only: no build/, no egg-info, no __pycache__.  A stale
# `build/lib` tree would otherwise be reused by setuptools and could
# republish a module that was deleted from source.
cp "$root/scr/shared"/*.py "$root/scr/shared/pyproject.toml" "$stage/"

# Exactly one wheel for this distribution may exist; bootstrap refuses an
# ambiguous match, so remove prior builds before producing the new one.
find "$wheel_dir" -maxdepth 1 -name 'raven_service_auth-*-py3-none-any.whl' -delete

"$py" -m pip wheel --no-deps --no-build-isolation --no-index \
  --wheel-dir "$wheel_dir" "$stage"
rm -rf "$stage"

count=$(find "$wheel_dir" -maxdepth 1 -name 'raven_service_auth-*-py3-none-any.whl' | wc -l | tr -d ' ')
if [ "$count" != "1" ]; then
  echo "offline-wheels: expected exactly one service-auth wheel, found $count" >&2
  exit 70
fi
echo "offline-wheels: built from scr/shared into $wheel_dir (no network used)"
echo "offline-wheels: bootstrap verifies these bytes against the mounted source before install"
