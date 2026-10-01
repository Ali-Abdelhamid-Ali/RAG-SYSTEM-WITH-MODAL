#!/bin/sh
set -eu

raven_source=${1:?pass the Raven source checkout path}
# A deployment can patch a copied application tree. In that case the immutable
# reviewed checkout is supplied here and is verified without modifying it.
reference_source=${RAVEN_PATCH_REFERENCE_SOURCE:-$raven_source}
expected_revision=fac2b927982cd2fb84c032715ebd6e4aafc9ea3f
actual_revision=$(git -C "$reference_source" rev-parse HEAD)
if [ "$actual_revision" != "$expected_revision" ]; then
  echo "Raven revision does not match the reviewed patch base" >&2
  exit 1
fi
patch_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/patches
base_patch="$patch_dir/0001-raven-bridge-native-message-actions.patch"
stream_patch="$patch_dir/0002-raven-bridge-stream-relay.patch"

# The reference is verified by commit. The isolated bootstrap copies that exact
# commit with `git archive`, so cached uncommitted review changes cannot leak
# into the runnable environment. Validate the complete patch chain before any
# copied source file is changed.
git -C "$raven_source" apply --check "$base_patch" "$stream_patch"
git -C "$raven_source" apply "$base_patch" "$stream_patch"
