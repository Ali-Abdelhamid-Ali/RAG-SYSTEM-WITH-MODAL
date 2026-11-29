#!/usr/bin/env bash
# Build one production release bundle from one commit (M13 P2).
#
#   tools/production/build_release.sh <commit> [--repo DIR] [--out DIR] [--platform linux/amd64] [--release-version mvp-0.0.1-rc2] [--builder NAME]
#
# Runs on a build machine with Docker (>= 28, for `docker save --platform`),
# buildx, git, make and python3. The approved RC2 server build uses a dedicated
# bounded docker-container builder passed explicitly with --builder. It:
#
#   1. exports <commit> with `git archive` into a fresh temporary directory, so
#      nothing untracked or uncommitted can enter the release;
#   2. builds the application and gateway images from that export, for the
#      server's platform, tagged rag-assistant-{app,gateway}:<YYYY.MM.DD>-<sha12>
#      (the commit's UTC date and its first 12 hex digits);
#   3. runs the commit's own `make image-smoke` on the application image and an
#      offline import smoke on the gateway image, reads the image's single
#      Alembic head and proves the image carries the production library gate
#      (RUNBOOK.md §0/§2.7, the same probes as install_release.sh);
#   4. pulls every third-party image the commit's production compose.yml pins
#      by digest, tags it under a local alias that `docker load` can restore
#      (localhost/rag-assistant-vendor/<name>:<tag>-<digest12>) on the pin's
#      manifest for the release platform (not the multi-platform index), and
#      proves the alias's config digest is the one the pinned index lists for
#      the platform;
#   5. writes ONE `docker save` archive (images.tar), release-manifest.json,
#      the files the server needs (files/: compose.yml, RUNBOOK.md, the value
#      and secret-name examples, these two scripts, prepare_secrets.py and the backup/restore scripts) and SHA256SUMS over all of
#      it, into <out>/release-<commit>/ (default <repo>/dist, which git ignores).
#
# Decision ق-س: nothing is pushed to any registry and nothing is deployed.
# The bundle is copied to the server by hand and installed there with
# tools/production/install_release.sh (RUNBOOK.md §2.2).  An existing release
# directory is never overwritten.  The only files this script ever removes are
# its own temporary export and its own unfinished output directory, and it
# creates the output directory only after the checks on it hold.
set -Eeuo pipefail
umask 022

DOCKER=${DOCKER:-docker}
PYTHON=${PYTHON:-python3}
MAKE=${MAKE:-make}

platform=linux/amd64
release_version=
builder=
repo=
out_root=
commit_arg=

log() { printf 'build_release: %s\n' "$*" >&2; }
die() { printf 'build_release: refused: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) [ $# -ge 2 ] || die "--repo needs a directory"; repo=$2; shift 2 ;;
    --out) [ $# -ge 2 ] || die "--out needs a directory"; out_root=$2; shift 2 ;;
    --platform) [ $# -ge 2 ] || die "--platform needs a value"; platform=$2; shift 2 ;;
    --release-version) [ $# -ge 2 ] || die "--release-version needs a value"; [ -n "$2" ] || die "--release-version cannot be empty"; release_version=$2; shift 2 ;;
    --builder) [ $# -ge 2 ] || die "--builder needs a name"; [ -n "$2" ] || die "--builder cannot be empty"; builder=$2; shift 2 ;;
    -h | --help) usage; exit 0 ;;
    -*) die "unknown option $1" ;;
    *) [ -z "$commit_arg" ] || die "exactly one commit"; commit_arg=$1; shift ;;
  esac
done
[ -n "$commit_arg" ] || { usage >&2; die "name the commit to release"; }
case "$platform" in
  linux/amd64 | linux/arm64) ;;
  *) die "unsupported platform $platform (linux/amd64 or linux/arm64)" ;;
esac

if [ -n "$release_version" ]; then
  [[ "$release_version" =~ ^mvp-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc[1-9][0-9]*)?$ ]] || die "malformed --release-version"
fi
if [ -n "$builder" ]; then
  [[ "$builder" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$ ]] || die "malformed --builder name"
fi

if [ -z "$repo" ]; then
  repo=$(cd "$(dirname "$0")/../.." && pwd -P)
