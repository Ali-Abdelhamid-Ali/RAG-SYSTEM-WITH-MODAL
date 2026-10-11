from __future__ import annotations

import json

import pytest

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import (
    MODEL_REVISION,
    PROVENANCE_FILE,
    REPOSITORY,
    validate_pinned_model_provenance,
)


def test_accepts_exact_pinned_hybrid_model_provenance(tmp_path) -> None:
    (tmp_path / PROVENANCE_FILE).write_text(
        json.dumps({"repository": REPOSITORY, "revision": MODEL_REVISION}), encoding="utf-8"
    )
    validate_pinned_model_provenance(tmp_path)


def test_rejects_missing_or_mismatched_hybrid_model_provenance(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="provenance"):
        validate_pinned_model_provenance(tmp_path)
    (tmp_path / PROVENANCE_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="pinned revision"):
        validate_pinned_model_provenance(tmp_path)
