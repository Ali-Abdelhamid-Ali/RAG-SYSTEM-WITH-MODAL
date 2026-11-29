#!/usr/bin/env bash
# Install (and optionally activate) one release on the production server (M13 P2).
#
#   install_release.sh <bundle-dir> --expect-sums-sha256 <hex> [--root /opt/rag-assistant] [--activate --semantic-tokenizer <absolute-public-file>]
#   install_release.sh <root>/releases/<commit> --activate --semantic-tokenizer <absolute-public-file>
#
# <bundle-dir> is a release-<commit>/ directory made by build_release.sh and
# copied to the server.  <hex> is the sha256(SHA256SUMS) that build_release.sh
# printed on the build machine: the bundle's own sums only prove the files
# agree with each other, this value proves they are the ones that were built.
# RUNBOOK.md §2.2 checks this script against SHA256SUMS before running it.
# Without --activate this script:
#
#   1. refuses unless sha256(SHA256SUMS) is <hex>, then verifies SHA256SUMS:
#      every file it lists has that digest, and every file in the bundle is
#      listed (no symlink, no absolute or `..` path);
#   2. checks release-manifest.json against the bundle (schema, commit,
#      images.tar digest, each third-party alias against the pin in the
#      bundle's compose.yml);
#   3. refuses an images.tar whose tags are not exactly the manifest's
#      images, and a manifest tag that already names a different image on
#      this server: `docker load` would retag it silently;
#   4. copies the server files into <root>/releases/<commit>/ through a
#      staging directory, writes infrastructure/production/release.env (the
#      image tags compose.yml reads; RUNBOOK.md `dc` loads it after
#      .env.production) and INSTALLED.sha256, and makes the copy read-only;
#   5. `docker load`s images.tar and checks that every image the manifest
#      names is present with the manifest's digest;
#   6. appends the image IDs to <root>/ops/image-ids.txt (the rollback
#      record), once, when it installs the release.
# Run again on a bundle that is already installed, it re-verifies the
# installed copy against its INSTALLED.sha256 before going any further.
#
# It never builds, pulls or pushes an image, never starts or stops a
# container, never touches <root>/current, and never deletes anything.
#
# --activate additionally runs the preflight and only then repoints the
# <root>/current symlink (atomically) at the release:
#   * library_gate_ready: the application image carries the production library
#     gate (the same two probes as RUNBOOK.md §2.7 and build_release.sh);
#   * the image's single Alembic head is the manifest's alembic_head;
#   * the running mariadb-rag of the rag-assistant project is at exactly that
#     revision (run the migration of RUNBOOK.md §2.6 first, with `dcr`).
# Any failure leaves <root>/current where it was.  Starting the stack stays a
# separate, explicit step (RUNBOOK.md §2.7: `library_gate_ready && dc up -d`).
set -Eeuo pipefail
umask 027

DOCKER=${DOCKER:-docker}
PYTHON=${PYTHON:-python3}
# The Compose project name, `name:` in infrastructure/production/compose.yml.
PROJECT=rag-assistant

root=/opt/rag-assistant
activate=0
source_dir=
expect_sums=
semantic_tokenizer=

log() { printf 'install_release: %s\n' "$*" >&2; }
die() { printf 'install_release: refused: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --root) [ $# -ge 2 ] || die "--root needs a directory"; root=$2; shift 2 ;;
    --activate) activate=1; shift ;;
    --semantic-tokenizer) [ $# -ge 2 ] || die "--semantic-tokenizer needs the configured public artifact path"; semantic_tokenizer=$2; shift 2 ;;
    --expect-sums-sha256)
      [ $# -ge 2 ] || die "--expect-sums-sha256 needs the digest build_release.sh printed"
      expect_sums=$2; shift 2 ;;
    -h | --help) usage; exit 0 ;;
    -*) die "unknown option $1" ;;
    *) [ -z "$source_dir" ] || die "exactly one bundle or release directory"; source_dir=$1; shift ;;
  esac
done
[ -n "$source_dir" ] || { usage >&2; die "name the bundle directory"; }
[ -d "$source_dir" ] || die "$source_dir is not a directory"
[ -d "$root" ] || die "$root does not exist (RUNBOOK.md §2.1 creates it)"
source_dir=$(cd "$source_dir" && pwd -P)
root=$(cd "$root" && pwd -P)

