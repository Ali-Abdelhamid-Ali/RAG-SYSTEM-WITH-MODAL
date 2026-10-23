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
                    except Exception:  # noqa: BLE001 -- fixture gate models a content-free refusal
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



def dr_main(argv: list[str]) -> int:
    """Offline SQL/Qdrant/originals drill with a durable fake daemon state."""
    import base64
    import re
    with open(os.environ['FAKE_DOCKER_LOG'], 'a') as stream:
        stream.write(json.dumps(argv) + '\n')
    path = Path(os.environ['FAKE_DOCKER_DR_STATE'])
    state = json.loads(path.read_text())
    def save():
        path.write_text(json.dumps(state))
    def emit(value):
        print(value)
    if argv[:2] == ['volume', 'inspect']:
        return 0 if argv[2] in state['volumes'] else 1
    if argv[0] == 'run':
        spec = argv[argv.index('-v') + 1]
        volume, _, target = spec.partition(':')
        files = state['volumes'].setdefault(volume, {})
        if 'tar' in argv:
            if '-czf' in argv:
                output = io.BytesIO()
                with tarfile.open(fileobj=output, mode='w:gz') as tar:
                    for name, data in files.items():
                        raw = base64.b64decode(data)
                        info = tarfile.TarInfo('./' + name)
                        info.size = len(raw)
                        tar.addfile(info, io.BytesIO(raw))
                sys.stdout.buffer.write(output.getvalue())
            else:
                with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode='r:gz') as tar:
                    state['volumes'][volume] = {m.name.removeprefix('./'): base64.b64encode(tar.extractfile(m).read()).decode() for m in tar if m.isfile()}
                save()
        elif 'sha256sum' in argv[-1]:
            for name, data in sorted(files.items()):
                emit(hashlib.sha256(base64.b64decode(data)).hexdigest() + '  ./' + name)
        elif files:
            emit('/src/' + next(iter(files)))
        return 0
    rest = argv[argv.index('-f') + 2:]
    if rest[0] == 'ps':
        emit('\n'.join(state['running']))
    elif rest[0] in {'stop', 'start'}:
        if os.environ.get('FAKE_DOCKER_DR_FAIL') == rest[0]:
            return 1
        if rest[0] == 'stop':
            state['running'] = [s for s in state['running'] if s not in rest[1:]]
        else:
            state['running'] = list(set(state['running']) | set(rest[1:]))
        save()
    elif rest[0] == 'run':
        if 'infrastructure.production.dr' in rest and 'attest' in rest:
            if state.get('incompatible_schema'):
                return 1
            journal = Path(os.environ['RAG_DR_STATE_DIR']) / 'tombstones.jsonl'
            raw = journal.read_bytes()
            emit(json.dumps({'format': 'RAG-READY/3', 'schema_revision': '20261023_permit_window',
                             'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': len(raw.splitlines()),
                             'pins': {'ASSISTANT_PIN_MANIFEST_FILE': '1' * 64, 'ASSISTANT_RETRIEVAL_MANIFEST_FILE': '2' * 64}}))
            return 0
        if os.environ.get('FAKE_DOCKER_DR_FAIL') == 'replay':
            return 1
        journal = Path(os.environ['RAG_DR_STATE_DIR']) / 'tombstones.jsonl'
        raw = journal.read_bytes()
        removed = {json.loads(line)['resource_ref'] for line in raw.splitlines()}
        state['rows'] = [r for r in state['rows'] if r not in removed]
        for collection in state['collections'].values():
            collection['points'] = [p for p in collection['points'] if p not in removed]
        for files in state['volumes'].values():
            for name in list(files):
                if name.split('/')[0] in removed:
                    del files[name]
        save()
        emit(json.dumps({'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': len(raw.splitlines()), 'reconciled': True, 'writers_drained': True, 'readback_verified': True}))
    elif rest[:2] == ['exec', '-T']:
        service, script = rest[2], rest[5]
        extra = rest[6:]
        if service == 'mariadb-rag':
            if 'mariadb-dump' in script:
                emit('CREATE TABLE `t` (\n `id` text\n);')
                for row in state['rows']:
                    emit("INSERT INTO `t` VALUES ('" + row + "');")
                emit("CREATE TABLE `rag_alembic_version` (\n `version_num` text\n);\nINSERT INTO `rag_alembic_version` VALUES ('dr_head');\n-- Dump completed on x")
            else:
                sql = sys.stdin.read()
                if sql.startswith('SELECT DATABASE'):
                    emit('rag_assistant')
                elif 'SELECT COUNT(*) FROM information_schema' in sql:
                    emit('2' if state.get('initialized') else '0')
                elif sql.startswith('CREATE TABLE'):
                    state['rows'] = re.findall(r"INSERT INTO `t` VALUES \('([^']+)'\)", sql)
                    state['initialized'] = True
                    save()
                elif 'SELECT version_num' in sql:
                    emit('dr_head')
                elif "COUNT(*) FROM `" in sql:
                    emit('rag_alembic_version\t1\nt\t' + str(len(state['rows'])))
                elif 'SELECT table_name' in sql:
                    emit('rag_alembic_version\t0\nt\t0')
                elif sql.startswith('DROP DATABASE'):
                    state['initialized'] = False
                    save()
                else:
                    return 64
        elif extra[:1] == ['read-snapshot']:
            sys.stdout.buffer.write(json.dumps(state['collections'][extra[1]]).encode())
        elif extra[:1] == ['write-snapshot']:
            state['uploaded'] = json.loads(sys.stdin.buffer.read())
            save()
            emit('/qdrant/snapshots/rag-restore/' + extra[1] + '.snapshot')
        elif extra[:1] == ['remove-snapshot']:
            pass
        elif extra[:1] == ['qdrant-http']:
            method, endpoint = extra[1:3]
            body, status = {'result': True}, 200
            parts = endpoint.split('?')[0].split('/')
            collection = parts[2] if len(parts) > 2 else None
            if method == 'GET' and endpoint == '/collections':
                body = {'result': {'collections': [{'name': n} for n in state['collections']]}}
            elif endpoint.endswith('/points/count'):
                body = {'result': {'count': len(state['collections'][collection]['points'])}}
            elif method == 'POST' and '/snapshots' in endpoint:
                body = {'result': {'name': collection + '-1.snapshot'}}
            elif method == 'PUT' and '/snapshots/recover' in endpoint:
                state['collections'][collection] = state['uploaded']
                save()
            elif method == 'GET' and collection not in state['collections']:
                status = 404
            emit('HTTP/1.0 ' + str(status) + ' X\r\nContent-Type: application/json\r\n\r\n' + json.dumps(body))
        else:
            return 64
    else:
        return 64
    return 0


if __name__ == "__main__":
    sys.exit(dr_main(sys.argv[1:]) if os.environ.get("FAKE_DOCKER_DR_STATE") else main(sys.argv[1:]))
