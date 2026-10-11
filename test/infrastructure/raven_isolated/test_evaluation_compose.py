"""Contract tests for the explicit isolated evaluation runner profile."""
from pathlib import Path

import yaml


_COMPOSE = Path(__file__).parents[3] / "infrastructure" / "raven_isolated" / "evaluation.compose.yml"
_V2_TEMPLATE = Path(__file__).parents[3] / "infrastructure" / "raven_isolated" / "evaluation.v2-allocation.compose.template.yml"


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


def test_v2_allocation_overlay_is_a_fail_closed_template_with_no_secret_values() -> None:
    payload = yaml.safe_load(_V2_TEMPLATE.read_text(encoding="utf-8"))
    gateway = payload["services"]["raven-isolated-query-gateway"]
    runner = payload["services"]["raven-library-evaluation"]
    assert gateway["environment"]["RAVEN_EVALUATION_BUDGET_V2_ENABLED"] == "true"
    assert gateway["environment"]["RAVEN_EVALUATION_ALLOCATION_PATH"] == "/run/evaluation-allocation/allocation.json"
    assert "?set only after" in gateway["environment"]["RAVEN_EVALUATION_POLICY_DIGEST"]
    assert "?set a reviewed primary" in runner["environment"]["RAVEN_CHAT_GATEWAY_KEY_ID"]
    assert "?set a reviewed distinct auxiliary" in runner["environment"]["RAVEN_CHAT_AUXILIARY_GATEWAY_KEY_ID"]
    rendered = _V2_TEMPLATE.read_text(encoding="utf-8")
    assert "MODEL_GATEWAY_API_KEY" not in rendered and "MODAL_PROXY_TOKEN" not in rendered