if [ -f "$source_dir/images.tar" ]; then
  mode=bundle
  sums=SHA256SUMS
  case "$expect_sums" in
    "") die "a bundle needs --expect-sums-sha256 <the sha256(SHA256SUMS) build_release.sh printed> (RUNBOOK.md §2.2)" ;;
    *[!0-9a-f]*) die "--expect-sums-sha256 must be 64 lowercase hex digits" ;;
  esac
  [ ${#expect_sums} -eq 64 ] || die "--expect-sums-sha256 must be 64 lowercase hex digits"
  if ! { [ -f "$source_dir/SHA256SUMS" ] && [ ! -L "$source_dir/SHA256SUMS" ]; }; then
    die "$source_dir has no SHA256SUMS"
  fi
  actual_sums=$("$PYTHON" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' \
    "$source_dir/SHA256SUMS") || die "could not read SHA256SUMS"
  [ "$actual_sums" = "$expect_sums" ] ||
    die "sha256(SHA256SUMS) is $actual_sums, not the $expect_sums build_release.sh printed: this is not the bundle that was built"
elif [ -f "$source_dir/INSTALLED.sha256" ]; then
  mode=installed
  sums=INSTALLED.sha256
  [ "$activate" -eq 1 ] || die "$source_dir is already installed; pass --activate to switch to it"
  [ -z "$expect_sums" ] || die "--expect-sums-sha256 is for a bundle; an installed release is checked against its INSTALLED.sha256"
else
  die "$source_dir is neither a release bundle (images.tar) nor an installed release (INSTALLED.sha256)"
fi

# --- 1+2. integrity: every file listed, every listed file intact -----------
# verify_release <dir> <sums> <bundle|installed> prints: commit, alembic_head,
# then one `image` line per image.
verify_release() {
  # shellcheck disable=SC2016 # a Python program; the shell must not expand it
  "$PYTHON" -c '
import hashlib, json, os, re, sys

directory, sums_name, mode = sys.argv[1], sys.argv[2], sys.argv[3]
def fail(message):
    sys.exit("install_release: refused: " + message)
def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()

listed = {}
with open(os.path.join(directory, sums_name), encoding="utf-8") as handle:
    for number, line in enumerate(handle, 1):
        match = re.fullmatch(r"([0-9a-f]{64})  (\S+)\n?", line)
        if not match:
            fail(f"{sums_name} line {number} is malformed")
        digest, path = match.groups()
        parts = path.split("/")
        if path.startswith("/") or ".." in parts or "" in parts or path in listed:
            fail(f"{sums_name} lists an unsafe or repeated path: {path}")
        listed[path] = digest
present = set()
for current, subdirectories, names in os.walk(directory):
    for name in subdirectories + names:
        full = os.path.join(current, name)
        if os.path.islink(full):
            fail(f"symlink in the release: {os.path.relpath(full, directory)}")
    for name in names:
        present.add(os.path.relpath(os.path.join(current, name), directory).replace(os.sep, "/"))
present.discard(sums_name)
if mode == "installed":
    present.discard("SHA256SUMS")  # the bundle sums, kept for reference
if present != set(listed):
    fail("files and checksums disagree; unlisted: %s; missing: %s"
         % (sorted(present - set(listed)), sorted(set(listed) - present)))
for path, digest in sorted(listed.items()):
    if sha256_file(os.path.join(directory, path)) != digest:
        fail(f"checksum mismatch: {path}")

manifest = json.load(open(os.path.join(directory, "release-manifest.json"), encoding="utf-8"))
if manifest.get("schema") != "rag-assistant-release/1":
    fail("unknown manifest schema")
commit = manifest.get("commit", "")
if not re.fullmatch(r"[0-9a-f]{40}", commit):
    fail("manifest commit is not a 40-hex commit id")
platform = manifest.get("platform", "")
if platform not in ("linux/amd64", "linux/arm64"):
    fail("manifest platform is unsupported")
version = manifest.get("release_version")
if version is not None and (not isinstance(version, str) or not re.fullmatch(
        r"mvp-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc[1-9][0-9]*)?", version)):
    fail("manifest release_version is malformed")
expected_name = ("release-" if mode == "bundle" else "") + commit
if os.path.basename(directory) != expected_name:
    fail(f"directory name is not {expected_name}")
if mode == "bundle" and manifest["images_archive"]["sha256"] != listed.get("images.tar"):
    fail("images.tar digest differs from the manifest")
head = manifest.get("alembic_head", "")
if not re.fullmatch(r"[A-Za-z0-9_]+", head):
    fail("manifest alembic_head is malformed")
if manifest.get("library_gate_ready") is not True:
    fail("the manifest does not record the production library gate")
roles = [image["role"] for image in manifest["images"]]
if roles.count("app") != 1 or roles.count("gateway") != 1 or "third_party" not in roles:
    fail("the manifest must name one app, one gateway and the third-party images")
compose_path = os.path.join(
    directory, ("files/" if mode == "bundle" else "") + "infrastructure/production/compose.yml"
)
with open(compose_path, encoding="utf-8") as handle:
    compose = handle.read()
seen_env, seen_ref = set(), set()
for image in manifest["images"]:
    env, ref = image.get("env", ""), image.get("ref", "")
    if env in seen_env or ref in seen_ref:
        fail(f"the manifest names {env} or {ref} twice")
    seen_env.add(env)
    seen_ref.add(ref)
    role = image["role"]
    if role in ("app", "gateway"):
        if version is not None:
            expected = f"rag-assistant-{role}:{version}-{commit[:12]}-{platform.split(chr(47))[1]}"
            if ref != expected:
                fail(f"the {role} image tag disagrees with version, commit or platform: {ref}")
        elif not re.fullmatch(r"rag-assistant-" + role + r":[0-9]{4}\.[0-9]{2}\.[0-9]{2}-" + commit[:12], ref):
            fail(f"the {role} image is not a legacy release tag: {ref}")
        continue
    # A third-party image is the local alias of the reviewed digest pin that
    # the compose.yml of this release carries as the default of its variable.
    pinned = image.get("pinned", "")
    match = re.fullmatch(r"([a-z0-9][a-z0-9._/-]*):([A-Za-z0-9._-]+)@sha256:([0-9a-f]{64})", pinned)
    if match is None or "${%s:-%s}" % (env, pinned) not in compose:
        fail(f"{env} pin {pinned!r} is not the default compose.yml pins")
    repository, tag, digest = match.groups()
    flat = repository.replace("/", "-")
    alias = f"localhost/rag-assistant-vendor/{flat}:{tag}-{digest[:12]}"
    if ref != alias:
        fail(f"{env} is {ref}, not the alias of its pin ({alias})")
for line in manifest.get("files", []):
    # The bundle keeps the server files under files/; an installed release
    # holds them at its root.
    installed = line[len("files/"):] if mode == "installed" and line.startswith("files/") else line
    if installed not in listed:
        fail(f"manifest file {line} is not in {sums_name}")
print("commit", commit, sep="\t")
print("alembic_head", head, sep="\t")
for image in manifest["images"]:
    env, ref = image["env"], image["ref"]
    if not re.fullmatch(r"RAG_[A-Z0-9_]+_IMAGE", env) or not re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*", ref):
        fail(f"manifest image entry is malformed: {env} {ref}")
    for key in ("config_digest", "manifest_digest"):
        value = image.get(key)
        if value is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            fail(f"manifest {key} is malformed for {ref}")
    print("image", image["role"], env, ref, image["config_digest"], image.get("manifest_digest") or "-", sep="\t")
' "$1" "$2" "$3"
}
verified=$(verify_release "$source_dir" "$sums" "$mode") || exit 1
log "checksums verified ($sums)"

commit=
alembic_head=
app_ref=
images=
tab=$(printf '\t')
while IFS="$tab" read -r kind a b c d e; do
  case "$kind" in
    commit) commit=$a ;;
    alembic_head) alembic_head=$a ;;
    image)
      images="$images$a$tab$b$tab$c$tab$d$tab$e
