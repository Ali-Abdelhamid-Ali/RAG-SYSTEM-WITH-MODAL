"""Pinned BGE-M3 provenance checks shared by preparation and serving."""

from __future__ import annotations

import json
from pathlib import Path

REPOSITORY = "BAAI/bge-m3"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
PROVENANCE_FILE = ".raven-model-provenance.json"


def validate_pinned_model_provenance(model_path: Path) -> None:
    try:
        payload = json.loads((model_path / PROVENANCE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("BGE-M3 model provenance is unavailable") from error
    if payload != {"repository": REPOSITORY, "revision": MODEL_REVISION}:
        raise RuntimeError("BGE-M3 model provenance does not match the pinned revision")
