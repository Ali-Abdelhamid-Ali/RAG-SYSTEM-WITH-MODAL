#!/usr/bin/env bash
# Reproduce `.cache/raven-source` at the reviewed Raven pin from GitHub.
#
# WHY THIS EXISTS
# ---------------
# `infrastructure/raven_isolated/compose.yml` mounts the Raven application
# source read-only from `../../.cache/raven-source`, and `.cache` is
# gitignored.  A clean clone of this repository therefore had no documented,
# repeatable way to produce that directory: the only instructions were in one
# operator's shell history.  This script is that missing step.
#
# WHAT IT DOES NOT CHANGE
# -----------------------
# The pin stays, and so does the refusal.  `bootstrap.sh` reads the revision
# it requires and exits 72 when the cached checkout is anything else; this
# script reads the SAME literal out of `bootstrap.sh` so there is exactly one
# place the reviewed revision is written down.  It never advances the pin, and
# it never clones a branch tip.  Moving to a newer Raven is a deliberate
# review step: edit `raven_ref=` in `bootstrap.sh`, then re-run this script.
#
# NETWORK
# -------
# THIS STEP NEEDS NETWORK.  It is the only Raven step that does, and it is
# deliberately separate from `start.sh` / `bootstrap.sh` so that an operator
# who believes they are running an offline bootstrap never silently triggers a
# fetch from github.com.  `bootstrap.sh` itself performs no Raven fetch: it
# only reads the already-materialised cache, and fails closed when the cache
# is absent or holds another revision.
#
# WHAT IS AND IS NOT VERIFIED
# ---------------------------
# VERIFIED: the content integrity of the checkout.  A git commit SHA-1 is a
#   hash over the commit, its tree and its history, so `git rev-parse HEAD`
#   matching the reviewed pin means the bytes are the bytes that were
#   reviewed.  `git fsck`-grade corruption would have to break SHA-1 to pass.
#   This is checked here, and checked again by `bootstrap.sh` before the
#   source is copied into the bench.
# NOT VERIFIED: authenticity by signature.  This script does NOT verify a GPG
#   signature on the commit or on any tag, because upstream `frappe/raven`
#   does not publish signed release tags for this revision, so there is
#   nothing to verify against.  Trust therefore rests on (a) the revision
#   having been read and reviewed by this project when the pin was recorded,
#   and (b) TLS to github.com. A fetch of a DIFFERENT revision is caught; a
#   compromise of the reviewed revision's own content is not detectable by
#   SHA alone and is covered only by the original review.
# NOT VERIFIED: anything about the upstream repository's later history. This
#   script fetches one revision and detaches HEAD at it. Branch movement
#   upstream cannot change what is checked out here.
#
# IDEMPOTENCE
# -----------
# Re-running when the cache is already at the pin performs no network I/O and
# exits 0.  Re-running after the pin was edited fetches only the new revision.
# It never deletes the cache: a cache holding an unexpected revision is
# reported, with the explicit `git` command to resolve it, and not clobbered.
#
# It never touches the university server, the project `.env`, or any database.
set -Eeuo pipefail

upstream=${RAVEN_SOURCE_UPSTREAM:-https://github.com/frappe/raven.git}
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(CDPATH= cd -- "$here/../.." && pwd)
bootstrap="$root/infrastructure/raven_isolated/bootstrap.sh"
cache="$root/.cache/raven-source"

if [ ! -r "$bootstrap" ]; then
  echo "raven-source: cannot read $bootstrap" >&2
  exit 66
fi

# Single source of truth: the same literal `bootstrap.sh` enforces at runtime.
pin=$(sed -n 's/^raven_ref=\([0-9a-f]\{40\}\)$/\1/p' "$bootstrap")
if [ -z "$pin" ]; then
  echo "raven-source: bootstrap.sh does not declare a 40-hex raven_ref pin" >&2
  exit 65
fi

case "${1:-fetch}" in
  fetch) ;;
  verify)
    if [ ! -d "$cache/.git" ]; then
      echo "raven-source: $cache is not a git checkout (run: $0 fetch)" >&2
      exit 69
    fi
    actual=$(git -C "$cache" rev-parse HEAD)
    if [ "$actual" != "$pin" ]; then
      echo "raven-source: cached revision $actual is not the reviewed pin $pin" >&2
      exit 72
    fi
    echo "raven-source: verified $cache at the reviewed pin $pin (no network used)"
    exit 0
    ;;
  pin)
    printf '%s\n' "$pin"
    exit 0
    ;;
  *)
    echo "usage: $0 [fetch|verify|pin]" >&2
    exit 64
    ;;
esac

if [ -d "$cache" ] && [ ! -d "$cache/.git" ] && [ "$(find "$cache" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
  # Docker creates an absent bind-mount source as an empty directory, so an
  # empty path is routine; a non-empty non-repository is not, and replacing it
  # automatically could destroy work.
  echo "raven-source: $cache exists but is not a git checkout; refusing to replace it" >&2
  echo "raven-source: inspect it, then remove it yourself before re-running" >&2
  exit 71
fi

if [ -d "$cache/.git" ]; then
  actual=$(git -C "$cache" rev-parse HEAD)
  if [ "$actual" = "$pin" ]; then
    echo "raven-source: already at the reviewed pin $pin; no network used"
    exit 0
  fi
  echo "raven-source: cache is at $actual; fetching the reviewed pin $pin" >&2
else
  # `git clone` of a 40-hex revision is not supported; init + fetch is.
  mkdir -p "$cache"
  git -C "$cache" init -q
fi

if ! git -C "$cache" remote get-url origin >/dev/null 2>&1; then
  git -C "$cache" remote add origin "$upstream"
else
  git -C "$cache" remote set-url origin "$upstream"
fi

echo "raven-source: NETWORK STEP -- fetching $pin from $upstream" >&2
# Fetch exactly one revision, with blobs filtered until checkout needs them.
# A server that refuses a bare-SHA fetch fails here rather than silently
# falling back to a branch tip.
git -C "$cache" fetch --depth 1 --filter=blob:none origin "$pin"
git -C "$cache" checkout --detach --force "$pin"

actual=$(git -C "$cache" rev-parse HEAD)
if [ "$actual" != "$pin" ]; then
  echo "raven-source: checkout landed on $actual, not the reviewed pin $pin" >&2
  exit 72
fi
echo "raven-source: $cache is at the reviewed pin $pin"
echo "raven-source: integrity is the commit SHA only; no signature was verified"
