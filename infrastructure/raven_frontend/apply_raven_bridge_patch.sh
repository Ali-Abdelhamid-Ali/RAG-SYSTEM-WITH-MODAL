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
library_selection_patch="$patch_dir/0003-raven-bridge-library-selection.patch"
library_citations_patch="$patch_dir/0004-raven-bridge-library-citations.patch"
terminal_answer_patch="$patch_dir/0005-raven-bridge-terminal-answer-metadata.patch"
library_relevance_patch="$patch_dir/0006-raven-bridge-library-relevance.patch"
multicourse_patch="$patch_dir/0007-raven-bridge-multicourse-selection.patch"
student_citations_patch="$patch_dir/0008-raven-student-citation-display.patch"

# The reference is verified by commit. The isolated bootstrap copies that exact
# commit with `git archive`, so cached uncommitted review changes cannot leak
# into the runnable environment. One concatenated stream lets `git apply`
# validate dependent hunks as one chain before any copied source is changed.
combined_patch=$(mktemp "${TMPDIR:-/tmp}/raven-bridge-patches.XXXXXX")
trap 'rm -f "$combined_patch"' EXIT HUP INT TERM
cat "$base_patch" "$stream_patch" "$library_selection_patch" "$library_citations_patch" "$terminal_answer_patch" "$library_relevance_patch" "$multicourse_patch" "$student_citations_patch" > "$combined_patch"
git -C "$raven_source" apply --check "$combined_patch"
git -C "$raven_source" apply "$combined_patch"
