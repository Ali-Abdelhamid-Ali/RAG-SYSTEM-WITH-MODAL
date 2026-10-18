"""A0 retirements must stay absent; active refusals live in api_flow/security tests."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAP = json.loads((Path(__file__).with_name("a0_retirements.json")).read_text())


@pytest.mark.parametrize("path", MAP["modules"] + MAP["packages"])
def test_retired_entrypoint_cannot_load_or_initiate_legacy_network(path):
    assert not (ROOT / path).exists()
    if path.endswith(".sh"):
        return
    module = path.removesuffix(".py").replace("/", ".")
    assert importlib.util.find_spec(module) is None