"
      if [ "$a" = app ]; then app_ref=$c; fi ;;
  esac
done <<EOF
$verified
EOF
if ! { [ -n "$commit" ] && [ -n "$alembic_head" ] && [ -n "$app_ref" ]; }; then
  die "could not read the manifest"
fi

release="$root/releases/$commit"

images_present() {
  # Every manifest image is present locally with the manifest's digest.  The
  # classic image store reports the config digest as the image ID, the
  # containerd store the manifest digest; either one is accepted.
  local role variable ref config manifest id
  while IFS="$tab" read -r role variable ref config manifest; do
    [ -n "$role" ] || continue
    id=$("$DOCKER" image inspect --format '{{.Id}}' "$ref" 2>/dev/null) || return 1
    if [ "$id" != "$config" ] && [ "$id" != "$manifest" ]; then
      log "$ref is present with ID $id, but the manifest says $config"
      return 1
    fi
  done <<EOF
$images
EOF
}

# Before any `docker load`: the archive carries exactly the manifest's tags
# (load retags whatever tag the archive names, without asking), and no tag the
# manifest names already belongs to a different image on this server.
archive_tags_are_the_manifest() {
  local refs
  refs=$(printf '%s\n' "$images" | cut -f3)
  "$PYTHON" -c '
import json, sys, tarfile

archive, expected = sys.argv[1], {ref for ref in sys.argv[2].split("\n") if ref}
with open(sys.argv[3], encoding="utf-8") as handle:
    platform = json.load(handle)["platform"]
def fail(message):
    sys.exit("install_release: refused: " + message)
def normalise(tag):
    # docker save writes short names; index annotations write full ones.
    for prefix in ("docker.io/library/", "docker.io/"):
        if tag.startswith(prefix):
            return tag[len(prefix):]
    return tag
tags = set()
try:
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
        if "manifest.json" not in names and "index.json" not in names:
            fail("images.tar has neither manifest.json nor index.json")
        if "manifest.json" in names:
            for entry in json.load(tar.extractfile("manifest.json")):
                tags.update(normalise(tag) for tag in entry.get("RepoTags") or [])
        if "index.json" in names:
            for descriptor in json.load(tar.extractfile("index.json")).get("manifests", []):
                name = (descriptor.get("annotations") or {}).get("io.containerd.image.name")
                if name:
                    tags.add(normalise(name))
except (OSError, tarfile.TarError, ValueError, AttributeError, TypeError) as error:
    fail(f"images.tar cannot be read: {type(error).__name__}")
if tags != expected:
    fail("images.tar tags are not the manifest images; extra: %s; missing: %s"
         % (sorted(tags - expected), sorted(expected - tags)))
try:
    with tarfile.open(archive) as tar:
        for entry in json.load(tar.extractfile("manifest.json")):
            config = json.load(tar.extractfile(entry["Config"]))
            if config.get("os", "") + "/" + config.get("architecture", "") != platform:
                fail("images.tar contains an image for a different platform")
except (OSError, tarfile.TarError, ValueError, KeyError, TypeError) as error:
    fail(f"images.tar platform cannot be verified: {type(error).__name__}")
' "$source_dir/images.tar" "$refs" "$source_dir/release-manifest.json"
}

