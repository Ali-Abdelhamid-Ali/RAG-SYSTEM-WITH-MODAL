"""Check local checkpoint structure and confined shards, not weight provenance."""

import json
from pathlib import Path


def validate_model_artifacts(path: Path) -> None:
    try:
        config = json.loads((path / "config.json").read_text())
        if not isinstance(config, dict) or not config:
            raise ValueError("config.json must be a nonempty object")
        indexes = list(path.glob("*.safetensors.index.json")) + list(path.glob("pytorch_model*.bin.index.json"))
        if indexes:
            weights: set[str] = set()
            for index in indexes:
                weight_map = json.loads(index.read_text()).get("weight_map")
                if not isinstance(weight_map, dict) or not weight_map:
                    raise ValueError(f"{index.name} has no weight_map")
                weights.update(weight_map.values())
            for filename in weights:
                shard = path / filename
                if not shard.resolve().is_relative_to(path.resolve()):
                    raise ValueError("Weight index references a path outside the model directory")
                if not shard.is_file() or shard.stat().st_size == 0:
                    raise ValueError(f"Missing or empty weight shard: {filename}")
        else:
            weights = list(path.glob("*.safetensors")) + list(path.glob("pytorch_model*.bin"))
            if any(not weight.resolve().is_relative_to(path.resolve()) for weight in weights):
                raise ValueError("Weight file references a path outside the model directory")
            if not weights or any(not weight.is_file() or weight.stat().st_size == 0 for weight in weights):
                raise ValueError("No complete model weight files found")
            if any("-of-" in weight.name for weight in weights):
                raise ValueError("Sharded weights require a weight index")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise RuntimeError(f"Model artifacts at {path} are incomplete: {error}. Run that model's preparation job first.") from error


def verify_model_content(path: Path, manifest_path: Path, *, expected_sha256: str,
                         deadline: float, clock=None) -> dict[str, object]:
    """Stream pinned existing bytes; never fetch, repair or load model weights."""
    import hashlib
    import os
    import re
    import stat
    import time
    clock = clock or time.monotonic
    try:
        if not isinstance(expected_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha256):
            raise ValueError()
        if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size > 65536:
            raise ValueError()
        payload = manifest_path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != expected_sha256:
            raise ValueError()
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        manifest = json.loads(payload, object_pairs_hook=unique_object)
        files = manifest['expected_files']
        if not isinstance(files, dict) or not 1 <= len(files) <= 64:
            raise ValueError()
        if not isinstance(manifest.get('repository'), str) or not re.fullmatch(r'[0-9a-f]{40}', manifest.get('revision', '')):
            raise ValueError()
        if path.is_symlink() or not path.is_dir():
            raise ValueError()
        root = path.resolve(strict=True)
        total = 0
        for name, expected in files.items():
            if clock() >= deadline:
                raise TimeoutError()
            if not isinstance(name, str) or Path(name).name != name or name in ('.', '..') or '\\' in name:
                raise ValueError()
            if not isinstance(expected, dict) or type(expected.get('size')) is not int or not 0 < expected['size'] <= 16 * 1024**3:
                raise ValueError()
            if not isinstance(expected.get('sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', expected['sha256']):
                raise ValueError()
            target = root / name
            if target.is_symlink() or target.resolve(strict=True).parent != root:
                raise ValueError()
            if not stat.S_ISREG(target.stat().st_mode):
                raise ValueError()
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size != expected['size']:
                    raise ValueError()
                digest = hashlib.sha256()
                while block := handle.read(4 * 1024**2):
                    if clock() >= deadline:
                        raise TimeoutError()
                    digest.update(block)
                after = os.fstat(handle.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino) or digest.hexdigest() != expected['sha256']:
                    raise ValueError()
                total += before.st_size
        if clock() >= deadline:
            raise TimeoutError()
        return {'repository': manifest['repository'], 'revision': manifest['revision'],
                'expected_manifest_sha256': expected_sha256, 'files_verified': len(files),
                'bytes_verified': total, 'weight_content_verified': True}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise RuntimeError('Mounted model content verification failed') from error
