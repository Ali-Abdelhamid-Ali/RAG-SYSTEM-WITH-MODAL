from __future__ import annotations

import json

import pytest

from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import (
    MODEL_REVISION,
    PROVENANCE_FILE,
    REPOSITORY,
    validate_pinned_model_provenance,
)


def test_requires_exact_prepared_model_repository_and_revision(tmp_path) -> None:
    (tmp_path / PROVENANCE_FILE).write_text(
        json.dumps({"repository": REPOSITORY, "revision": MODEL_REVISION})
    )
    validate_pinned_model_provenance(tmp_path)


def test_rejects_unpinned_or_mismatched_preexisting_volume(tmp_path) -> None:
    (tmp_path / PROVENANCE_FILE).write_text(
        json.dumps({"repository": REPOSITORY, "revision": "not-pinned"})
    )
    with pytest.raises(RuntimeError, match="does not match"):
        validate_pinned_model_provenance(tmp_path)