no_tag_names_another_image() {
  local role variable ref config manifest id
  while IFS="$tab" read -r role variable ref config manifest; do
    [ -n "$role" ] || continue
    id=$("$DOCKER" image inspect --format '{{.Id}}' "$ref" 2>/dev/null </dev/null) || continue
    if [ "$id" != "$config" ] && [ "$id" != "$manifest" ]; then
      log "$ref already names image $id on this server, but the manifest says $config"
      return 1
    fi
  done <<EOF
$images
EOF
}

check_before_load() {
  archive_tags_are_the_manifest || exit 1
  no_tag_names_another_image ||
    die "loading would retag an image this server already has; nothing was loaded"
}

load_images() {
  log "loading images.tar"
  "$DOCKER" load -i "$source_dir/images.tar" >&2
}

# --- 3+4+5+6. install ------------------------------------------------------
if [ "$mode" = bundle ]; then
  if [ -e "$release" ]; then
    cmp -s "$source_dir/release-manifest.json" "$release/release-manifest.json" ||
      die "$release exists with a different manifest; it is never overwritten"
    # The installed copy is what `dcr` reads (release.env, compose.yml): it
    # must still be the copy that was installed, exactly as on a rollback.
    verify_release "$release" INSTALLED.sha256 installed >/dev/null || exit 1
    log "$release is already installed and intact"
    if ! images_present; then
      log "an image of $commit is missing locally"
      check_before_load
      load_images
      images_present || die "an image is missing or differs after docker load"
    fi
  else
    staging="$root/releases/.incoming-$commit"
    [ ! -e "$staging" ] || die "$staging is left from an interrupted install; inspect it and remove it by hand"
    check_before_load
    mkdir -p "$root/releases" "$root/ops"
    mkdir -m 0750 "$staging"
    cp -R "$source_dir/files/." "$staging/"
    cp "$source_dir/release-manifest.json" "$source_dir/SHA256SUMS" "$staging/"
    {
      printf '# Written by tools/production/install_release.sh for release %s.\n' "$commit"
      # shellcheck disable=SC2016 # literal backticks, written as text
      printf '# Read by RUNBOOK.md `dc` after .env.production; do not edit.\n'
      while IFS="$tab" read -r role variable ref config manifest; do
        [ -n "$role" ] || continue
        printf '%s=%s\n' "$variable" "$ref"
      done <<EOF
$images
EOF
    } >"$staging/infrastructure/production/release.env"
    "$PYTHON" -c '
