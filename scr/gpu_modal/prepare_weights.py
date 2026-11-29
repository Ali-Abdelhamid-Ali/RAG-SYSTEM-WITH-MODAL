"""Prepare or verify the serving weights on a filesystem, without cloud SDKs.

``python -m scr.gpu_modal.prepare_weights --root /weights`` preserves the live
mount layout and prepare2 receipts. Upload only a completed, verified release.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence

from . import prepare2


@dataclass(frozen=True)
class WeightSettings:
    """Explicit CLI settings, with no environment or credential side effects."""

    root: Path
    force: bool = False
    verify_only: bool = False

    def __post_init__(self) -> None:
        if not self.root.is_absolute():
            raise ValueError("--root must be an absolute path")
        if self.force and self.verify_only:
            raise ValueError("--force cannot be combined with --verify-only")


def _volume_root(settings: WeightSettings, volume: str) -> Path:
    mounts = dict(prepare2.NAMES.live_app.volumes)
    mount = PurePosixPath(mounts[volume]).relative_to("/weights")
    return settings.root.joinpath(*mount.parts)


def _contract() -> tuple[bytes, str]:
    source = prepare2.default_query_model_paths().contract_manifest
    content = source.read_bytes()
    return content, hashlib.sha256(content).hexdigest()


def run(settings: WeightSettings) -> list[dict[str, object]]:
    """Use prepare2 download/quantization and verify every identity and SHA256.

    Receipts are siblings of the model directories, exactly as the server reads
    them. The copied model contract must match the image's pinned contract.
    """
    contract, contract_sha = _contract()
    contract_path = settings.root / "model_contract.json"
    if not settings.verify_only:
        settings.root.mkdir(parents=True, exist_ok=True)
    elif not contract_path.is_file() or contract_path.read_bytes() != contract:
        raise RuntimeError("model_contract.json differs from the serving contract")
    results: list[dict[str, object]] = []
    for artifact in prepare2.build_artifacts():
        spec = artifact.to_dict()
        relative = PurePosixPath(spec["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("artifact path must stay inside its volume")
        volume_root = _volume_root(settings, spec["volume"])
        if not settings.verify_only:
            result = prepare2.prepare_artifact_at(
                spec, volume_root, force=settings.force,
                download=prepare2.downloader_for(spec), quantize=prepare2._requantize_medmo,
            )
        else:
            result = {"key": spec["key"], "status": "verified"}
        valid, reason = prepare2.artifact_status(spec, volume_root)
        if not valid:
            raise RuntimeError(f"{spec['key']}: {reason}")
        results.append({**result, "verified": True, "contract_sha256": contract_sha})
    if not settings.verify_only:
        contract_path.write_bytes(contract)
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = WeightSettings(root=args.root, force=args.force, verify_only=args.verify_only)
        results = run(settings)
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"weights: {error}\n")
    print(json.dumps(results, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
