"""Contracts for the library query-policy overlays: hybrid by default, dense opt-in."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
POLICY = (ROOT / "infrastructure/raven_isolated/library.policy.activate.compose.yml").read_text(encoding="utf-8")


def test_policy_mounts_only_the_two_immutable_inputs_read_only() -> None:
    assert POLICY.count("/run/raven-library-policy/dense-calibration.json:ro") == 1
    assert POLICY.count("/run/raven-library-policy/dense-evidence.json:ro") == 1
    assert "isolated-evaluation-output" not in POLICY
    assert "RAVEN_ISOLATED_DENSE_CALIBRATION_FILE" in POLICY
    assert "RAVEN_ISOLATED_DENSE_CALIBRATION_EVIDENCE_FILE" in POLICY


def test_policy_forwards_server_owned_calibration_and_reranker_settings_to_both_consumers() -> None:
    for name in (
        "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256",
        "RAVEN_LIBRARY_RERANK_ENABLED",
        "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS",
    ):
        assert POLICY.count(f"{name}: ${{") == 1
    assert "RAVEN_LIBRARY_DENSE_CALIBRATION_PATH: /run/raven-library-policy/dense-calibration.json" in POLICY
    assert "RAVEN_LIBRARY_DENSE_CALIBRATION_EVIDENCE_PATH: /run/raven-library-policy/dense-evidence.json" in POLICY


HYBRID = (ROOT / "infrastructure/raven_isolated/library.hybrid.policy.activate.compose.yml").read_text(encoding="utf-8")
FIRST_QUESTION_RUN_OVERLAY = {
    # The run-only overlay of .cache/first-question-20261011/, restated as a
    # literal so this test does not depend on an untracked scratch file.
    "RAVEN_LIBRARY_HYBRID_ENABLED": "true",
    "RAVEN_LIBRARY_RERANK_ENABLED": "true",
    "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS": "20",
    "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED": "false",
    # M13 T18 (the user's decision): 20 reranked, each kept source widened with
    # its neighbours merged into its own label.  The retired neighbour gate
    # (neighbours as separate sources) refuses when true, so it is not set.
    # Owner decision (2026-11-02): keep (5) and seeds (= keep) are the code
    # default, the single source, so no overlay pins them.
    "RAVEN_LIBRARY_RERANK_CANDIDATES": "20",
    "RAVEN_LIBRARY_DIVERSITY_ENABLED": "false",
    "RAVEN_LIBRARY_QUERY_REWRITE_ENABLED": "false",
}


def test_the_default_hybrid_policy_is_the_reviewed_one_and_cannot_be_flipped_by_a_runtime_file() -> None:
    import yaml

    services = yaml.safe_load(HYBRID)["services"]
    assert set(services) == {
        "raven-isolated-api",
        "rag-chat-native-dispatcher",
        "raven-library-worker",
        "raven-library-qdrant-init",
        # WS4: the Raven REST inbox runs the API's composition, library included.
        "raven-inbox",
    }
    for name in ("raven-isolated-api", "rag-chat-native-dispatcher", "raven-inbox"):
        assert services[name]["environment"] == FIRST_QUESTION_RUN_OVERLAY, name
    # The worker indexes uploads and reads only the hybrid switch (no query
    # policy); it must agree with the API's hybrid policy or it refuses hybrid
    # index jobs (2d86a23).
    assert services["raven-library-worker"] == {"environment": {"RAVEN_LIBRARY_HYBRID_ENABLED": "true"}}
    # The provisioning step must create the hybrid collection and payload
    # indexes the dispatcher's read-only verify_ready requires; dense-only
    # provisioning made the dispatcher refuse to start (2026-10-12).
    assert services["raven-library-qdrant-init"] == {"environment": {"RAVEN_LIBRARY_HYBRID_ENABLED": "true"}}
    for name, service in services.items():
        assert "volumes" not in service, name
    # Literals only: a ${...} default could be flipped by a sourced private file.
    assert "${" not in HYBRID


def test_the_default_hybrid_policy_equals_the_reviewed_query_hybrid_policy_values() -> None:
    import yaml

    reviewed = yaml.safe_load(
        (ROOT / "infrastructure/raven_isolated/query.hybrid.policy.activate.compose.yml").read_text(encoding="utf-8")
    )["services"]["raven-isolated-api"]["environment"]
    shared = {name: value for name, value in reviewed.items() if "PARITY" not in name}
    assert shared == FIRST_QUESTION_RUN_OVERLAY


def test_the_dense_opt_in_is_a_dense_only_runtime() -> None:
    import yaml

    services = yaml.safe_load(POLICY)["services"]
    for name in ("raven-isolated-api", "rag-chat-native-dispatcher"):
        assert services[name]["environment"]["RAVEN_LIBRARY_HYBRID_ENABLED"] == "false", name
    assert services["raven-isolated-api"]["environment"]["RAVEN_LIBRARY_INGEST_INDEX_PROFILE"] == "dense-v1"


def test_every_library_service_that_reads_the_hybrid_switch_is_pinned_by_the_default_policy() -> None:
    """A service in library.activate.compose.yml whose hybrid switch is an
    interpolated default can be flipped to false by a sourced runtime file, so
    the default overlay pins every one of them (set equality): the API, the
    dispatcher, the worker and the Qdrant provisioning step."""

    import yaml

    activate = yaml.safe_load(
        (ROOT / "infrastructure/raven_isolated/library.activate.compose.yml").read_text(encoding="utf-8")
    )["services"]
    readers = {
        name
        for name, service in activate.items()
        if "RAVEN_LIBRARY_HYBRID_ENABLED" in (service.get("environment") or {})
    }
    assert "raven-library-qdrant-init" in readers  # anti-vacuity
    pinned = {
        name
        for name, service in yaml.safe_load(HYBRID)["services"].items()
        if service["environment"].get("RAVEN_LIBRARY_HYBRID_ENABLED") == "true"
    }
    assert pinned == readers
