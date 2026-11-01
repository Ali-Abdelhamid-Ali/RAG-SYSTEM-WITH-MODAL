"""Contract tests for the explicit isolated evaluation runner profile."""
from pathlib import Path

import yaml


_COMPOSE = Path(__file__).parents[3] / "infrastructure" / "raven_isolated" / "evaluation.compose.yml"


def test_evaluation_runner_is_disposable_restricted_and_not_implicitly_armed() -> None:
    payload = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    service = payload["services"]["raven-library-evaluation"]
    assert service["profiles"] == ["evaluation"]
    assert service["restart"] == "no"
    assert service["environment"]["RAVEN_EVALUATION_EXECUTE"] == "${RAVEN_EVALUATION_EXECUTE:-0}"
    assert service["command"] == [
        "python", "-m", "tools.run_ophthalmology_evaluation", "--mapping", "/run/evaluation/mapping.json",
        "--artifact", "/run/evaluation-output/ophthalmology-evaluation.json",
    ]
    mounts = service["volumes"]
    assert any("/workspace:ro" in mount for mount in mounts)
    assert any("/run/evaluation/mapping.json:ro" in mount for mount in mounts)
    assert any("/run/service-auth:ro" in mount for mount in mounts)
    assert any("/var/lib/raven-library/originals:ro" in mount for mount in mounts)
    assert all(".service-auth" not in mount for mount in mounts)
    assert all("raven-library-policy" not in mount for mount in mounts)
