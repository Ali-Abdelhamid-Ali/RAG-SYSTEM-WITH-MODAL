import json
from pathlib import Path

import pytest

from scr.gpu_modal.query_path_inference.medmo_model import (
    MedmoModelContract,
    load_medmo_model_contract,
    prepared_model_problem,
)

_NEXT = MedmoModelContract("MedMO-8B-Next-FP8", "requantize", "MBZUAI/MedMO-8B-Next", "4" * 40)


def _record(folder: Path, identity: dict) -> None:
    folder.with_name(folder.name + ".prepare2.json").write_text(json.dumps({"identity": identity}))


def test_the_tracked_contract_serves_medmo_next_quantized_here() -> None:
    contract = load_medmo_model_contract()
    assert (contract.base_repository, contract.source) == ("MBZUAI/MedMO-8B-Next", "requantize")
    assert contract.model_path == Path("/weights/medmo") / contract.served_folder


def test_the_contracted_model_passes(tmp_path: Path) -> None:
    folder = tmp_path / _NEXT.served_folder
    _record(folder, {"kind": "medmo-requantize", "base_repository": _NEXT.base_repository, "base_revision": _NEXT.base_revision})
    assert prepared_model_problem(folder, _NEXT) is None


@pytest.mark.parametrize("identity, reason", [
    (None, "no readable prepare2 record"),
    ({"kind": "medmo-mirror", "repository": "prithivMLmods/MedMO-8B-FP8", "revision": "6" * 40}, "prepared as 'medmo-mirror'"),
    ({"kind": "medmo-requantize", "base_repository": "MBZUAI/MedMO-8B", "base_revision": "8" * 40}, "holds MBZUAI/MedMO-8B@"),
])
def test_any_other_model_under_the_served_name_is_refused(tmp_path: Path, identity, reason) -> None:
    folder = tmp_path / _NEXT.served_folder
    if identity is not None:
        _record(folder, identity)
    assert reason in prepared_model_problem(folder, _NEXT)


@pytest.mark.parametrize("field, value", [("served_folder", "../x"), ("source", "copy"), ("base_revision", "main")])
def test_a_malformed_contract_is_refused(tmp_path: Path, field, value) -> None:
    data = json.loads(Path("scr/gpu_modal/query_path_inference/medmo_model.json").read_text())
    data[field] = value
    path = tmp_path / "medmo_model.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_medmo_model_contract(path)