import hashlib, os, sys
directory = sys.argv[1]
lines = []
for current, subdirectories, names in os.walk(directory):
    subdirectories.sort()
    for name in sorted(names):
        path = os.path.relpath(os.path.join(current, name), directory).replace(os.sep, "/")
        if path in ("INSTALLED.sha256", "SHA256SUMS"):
            continue
        with open(os.path.join(current, name), "rb") as handle:
            lines.append(f"{hashlib.sha256(handle.read()).hexdigest()}  {path}\n")
with open(os.path.join(directory, "INSTALLED.sha256"), "w", encoding="utf-8") as handle:
    handle.writelines(sorted(lines, key=lambda line: line[66:]))
' "$staging"

    load_images
    images_present || die "an image is missing or differs after docker load (the staging copy is at $staging)"

    mv "$staging" "$release"
    chmod -R a-w "$release"
    # 2026-11-29: the observability containers run as UID 10001 and read their configuration
    # through bind mounts; these files hold no secret (secrets come through Docker secrets).
    if [ -d "$release/infrastructure/production/observability" ]; then
      chmod -R a+rX "$release/infrastructure/production/observability"
    fi
    if [ -f "$release/tools/production/observability_probe.py" ]; then
      chmod a+r "$release/tools/production/observability_probe.py"
    fi
    log "installed $release"
    # The rollback record (RUNBOOK.md §6): one row per image, written only by
    # the run that installed the release, so a re-run adds nothing.
    stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    while IFS="$tab" read -r role variable ref config manifest; do
      [ -n "$role" ] || continue
      id=$("$DOCKER" image inspect --format '{{.Id}}' "$ref")
      printf '%s\t%s\t%s\t%s\t%s\n' "$stamp" "$commit" "$variable" "$ref" "$id" >>"$root/ops/image-ids.txt"
    done <<EOF
$images
EOF
  fi
else
  [ "$source_dir" = "$release" ] || die "an installed release must be activated from $release"
  images_present || die "an image of $commit is missing locally; install its bundle again (RUNBOOK.md §6)"
fi

if [ "$activate" -ne 1 ]; then
  log "not activated: $root/current is unchanged"
  log "next: migrate with dcr $release (RUNBOOK.md §2.6), then: install_release.sh $release --activate"
  printf '%s\n' "$release"
  exit 0
fi

