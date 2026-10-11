"""Pinned cross-encoder provenance checks shared by preparation and serving."""

from __future__ import annotations

import json
from pathlib import Path

REPOSITORY = "BAAI/bge-reranker-v2-m3"
MODEL_REVISION = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
PROVENANCE_FILE = ".raven-model-provenance.json"


def validate_pinned_model_provenance(model_path: Path) -> None:
    try:
        payload = json.loads((model_path / PROVENANCE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("reranker model provenance is unavailable") from error
    if payload != {"repository": REPOSITORY, "revision": MODEL_REVISION}:
        raise RuntimeError("reranker model provenance does not match the pinned revision")
