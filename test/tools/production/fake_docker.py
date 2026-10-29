"""A stand-in for the `docker` CLI that the release-script tests put on PATH.

It records every call in FAKE_DOCKER_LOG and keeps an image store in
FAKE_DOCKER_STATE (JSON), so build_release.sh and install_release.sh can run
end to end with no daemon, no network and no registry.  It implements only
the subcommands those two scripts use, and fails loudly on anything else.

Knobs (environment):
  FAKE_DOCKER_GATE=0      the library-gate grep fails
  FAKE_DOCKER_HEAD=<rev>  what `alembic heads` reports (default 20261019_head)
  FAKE_DOCKER_DB=<rev>    what the running mariadb-rag reports; unset = no database
  FAKE_DOCKER_CONTAINERD=1  inspect returns index/manifest IDs, not config IDs
  FAKE_DOCKER_BUILD_ARCH=<arch>  the architecture `build` produces, whatever
                          --platform asks (default: the requested one)

Pulls and saves are platform-aware: an index is inspected with `buildx` and
only its platform manifests can be pulled (a tag@index pin is refused, so an
alias can never sit on the multi-platform index), and `save --platform`
refuses an image whose config is for another platform, like Docker 29's
containerd store ("does not provide the specified platform").
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _load() -> dict:
    path = os.environ["FAKE_DOCKER_STATE"]
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    return {"images": {}, "configs": {}, "manifests": {}}


def _save(state: dict) -> None:
    with open(os.environ["FAKE_DOCKER_STATE"], "w", encoding="utf-8") as handle:
        json.dump(state, handle)


def _pinned_config(ref: str) -> str:
    return "sha256:" + _sha("config" + ref.split("@sha256:")[1])


def _pinned_manifest(ref: str) -> str:
    return "sha256:" + _sha("manifest" + ref.split("@sha256:")[1])


def _option_value(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def main(argv: list[str]) -> int:
    with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(argv) + "\n")
    state = _load()
    images: dict[str, str] = state["images"]
    configs: dict[str, dict] = state.setdefault("configs", {})
    manifests: dict[str, str] = state.setdefault("manifests", {})
    indexes: dict[str, str] = state.setdefault("indexes", {})
    containerd = os.environ.get("FAKE_DOCKER_CONTAINERD") == "1"
    command = argv[0]

    if command == "build":
        tag = _option_value(argv, "--tag")
        os_name, _, arch = _option_value(argv, "--platform").partition("/")
        arch = os.environ.get("FAKE_DOCKER_BUILD_ARCH", arch)
        config = "sha256:" + _sha("build" + tag + arch)
        if containerd:
            manifest = "sha256:" + _sha("platform-manifest" + config)
            manifests[manifest] = config
            # Provenance defaults on; SBOM does not. Attestations wrap the
            # single platform manifest in a different root index descriptor.
            if "--provenance=false" not in argv or "--sbom=true" in argv:
                index = "sha256:" + _sha("attestation-index" + manifest)
                indexes[index] = manifest
                images[tag] = index
            else:
                images[tag] = manifest
        else:
            images[tag] = config
        configs[config] = {"os": os_name, "architecture": arch}
        _save(state)
        return 0

    if command == "pull":
        ref = argv[-1]
        digest = ref.split("@", 1)[1]
        if ":" in ref.split("@", 1)[0].rsplit("/", 1)[-1] or digest not in manifests:
            print(f"fake docker: pull a platform manifest the index listed, not {ref}", file=sys.stderr)
            return 1
        images[ref] = digest if containerd else manifests[digest]
        _save(state)
        return 0

    if command == "tag":
        source, target = argv[1], argv[2]
        images[target] = images[source]
        _save(state)
        return 0

    if command == "image" and argv[1] == "inspect":
        ref = argv[-1]
        if ref not in images:
            print(f"Error: No such image: {ref}", file=sys.stderr)
            return 1
        print(images[ref])
        return 0

    if command == "buildx":
        ref = argv[-1]
        name, digest = ref.split("@")
        if ":" in name.rsplit("/", 1)[-1]:
            amd64, arm64 = _pinned_manifest(ref), "sha256:" + _sha("arm" + digest)
            for manifest, arch, config in (
                (amd64, "amd64", _pinned_config(ref)),
                (arm64, "arm64", "sha256:" + _sha("armconfig" + digest)),
            ):
                manifests[manifest] = config
                configs[config] = {"os": "linux", "architecture": arch}
            _save(state)
            print(json.dumps({"manifests": [
                {"digest": amd64, "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": "sha256:" + _sha("attestation" + digest), "platform": {"os": "unknown", "architecture": "unknown"}},
                {"digest": arm64, "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}},
            ]}))
        else:
            # A platform manifest the index listed.
            if digest not in manifests:
                return 1
            print(json.dumps({"config": {"digest": manifests[digest]}}))
        return 0

    if command == "save":
        output = _option_value(argv, "-o")
        platform = _option_value(argv, "--platform")
        refs = [arg for arg in argv[1:] if not arg.startswith("-") and arg not in {output, platform}]
        entries, blobs, descriptors = [], {}, []
        for ref in refs:
            image = images[ref]
            manifest = indexes.get(image, image)
            config = manifests.get(manifest, manifest)
            if containerd:
                descriptors.append({
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": manifest,
                    "annotations": {"io.containerd.image.name": ref},
                })
            document = configs[config]
            hex_digest = config.split(":", 1)[1]
            entries.append({"Config": f"blobs/sha256/{hex_digest}", "RepoTags": [ref], "Layers": []})
            blobs[f"blobs/sha256/{hex_digest}"] = json.dumps(document).encode()
        blobs["manifest.json"] = json.dumps(entries).encode()
        if containerd:
            blobs["index.json"] = json.dumps({"schemaVersion": 2, "manifests": descriptors}).encode()
        with tarfile.open(output, "w") as tar:
            for name, payload in blobs.items():
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        return 0

    if command == "load":
        archive = _option_value(argv, "-i")
        with tarfile.open(archive) as tar:
            descriptor_by_tag = {}
            if containerd:
                descriptor_by_tag = {
                    item["annotations"]["io.containerd.image.name"]: item["digest"]
                    for item in json.load(tar.extractfile("index.json"))["manifests"]
                }
            for entry in json.load(tar.extractfile("manifest.json")):
                config = "sha256:" + entry["Config"].rsplit("/", 1)[1]
                for tag in entry["RepoTags"]:
                    images[tag] = descriptor_by_tag.get(tag, config)
                    print(f"Loaded image: {tag}")
        _save(state)
        return 0

    if command == "compose":
        if argv[-3:] != ["config", "--format", "json"]:
            return 64
        artifact = os.environ.get("FAKE_DOCKER_SEMANTIC_BINDING_SOURCE", os.environ.get("FAKE_DOCKER_SEMANTIC_ARTIFACT", ""))
        print(json.dumps({"services": {"library-worker": {"volumes": [{"type": "bind", "source": artifact, "target": "/run/rag-public/bge-m3-tokenizer.json", "read_only": True}]}}}))
        return 0

    if command == "run":
        image_index = argv.index("--entrypoint") + 2
        entrypoint, image = argv[image_index - 1], argv[image_index]
        if image not in images:
            print(f"Unable to find image '{image}' locally", file=sys.stderr)
            return 125
        rest = argv[image_index + 1:]
        if entrypoint == "grep":
            return 0 if os.environ.get("FAKE_DOCKER_GATE", "1") == "1" else 1
        if entrypoint == "alembic" and rest == ["heads"]:
            print(f"{os.environ.get('FAKE_DOCKER_HEAD', '20261019_head')} (head)")
            return 0
        if entrypoint == "python":
            if rest[:2] == ["-m", "tools.production.semantic_preflight"]:
                if "--binding-only" in rest:
                    import importlib.util
                    source_root = Path(__file__).resolve().parents[3]
                    source = source_root / "tools/production/semantic_preflight.py"
                    # Model the image's /app module root explicitly. A standalone
                    # fake Docker process otherwise sees only test/tools/production.
                    # No inherited PYTHONPATH or pytest process imports are needed.
                    original_path = list(sys.path)
                    try:
                        sys.path.insert(0, str(source_root))
                        spec = importlib.util.spec_from_file_location("release_fixture_semantic_gate", source)
                        gate = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(gate)
                    finally:
                        sys.path[:] = original_path
                    try:
                        config = json.load(sys.stdin)
                        report = gate.check_binding(config, rest[rest.index("--artifact") + 1])
                    except Exception:
                        return 2
                    print(json.dumps(report))
                    return 0
                if "--check-only" in rest:
                    # Fixture image gate only. Real tokenizer/graph coverage
                    # lives in test_semantic_preflight with the pinned artifact.
                    return 0 if os.environ.get("FAKE_DOCKER_SEMANTIC_READY", "1") == "1" else 2
                return 64
            program = rest[-1]
            print("offline_import_smoke_ok" if "scr.main" in program else "gateway_import_smoke_ok")
            return 0
        return 2

    if command == "ps":
        if "FAKE_DOCKER_DB" in os.environ:
            print("0123456789ab")
        return 0

    if command == "exec":
        if "FAKE_DOCKER_DB" not in os.environ:
            return 1
        print(os.environ["FAKE_DOCKER_DB"])
        return 0

    print(f"fake docker: unsupported command {argv}", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
