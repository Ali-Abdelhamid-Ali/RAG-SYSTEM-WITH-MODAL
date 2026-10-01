from __future__ import annotations

import json

import pytest

from scr.gpu_modal.shared.model_files import validate_model_artifacts


def test_model_artifacts_accepts_a_complete_single_weight_checkpoint(tmp_path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"model_type": "test"}))
    (tmp_path / "model.safetensors").write_bytes(b"weights")

    validate_model_artifacts(tmp_path)


def test_model_artifacts_rejects_missing_indexed_shard_and_path_escape(tmp_path) -> None:
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"x": "../outside"}}))

    with pytest.raises(RuntimeError, match="incomplete"):
        validate_model_artifacts(tmp_path)