# Public tokenizer verification runs without DB credentials or networking, before activation.
if ! { [ -n "$semantic_tokenizer" ] && [[ "$semantic_tokenizer" = /* ]] && [ -f "$semantic_tokenizer" ] && [ ! -L "$semantic_tokenizer" ]; }; then
  die "activation requires --semantic-tokenizer with the configured absolute public file"
fi
# Bind CLI artifact to the release's effective Compose mount, not a different valid file.
# Full resolved config travels through stdin only; no env/config JSON reaches logs.
"$DOCKER" compose --env-file "$root/config/.env.production" \
  --env-file "$release/infrastructure/production/release.env" \
  -f "$release/infrastructure/production/compose.yml" config --format json 2>/dev/null | \
  "$DOCKER" run --rm -i --network none --read-only --entrypoint python "$app_ref" \
  -m tools.production.semantic_preflight --binding-only --artifact "$semantic_tokenizer" 2>/dev/null || die "effective Compose tokenizer binding failed"
"$DOCKER" run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  --mount "type=bind,src=$semantic_tokenizer,dst=/run/rag-public/bge-m3-tokenizer.json,readonly" \
  --entrypoint python "$app_ref" -m tools.production.semantic_preflight --check-only || die "semantic artifact/graph gate failed"

# --- preflight -------------------------------------------------------------
library_gate_ready() {
  "$DOCKER" run --rm --network none --read-only --entrypoint grep "$app_ref" \
    -qF 'def require_library_deployment_environment' /app/scr/integrations/library_access.py &&
    "$DOCKER" run --rm --network none --read-only --entrypoint grep "$app_ref" \
      -qF 'require_library_deployment_environment()' /app/scr/integrations/raven_job_service.py
}
library_gate_ready || die "library_gate_ready: $app_ref predates the production library gate (RUNBOOK.md §0)"
log "library_gate_ready: ok"

image_heads=$("$DOCKER" run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  --entrypoint alembic "$app_ref" heads)
image_head=$(printf '%s\n' "$image_heads" | sed -n 's/^\([A-Za-z0-9_]\{1,\}\) (head)$/\1/p')
[ "$image_head" = "$alembic_head" ] ||
  die "the image's Alembic head ($image_head) is not the manifest's ($alembic_head)"

database=$("$DOCKER" ps -q \
  --filter "label=com.docker.compose.project=$PROJECT" \
  --filter "label=com.docker.compose.service=mariadb-rag" \
  --filter "status=running")
[ -n "$database" ] || die "mariadb-rag of project $PROJECT is not running; start it and migrate first (RUNBOOK.md §2.5, §2.6)"
[ "$(printf '%s\n' "$database" | wc -l | tr -d ' ')" = 1 ] || die "more than one running mariadb-rag in project $PROJECT"
# Same password-file prelude as backup-lib.sh; never an environment/argv secret.
read -r -d '' MARIADB_REVISION_SCRIPT <<'SH' || true
set -eu
umask 077
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
trap 'exit 130' HUP INT TERM
pw=$(cat /run/secrets/mariadb_root_password)
case "$pw" in
  ''|*[!A-Za-z0-9_.~+/=-]*) echo "the root password file is empty or has a character the option file cannot carry" >&2; exit 3 ;;
esac
printf '[client]\nuser=root\npassword="%s"\n' "$pw" > "$d/client.cnf"
pw=
test -n "${MARIADB_DATABASE:-}" || { echo "MARIADB_DATABASE is not set in the container" >&2; exit 3; }
mariadb --defaults-extra-file="$d/client.cnf" -N -B \
  -e "SELECT version_num FROM \`$MARIADB_DATABASE\`.rag_alembic_version"
SH
revision=$("$DOCKER" exec "$database" sh -c "$MARIADB_REVISION_SCRIPT") ||
  die "could not read rag_alembic_version; migrate first (RUNBOOK.md §2.6)"

[ "$revision" = "$alembic_head" ] ||
  die "the database is at '${revision}', the release needs '$alembic_head': migrate (RUNBOOK.md §2.6) or restore (§6) first"
log "alembic head: database and release agree on $alembic_head"

# --- activate: one atomic rename of a fresh symlink ------------------------
if [ -e "$root/current" ] && [ ! -L "$root/current" ]; then
  die "$root/current exists and is not a symlink; it is never replaced"
fi
previous=$(readlink "$root/current" 2>/dev/null || printf 'none')
"$PYTHON" -c '
import os, sys
root, target = sys.argv[1], sys.argv[2]
link = os.path.join(root, ".current.%d" % os.getpid())
os.symlink(target, link)
os.replace(link, os.path.join(root, "current"))
' "$root" "$release"
mkdir -p "$root/ops"
printf '%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$previous" "$release" >>"$root/ops/activations.log"
log "activated: $root/current -> $release (was: $previous)"
log "next: library_gate_ready && dc up -d (RUNBOOK.md §2.7)"
printf '%s\n' "$release"
