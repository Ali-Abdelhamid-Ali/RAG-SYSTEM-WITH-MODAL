"""Rebuild frozen schemas: python -m contracts.assistant_v2.generate_schemas."""
from __future__ import annotations

import json
from pathlib import Path

from contracts.assistant_v2.models import SCHEMA_MODELS
from contracts.assistant_v2.phase2 import PHASE2_SCHEMA_MODELS

SCHEMA_BASE = "urn:university:assistant-v2:"


def schema_for(name: str) -> dict:
    model = PHASE2_SCHEMA_MODELS[name] if name in PHASE2_SCHEMA_MODELS else SCHEMA_MODELS[name]
    schema = model.model_json_schema(mode="validation")
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": SCHEMA_BASE + name, **schema}


def main() -> None:
    destination = Path(__file__).with_name("schemas")
    for name in {**SCHEMA_MODELS, **PHASE2_SCHEMA_MODELS}:
        (destination / f"{name}.schema.json").write_text(json.dumps(schema_for(name), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
