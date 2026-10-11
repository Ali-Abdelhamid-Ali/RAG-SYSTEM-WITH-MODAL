"""``scr/gpu_modal/bge_m3_hybrid_inference/prepare.py``: one-off pinned weight preparation.

Mirror of the preparation module (``test/inventory/non_rag_inventory.py``'s 1:1
rule), modelled on the reranker's ``test_prepare.py``.  ``modal`` and
``huggingface_hub`` are stubs: nothing downloads, deploys or reaches Modal.
"""

from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
import sys
import types

import pytest

_MODULE = "scr.gpu_modal.bge_m3_hybrid_inference.prepare"


def _module(monkeypatch: pytest.MonkeyPatch, commits: list[None] | None = None):
    modal = types.ModuleType("modal")
    commits = [] if commits is None else commits

    class App:
        def __init__(self, _name):
            pass

        @staticmethod
        def function(**_kwargs):
            return lambda function: function

    class Image:
        @staticmethod
        def debian_slim(**_kwargs):
            return types.SimpleNamespace(pip_install=lambda *_packages: object())

    class Volume:
        @staticmethod
        def from_name(_name, **_kwargs):
            return types.SimpleNamespace(commit=lambda: commits.append(None))

    modal.App, modal.Image, modal.Volume = App, Image, Volume
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.delitem(sys.modules, _MODULE, raising=False)
    return importlib.import_module(_MODULE)


def _hub(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, object]]) -> None:
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda **kwargs: calls.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)


def test_prepare_pins_records_and_commits_the_immutable_model_revision(monkeypatch, tmp_path) -> None:
    commits: list[None] = []
    module = _module(monkeypatch, commits)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(module, "DESTINATION", tmp_path)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: calls.append({"validated": path}))
    _hub(monkeypatch, calls)

    assert module.prepare(force=True) == str(tmp_path)

    assert calls == [
        {"repo_id": "BAAI/bge-m3", "revision": module.MODEL_REVISION, "local_dir": str(tmp_path), "force_download": True},
        {"validated": tmp_path},
    ]
    recorded = (tmp_path / module.PROVENANCE_FILE).read_text()
    assert recorded == '{"repository":"BAAI/bge-m3","revision":"5617a9f61b028005a4858fdac845db406aefb181"}'
    assert json.loads(recorded) == {"repository": module.REPOSITORY, "revision": module.MODEL_REVISION}
    assert commits == [None]


def test_the_recorded_provenance_is_what_the_server_validates(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch)
    monkeypatch.setattr(module, "DESTINATION", tmp_path)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda _path: None)
    _hub(monkeypatch, [])

    module.prepare()

    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import validate_pinned_model_provenance

    assert validate_pinned_model_provenance(tmp_path) is None


def test_invalid_artifacts_refuse_before_provenance_is_written_or_the_volume_committed(monkeypatch, tmp_path) -> None:
    commits: list[None] = []
    module = _module(monkeypatch, commits)
    monkeypatch.setattr(module, "DESTINATION", tmp_path)

    def invalid(_path) -> None:
        raise RuntimeError("model artifacts are incomplete")

    monkeypatch.setattr(module, "validate_model_artifacts", invalid)
    _hub(monkeypatch, [])

    with pytest.raises(RuntimeError, match="incomplete"):
        module.prepare()
    assert not (tmp_path / module.PROVENANCE_FILE).exists()
    assert commits == []


def _module_level_string(path: Path, name: str) -> str:
    """Read a module constant by parsing, so the dense app's ``modal`` import never runs."""

    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            value = node.value
            if isinstance(value, ast.Call):  # ``Path("...")``
                value = value.args[0]
            assert isinstance(value, ast.Constant) and isinstance(value.value, str)
            return value.value
    raise AssertionError(f"{name} not found in {path}")


def test_the_hybrid_weights_have_their_own_path_and_serving_reads_exactly_it(monkeypatch) -> None:
    """Preparing the hybrid revision must never rewrite the live dense service's files."""

    module = _module(monkeypatch)
    tree = Path(module.__file__).resolve().parents[1]
    dense_prepare = _module_level_string(tree / "bge_m3_embedding_inference" / "prepare.py", "DESTINATION")
    dense_serving = _module_level_string(tree / "bge_m3_embedding_inference" / "modal_app.py", "MODEL_PATH")
    hybrid_serving = _module_level_string(tree / "bge_m3_hybrid_inference" / "modal_app.py", "MODEL_PATH")

    assert str(module.DESTINATION) == hybrid_serving
    assert module.MODEL_REVISION[:16] in module.DESTINATION.name
    assert str(module.DESTINATION) not in {dense_prepare, dense_serving}
    assert not str(module.DESTINATION).startswith(dense_prepare + "/")
