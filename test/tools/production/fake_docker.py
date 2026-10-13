"""A stand-in for the `docker` CLI that the release-script tests put on PATH.

It records every call in FAKE_DOCKER_LOG and keeps an image store in
FAKE_DOCKER_STATE (JSON), so build_release.sh and install_release.sh can run
end to end with no daemon, no network and no registry.  It implements only
the subcommands those two scripts use, and fails loudly on anything else.

Knobs (environment):
  FAKE_DOCKER_GATE=0      the library-gate grep fails
  FAKE_DOCKER_HEAD=<rev>  what `alembic heads` reports (default 20261019_head)
  FAKE_DOCKER_DB=<rev>    what the running mariadb-rag reports; unset = no database
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _load() -> dict:
    path = os.environ["FAKE_DOCKER_STATE"]
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    return {"images": {}}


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
    command = argv[0]

    if command == "build":
        tag = _option_value(argv, "--tag")
        images[tag] = "sha256:" + _sha("build" + tag)
        _save(state)
        return 0

    if command == "pull":
        ref = argv[-1]
        images[ref] = _pinned_config(ref)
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
            print(json.dumps({"manifests": [
                {"digest": _pinned_manifest(ref), "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": "sha256:" + _sha("arm" + digest), "platform": {"os": "linux", "architecture": "arm64"}},
            ]}))
        else:
            # A platform manifest: find the pin it came from.
            for known in images:
                if "@sha256:" in known and _pinned_manifest(known) == digest:
                    print(json.dumps({"config": {"digest": _pinned_config(known)}}))
                    return 0
            return 1
        return 0

    if command == "save":
        output = _option_value(argv, "-o")
        refs = [arg for arg in argv[1:] if not arg.startswith("-") and arg not in {output, _option_value(argv, "--platform")}]
        entries = []
        for ref in refs:
            config = images[ref].split(":", 1)[1]
            entries.append({"Config": f"blobs/sha256/{config}", "RepoTags": [ref], "Layers": []})
        payload = json.dumps(entries).encode()
        with tarfile.open(output, "w") as tar:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        return 0

    if command == "load":
        archive = _option_value(argv, "-i")
        with tarfile.open(archive) as tar:
            for entry in json.load(tar.extractfile("manifest.json")):
                config = "sha256:" + entry["Config"].rsplit("/", 1)[1]
                for tag in entry["RepoTags"]:
                    images[tag] = config
                    print(f"Loaded image: {tag}")
        _save(state)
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