fi
repo=$(git -C "$repo" rev-parse --show-toplevel) || die "$repo is not a git repository"
commit=$(git -C "$repo" rev-parse --verify --quiet "${commit_arg}^{commit}") ||
  die "$commit_arg is not a commit of $repo"
case "$commit" in
  *[!0-9a-f]* | "") die "unexpected commit id $commit" ;;
esac
[ ${#commit} -eq 40 ] || die "unexpected commit id $commit"
# 2026-11-29: the bundle's server files are chosen by THIS script, so it must be the commit's own
# version. A checkout on another branch once built e2c27d9's images with an older file list.
git -C "$repo" show "$commit:tools/production/build_release.sh" | cmp -s - "$0" ||
  die "this build_release.sh differs from the one in $commit: run the copy that commit carries (detach the working tree at it first)"

[ -n "$out_root" ] || out_root="$repo/dist"
# Resolved without creating it: a refused --out leaves nothing behind.
out_root=$("$PYTHON" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$out_root") ||
  die "could not resolve the output directory"
case "$out_root/" in
  "$repo"/*)
    # Inside the checkout the bundle must be ignored, or a later `git add`
    # could pick up gigabytes of images.
    git -C "$repo" check-ignore -q "$out_root/release-$commit/images.tar" ||
      die "$out_root is inside the checkout but not ignored by git" ;;
esac
mkdir -p "$out_root"

out="$out_root/release-$commit"
[ ! -e "$out" ] || die "$out already exists; a release directory is never overwritten"
partial="$out_root/.release-$commit.partial.$$"
work=$(mktemp -d "${TMPDIR:-/tmp}/rag-release.XXXXXX")
completed=0

# Removes only the two directories this run created (the export and the
# unfinished output); any other path is ignored.
remove_own_dir() {
  case "$1" in
    "$work" | "$partial")
      if [ -n "$1" ] && [ -d "$1" ]; then rm -rf -- "$1"; fi ;;
  esac
}
cleanup() {
  remove_own_dir "$work"
  if [ "$completed" -ne 1 ]; then remove_own_dir "$partial"; fi
}
trap cleanup EXIT
mkdir "$partial"

# --- 1. the commit, and nothing else ---------------------------------------
src="$work/src"
mkdir "$src"
git -C "$repo" archive --format=tar "$commit" | tar -xf - -C "$src"
for required in \
  infrastructure/raven_isolated/api.Dockerfile \
  scr/gpu_modal/gateway/Dockerfile \
  infrastructure/production/compose.yml \
  infrastructure/production/RUNBOOK.md \
  infrastructure/production/.env.production.example \
  tools/production/build_release.sh \
  tools/production/install_release.sh \
  tools/production/prepare_secrets.py \
  tools/production/backup.sh \
  tools/production/backup-lib.sh \
  tools/production/restore.sh \
  tools/production/qdrant_rebuild.sh \
  tools/production/archive_logs.sh \
  infrastructure/production/systemd/rag-log-archive.service \
  infrastructure/production/systemd/rag-log-archive.timer \
  Makefile; do
  [ -f "$src/$required" ] || die "commit $commit has no $required"
done

stamp=$(TZ=UTC git -C "$repo" show -s --format=%cd --date=format-local:%Y.%m.%d "$commit")
short=${commit:0:12}
app_ref="rag-assistant-app:$stamp-$short"
gateway_ref="rag-assistant-gateway:$stamp-$short"
if [ -n "$release_version" ]; then
  app_ref="rag-assistant-app:$release_version-$short-${platform#linux/}"
  gateway_ref="rag-assistant-gateway:$release_version-$short-${platform#linux/}"
  # Immutable release tags may never be overwritten, even on a repeat build.
  for ref in "$app_ref" "$gateway_ref"; do
    if "$DOCKER" image inspect "$ref" >/dev/null 2>&1; then
      die "$ref already exists; a versioned image tag is never overwritten"
    fi
  done
fi
build_command=("$DOCKER" build)
if [ -n "$builder" ]; then
  build_command=("$DOCKER" buildx build --builder "$builder" --load)
fi
# CI on the production host (2026-11-24): its firewall gives containers no
# internet, so the build steps (apt, pip) use the host network. Default: unset.
case "${RAG_BUILD_NETWORK:-}" in
  "") ;;
  host) build_command+=(--network host) ;;
  *) die "RAG_BUILD_NETWORK must be empty or host" ;;
esac
created_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# --- 2. our two images ------------------------------------------------------
# The archive saves one platform. Omit attestation indices so local tags keep
# that platform identity and pass the installer's strict no-retag check.
log "building $app_ref for $platform"
"${build_command[@]}" --platform "$platform" --provenance=false --sbom=false \
  --label "org.opencontainers.image.revision=$commit" \
  --file "$src/infrastructure/raven_isolated/api.Dockerfile" \
  --tag "$app_ref" "$src"
log "building $gateway_ref for $platform"
"${build_command[@]}" --platform "$platform" --provenance=false --sbom=false \
  --label "org.opencontainers.image.revision=$commit" \
  --file "$src/scr/gpu_modal/gateway/Dockerfile" \
  --tag "$gateway_ref" "$src"

# --- 3. smoke, Alembic head, library gate ----------------------------------
log "image-smoke (the commit's own Makefile target)"
app_smoke=$("$MAKE" -C "$src" --no-print-directory image-smoke IMAGE="$app_ref")
printf '%s\n' "$app_smoke" | grep -qx 'offline_import_smoke_ok' || die "application image-smoke failed"

# The gateway smoke imports what the gateway runs, offline, on a read-only
# root, with no environment: gateway.app itself (its module level builds the
# FastAPI app; settings are read only at startup) and every module it or
# scr.observability imports lazily (service auth, the evaluation budget, the
# OpenTelemetry SDK), so a module or package the Dockerfile forgot fails here
# rather than on the server.  It also holds the same ML-runtime ban and
# pillow floor as image-smoke.
gateway_smoke_program='import sys; sys.flags.optimize and sys.exit("gateway-smoke: python strips asserts here"); import importlib, importlib.util as u; bad = [m for m in ("torch", "modal", "sentence_transformers", "FlagEmbedding") if u.find_spec(m)]; assert not bad, bad; [importlib.import_module(m) for m in ("gateway.app", "gateway.config", "gateway.admission", "gateway.telemetry", "gateway.service_auth", "raven_service_auth.service_auth", "scr.observability", "scr.operational_metrics", "opentelemetry.trace", "opentelemetry.propagate", "opentelemetry.sdk.trace", "opentelemetry.trace.propagation.tracecontext", "uvicorn")]; import PIL, PIL.Image; assert tuple(int(p) for p in PIL.__version__.split(".")[:3]) >= (12, 3, 0), PIL.__version__; print("gateway_import_smoke_ok")'
gateway_smoke=$("$DOCKER" run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --entrypoint python "$gateway_ref" -c "$gateway_smoke_program")
printf '%s\n' "$gateway_smoke" | grep -qx 'gateway_import_smoke_ok' || die "gateway smoke failed"

heads=$("$DOCKER" run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  --entrypoint alembic "$app_ref" heads)
alembic_head=$(printf '%s\n' "$heads" | sed -n 's/^\([A-Za-z0-9_]\{1,\}\) (head)$/\1/p')
[ -n "$alembic_head" ] || die "the image reports no Alembic head"
[ "$(printf '%s\n' "$alembic_head" | wc -l | tr -d ' ')" = 1 ] || die "the image reports more than one Alembic head"

# The production library gate (RUNBOOK.md §0): a release without it
# crash-loops api and dispatcher under RAVEN_SERVICE_AUTH_ENVIRONMENT=production.
# Same two probes as install_release.sh and RUNBOOK.md `library_gate_ready`.
gate_probe() {
  "$DOCKER" run --rm --network none --read-only --entrypoint grep "$app_ref" -qF "$1" "$2"
}
gate_probe 'def require_library_deployment_environment' /app/scr/integrations/library_access.py ||
  die "the image predates the production library gate (library_access.py)"
gate_probe 'require_library_deployment_environment()' /app/scr/integrations/raven_job_service.py ||
  die "the image predates the production library gate (raven_job_service.py)"

# --- 4. third-party images, by digest -------------------------------------
# Helpers are written to files first: a here-document inside $( ) is fragile
# in the bash 3.2 that macOS ships.
cat >"$work/vendor.py" <<'PY'
import re
import sys

text = open(sys.argv[1], encoding="utf-8").read()
ours = {"RAG_APP_IMAGE", "RAG_GATEWAY_IMAGE"}
pinned = re.compile(r"\$\{(RAG_[A-Z0-9_]+_IMAGE):-([a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64})\}")
found = {}
for line in text.splitlines():
    match = re.match(r"\s*image:\s*(\S.*)$", line)
    if not match:
        continue
    value = match.group(1).strip()
    own = re.fullmatch(r"\$\{(RAG_[A-Z0-9_]+_IMAGE):\?[^}]*\}", value)
    if own and own.group(1) in ours:
        continue
    pin = pinned.fullmatch(value)
    if pin is None:
        sys.exit(f"compose.yml image is neither ours nor a digest pin with a RAG_*_IMAGE override: {value}")
    variable, ref = pin.groups()
    if found.setdefault(variable, ref) != ref:
        sys.exit(f"{variable} has two different defaults")
if not found:
    sys.exit("compose.yml pins no third-party image")
for variable, ref in sorted(found.items()):
    name, digest = ref.split("@sha256:")
    repository, _, tag = name.rpartition(":")
    alias = f"localhost/rag-assistant-vendor/{repository.replace('/', '-')}:{tag}-{digest[:12]}"
    print(variable, ref, alias, sep="\t")
PY
vendor=$("$PYTHON" "$work/vendor.py" "$src/infrastructure/production/compose.yml") ||
  die "could not read the third-party images from compose.yml"

# The alias names the pin's manifest for the release platform, never the
# multi-platform index: an alias on the index is only as good as the platforms
# whose content happens to be in the local store, and a `docker load` of a
# bundle for another platform (or a concurrent build for it) re-points the
# shared alias, so `docker save --platform` then finds the alias "but it does
# not provide the specified platform" (the 2026-10-13 rehearsal, arm64 after
# amd64).  Pulling and tagging name@<platform manifest> makes the alias carry
# exactly the release platform.
cat >"$work/platform_manifest.py" <<'PY'
import json
import sys

pin, platform = sys.argv[1], sys.argv[2]
os_name, _, arch = platform.partition("/")
document = json.load(sys.stdin)
if "manifests" not in document:
    # A single-platform manifest: the pin is already the platform manifest.
    print(pin.split("@", 1)[1])
    sys.exit(0)
matches = [
    m["digest"] for m in document["manifests"]
    if (m.get("platform") or {}).get("os") == os_name
    and (m.get("platform") or {}).get("architecture") == arch
]
if len(matches) != 1:
    sys.exit(f"build_release: refused: {pin} lists {len(matches)} manifests for {platform}")
print(matches[0])
PY

aliases=
while IFS="$(printf '\t')" read -r variable ref alias; do
  [ -n "$variable" ] || continue
  platform_manifest=$("$DOCKER" buildx imagetools inspect --raw "$ref" </dev/null |
    "$PYTHON" "$work/platform_manifest.py" "$ref" "$platform") ||
    die "could not resolve the $platform manifest of $ref"
  case "$platform_manifest" in
    sha256:*) ;;
    *) die "unexpected platform manifest digest for $ref" ;;
  esac
  platform_ref="${ref%%@*}"
  platform_ref="${platform_ref%:*}@$platform_manifest"
  log "pulling $ref ($variable) for $platform as $platform_ref"
  "$DOCKER" pull --platform "$platform" "$platform_ref" </dev/null
  "$DOCKER" tag "$platform_ref" "$alias" </dev/null
  aliases="$aliases $alias"
done <<EOF
$vendor
EOF
[ -n "$aliases" ] || die "no third-party image was prepared"

# --- 5. one archive, the manifest, the files, the sums ---------------------
log "saving every image into images.tar"
# shellcheck disable=SC2086 # the aliases are space-free image references
"$DOCKER" save --platform "$platform" -o "$partial/images.tar" "$app_ref" "$gateway_ref" $aliases

app_image_id=$("$DOCKER" image inspect --format '{{.Id}}' "$app_ref")
gateway_image_id=$("$DOCKER" image inspect --format '{{.Id}}' "$gateway_ref")

cat >"$work/manifest.py" <<'PY'
"""Copy the server files, then write release-manifest.json and SHA256SUMS."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile

env = os.environ
bundle, source, docker = env["RELEASE_BUNDLE"], env["RELEASE_SOURCE"], env["RELEASE_DOCKER"]
platform = env["RELEASE_PLATFORM"]
os_name, _, arch = platform.partition("/")
vendor_lines = [line for line in env["RELEASE_VENDOR"].splitlines() if line.strip()]

# The files the server needs, and nothing else: no compose.build.yml (the
# server never builds), no source tree (the images carry the code).
SERVER_FILES = (
    "infrastructure/production/compose.yml",
    "infrastructure/production/RUNBOOK.md",
    "infrastructure/production/.env.production.example",
    "infrastructure/production/secrets.example",
    "tools/production/build_release.sh",
    "tools/production/install_release.sh",
    "tools/production/prepare_secrets.py",
    "tools/production/backup.sh",
    "tools/production/backup-lib.sh",
    "tools/production/restore.sh",
    # Release 2026-11-08: RUNBOOK §5.5 runs it from the installed release (it sources backup-lib.sh).
    "tools/production/qdrant_rebuild.sh",
    # 2026-11-10: the hourly log archive (RUNBOOK §13); it sources backup-lib.sh.
    "tools/production/archive_logs.sh",
    "infrastructure/production/systemd/rag-log-archive.service",
    "infrastructure/production/systemd/rag-log-archive.timer",
    # 2026-11-29: the Compose observability overlay and its operator tools (RUNBOOK "Observability").
    "infrastructure/production/observability",
    "tools/production/observability_up.sh",
    "tools/production/observability_runtime.py",
    "tools/production/observability_probe.py",
)
for relative in SERVER_FILES:
    origin = os.path.join(source, relative)
    target = os.path.join(bundle, "files", relative)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.isdir(origin):
        shutil.copytree(origin, target)
    else:
        shutil.copy2(origin, target)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def normalise(tag):
    # docker save writes short names; index annotations write full ones.
    for prefix in ("docker.io/library/", "docker.io/"):
        if tag.startswith(prefix):
            return tag[len(prefix):]
    return tag


archive = os.path.join(bundle, "images.tar")
config_by_tag, manifest_by_tag = {}, {}
with tarfile.open(archive) as tar:
    for entry in json.load(tar.extractfile("manifest.json")):
        config = re.search(r"([0-9a-f]{64})", entry["Config"]).group(1)
        for tag in entry.get("RepoTags") or []:
            config_by_tag[normalise(tag)] = "sha256:" + config
    try:
        index = json.load(tar.extractfile("index.json"))
    except KeyError:
        index = {"manifests": []}
    for descriptor in index.get("manifests", []):
        name = (descriptor.get("annotations") or {}).get("io.containerd.image.name")
        if name:
            manifest_by_tag[normalise(name)] = descriptor["digest"]


def in_archive(ref):
    if ref not in config_by_tag:
        sys.exit(f"build_release: refused: {ref} is not in images.tar")
    return config_by_tag[ref]


def raw(ref):
    out = subprocess.run(
        [docker, "buildx", "imagetools", "inspect", "--raw", ref],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def pinned_config(ref):
    """The config digest the pinned index lists for the release platform."""
    name = ref.split("@", 1)[0].rsplit(":", 1)[0]
    document = raw(ref)
    if "manifests" in document:
        matches = [
            m for m in document["manifests"]
            if (m.get("platform") or {}).get("os") == os_name
            and (m.get("platform") or {}).get("architecture") == arch
        ]
        if len(matches) != 1:
            sys.exit(f"build_release: refused: {ref} lists {len(matches)} manifests for {platform}")
        platform_manifest = matches[0]["digest"]
        document = raw(f"{name}@{platform_manifest}")
    else:
        platform_manifest = ref.split("@", 1)[1]
    return document["config"]["digest"], platform_manifest


# Every image in the archive must be built for the release platform: a
# shared local tag re-pointed by a build or `docker load` for another platform
# would otherwise ship an image the server cannot run.
with tarfile.open(archive) as tar:
    for entry in json.load(tar.extractfile("manifest.json")):
        config_document = json.load(tar.extractfile(entry["Config"]))
        found = f'{config_document.get("os")}/{config_document.get("architecture")}'
        if found != platform:
            names = ", ".join(entry.get("RepoTags") or [entry["Config"]])
            sys.exit(f"build_release: refused: {names} is {found}, not {platform}")

images = []
for role, variable, ref, host_id in (
    ("app", "RAG_APP_IMAGE", env["RELEASE_APP_REF"], env["RELEASE_APP_ID"]),
    ("gateway", "RAG_GATEWAY_IMAGE", env["RELEASE_GATEWAY_REF"], env["RELEASE_GATEWAY_ID"]),
):
    images.append({
        "role": role, "env": variable, "ref": ref,
        "config_digest": in_archive(ref), "manifest_digest": manifest_by_tag.get(ref),
        "build_host_image_id": host_id,
    })
for line in vendor_lines:
    variable, ref, alias = line.split("\t")
    config = in_archive(alias)
    expected, platform_manifest = pinned_config(ref)
    if config != expected:
        sys.exit(f"build_release: refused: {alias} has config {config}, but {ref} lists {expected} for {platform}")
    images.append({
        "role": "third_party", "env": variable, "ref": alias, "pinned": ref,
        "config_digest": config, "manifest_digest": manifest_by_tag.get(alias),
        "platform_manifest_digest": platform_manifest,
    })

files = []
for directory, subdirectories, names in os.walk(os.path.join(bundle, "files")):
    subdirectories.sort()
    for name in sorted(names):
        files.append(os.path.relpath(os.path.join(directory, name), bundle).replace(os.sep, "/"))

manifest = {
    "schema": "rag-assistant-release/1",
    "commit": env["RELEASE_COMMIT"],
    "commit_date": env["RELEASE_STAMP"],
    "created_at": env["RELEASE_CREATED_AT"],
    "platform": platform,
    "alembic_head": env["RELEASE_ALEMBIC_HEAD"],
    "library_gate_ready": True,
    "smoke": {"app": "offline_import_smoke_ok", "gateway": "gateway_import_smoke_ok"},
    "images_archive": {"path": "images.tar", "sha256": sha256_file(archive)},
    "images": images,
    "files": files,
}
if env.get("RELEASE_VERSION"):
    manifest["release_version"] = env["RELEASE_VERSION"]
with open(os.path.join(bundle, "release-manifest.json"), "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2, sort_keys=True)
    handle.write("\n")

with open(os.path.join(bundle, "SHA256SUMS"), "w", encoding="utf-8") as handle:
    for path in sorted(["images.tar", "release-manifest.json", *files]):
        handle.write(f"{sha256_file(os.path.join(bundle, path))}  {path}\n")
PY
RELEASE_BUNDLE="$partial" RELEASE_SOURCE="$src" RELEASE_DOCKER="$DOCKER" \
  RELEASE_VERSION="$release_version" RELEASE_PLATFORM="$platform" RELEASE_VENDOR="$vendor" RELEASE_COMMIT="$commit" \
  RELEASE_STAMP="$stamp" RELEASE_CREATED_AT="$created_at" RELEASE_ALEMBIC_HEAD="$alembic_head" \
  RELEASE_APP_REF="$app_ref" RELEASE_APP_ID="$app_image_id" \
  RELEASE_GATEWAY_REF="$gateway_ref" RELEASE_GATEWAY_ID="$gateway_image_id" \
  "$PYTHON" "$work/manifest.py"

mv "$partial" "$out"
completed=1
sums_digest=$("$PYTHON" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$out/SHA256SUMS")
log "release ready: $out"
log "  application image: $app_ref"
log "  gateway image:     $gateway_ref"
log "  alembic head:      $alembic_head"
log "  sha256(SHA256SUMS) = $sums_digest  <- compare this on the server before installing"
printf '%s\n' "$out"
