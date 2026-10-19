"""Deterministic schema/mirror generation, explicitly run only after Root review.

--check is read-only and fails on missing/different generated output. This module
never touches frozen assistant_v2 files. No application imports are used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from contracts.assistant_v21.models import SCHEMA_MODELS
from contracts.assistant_v21.goldens.build_vectors import vectors, negatives


def outputs() -> dict[Path, bytes]:
    folder = Path(__file__).resolve().parent
    root = folder.parents[1]
    result: dict[Path, bytes] = {}
    for name, model in sorted(SCHEMA_MODELS.items()):
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": f"urn:university:assistant-v2.1:full-r1:{name}", **model.model_json_schema(mode="validation")}
        result[folder / "schemas" / f"{name}.schema.json"] = (json.dumps(schema, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    for name, data in (("valid", vectors()), ("negative", negatives())):
        result[folder / "goldens" / f"{name}.json"] = (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    result[root / "bridge/raven_chat_bridge/v21_models.py"] = (folder / "models.py").read_bytes()
    result[root / "bridge/raven_chat_bridge/v21_rules.py"] = (folder / "rules.py").read_bytes().replace(
        b"from contracts.assistant_v21.models import (", b"from raven_chat_bridge.v21_models import (")
    index = {"contract": "assistant-v2.1", "profile": "full-r1", "files": {
        path.relative_to(root).as_posix(): hashlib.sha256(data).hexdigest()
        for path, data in sorted(result.items())}}
    result[folder / "contract_set.manifest.json"] = (json.dumps(index, sort_keys=True, indent=2) + "\n").encode()
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--output-root", type=Path, help="write an isolated generated tree, not source")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    mismatches = []
    for source_path, data in outputs().items():
        target = args.output_root / source_path.relative_to(root) if args.output_root else source_path
        if args.check:
            if not target.is_file() or target.read_bytes() != data:
                mismatches.append(str(target.relative_to(args.output_root or root)))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    if mismatches:
        raise SystemExit("generated output differs: " + ", ".join(mismatches))


if __name__ == "__main__":
    main()
