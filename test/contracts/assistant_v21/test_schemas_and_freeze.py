from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from contracts.assistant_v21.generate import outputs
from contracts.assistant_v21.models import Owner, SCHEMA_MODELS

ROOT = Path(__file__).resolve().parents[3]


def test_all_registered_schemas_generate_and_forbid_unknown_properties():
    generated = outputs()
    schemas = {path.name: json.loads(data) for path, data in generated.items() if path.parent.name == "schemas"}
    assert set(schemas) == {name + ".schema.json" for name in SCHEMA_MODELS}
    for schema in schemas.values():
        Draft202012Validator.check_schema(schema)
        assert schema["additionalProperties"] is False
        assert schema["$id"].startswith("urn:university:assistant-v2.1:full-r1:")


def test_fixed_owner_golden_schema_and_model():
    value = json.loads((ROOT / "contracts/assistant_v21/goldens/owner.json").read_text())
    Draft202012Validator(Owner.model_json_schema()).validate(value)
    Owner.model_validate(value)


def test_a0_frozen_bytes_match_baseline_snapshot():
    snapshot = json.loads((ROOT / "contracts/assistant_v21/a0_frozen_sha256.json").read_text())
    assert snapshot["base_commit"] == "1f822064f0a665fa7ccdf12c4197b9ef996600dd"
    assert len(snapshot["files"]) >= 25
    for relative, expected in snapshot["files"].items():
        assert hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() == expected


def test_generator_only_owns_v21_paths():
    for path in outputs():
        relative = path.relative_to(ROOT).as_posix()
        assert relative.startswith(("contracts/assistant_v21/schemas/", "contracts/assistant_v21/goldens/")) or relative in {
            "bridge/raven_chat_bridge/v21_models.py", "bridge/raven_chat_bridge/v21_rules.py",
            "contracts/assistant_v21/contract_set.manifest.json"
        }


def test_generated_contract_manifest_hashes_every_schema_vector_and_mirror_without_self_reference():
    generated = outputs()
    path = ROOT / "contracts/assistant_v21/contract_set.manifest.json"
    index = json.loads(generated[path])
    assert path.relative_to(ROOT).as_posix() not in index["files"]
    expected = {p.relative_to(ROOT).as_posix(): hashlib.sha256(data).hexdigest() for p, data in generated.items() if p != path}
    assert index["files"] == expected
