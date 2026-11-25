"""Static safety tests for the isolated evaluation construction boundary."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from scr.stores.library.evaluation import EvaluationContractError, load_frozen_cases
import scr.stores.library.evaluation_entrypoint as entrypoint
from scr.stores.library.evaluation_entrypoint import (
    IsolatedEvaluationMapping,
    load_verified_evaluation_runtime_policy,
    preflight_isolated_evaluation,
    preflight_isolated_evaluation_schema,
)


_RESOURCE = UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(autouse=True)
def _hybrid_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime receipt names hybrid-v1, the only profile, so its gate is on."""

    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")


def _runtime_policy(*, rerank: bool = False) -> dict[str, object]:
    from scr.stores.library.retrieval_context import (
        NEIGHBOR_CONTEXT_POLICY,
        RERANK_QUERY_CONSTRUCTION,
        source_grounded_prompt_contract_evidence,
    )
    from scr.stores.documents.pdf_quality_policy import pdf_extraction_quality_policy_evidence

    return {
        # hybrid-v1 is the only runtime index profile (release track D1).
        "collection_policy_version": "hybrid-v1",
        "prompt_contract": dict(source_grounded_prompt_contract_evidence()),
        "extraction_quality_policy": pdf_extraction_quality_policy_evidence(),
        "rerank": (
            {"enabled": True, "timeout_seconds": 20, "query_construction": RERANK_QUERY_CONSTRUCTION}
            if rerank else {"enabled": False}
        ),
        "hybrid": {"enabled": True},
        # M13 T18: the default retrieval cycle, with neighbours merged into
        # each kept source under their default 15-second bound.
        "neighbors": {"enabled": True, "timeout_seconds": 15, "context": NEIGHBOR_CONTEXT_POLICY},
        "retrieval_cycle": {
            "candidates": 20, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2, "min_relevance": 0.1,
            "near_duplicate_threshold": 0.8,
        },
        "diversity": {"enabled": False},
        "query_rewrite": {"enabled": False},
    }


def test_local_query_receipt_binds_settings_before_dispatch(monkeypatch):
    import scr.integrations.raven_job_service as job_service
    from scr.integrations.raven_job_service import native_library_runtime_policy_evidence
    from scr.stores.library.evaluation_entrypoint import _normalize_runtime_policy

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "http://gateway.invalid")
    # Local hybrid serving needs its parity receipt; its own tests pin that gate.
    monkeypatch.setattr(job_service, "_require_local_query_hybrid_parity_receipt", lambda: None)
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256", "a" * 64)
    policy = native_library_runtime_policy_evidence()
    assert _normalize_runtime_policy(policy)["local_query"]["max_new_tokens"] == 8000
    policy["local_query"]["max_new_tokens"] = 2000
    with pytest.raises(EvaluationContractError, match="numeric policy"):
        _normalize_runtime_policy(policy)


def test_runtime_policy_rejects_a_stale_prompt_contract(monkeypatch) -> None:
    from scr.integrations.raven_job_service import native_library_runtime_policy_evidence

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    policy = native_library_runtime_policy_evidence()
    policy["prompt_contract"] = {
        "prompt_version": "raven-native-library-answer-v2",
        "prompt_contract_sha256": "0" * 64,
    }
    with pytest.raises(EvaluationContractError, match="prompt contract"):
        entrypoint._normalize_runtime_policy(policy)


def test_image_prompt_receipt_requires_the_processor_and_instruction_contract(monkeypatch, tmp_path: Path) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    policy = jobs.native_library_runtime_policy_evidence()
    assert entrypoint._normalize_runtime_policy(policy, require_image_prompt=True)["image_prompt"]["enabled"] is True

    legacy = dict(policy)
    legacy.pop("image_prompt")
    with pytest.raises(EvaluationContractError, match="image prompt policy is missing"):
        entrypoint._normalize_runtime_policy(legacy, require_image_prompt=True)

    stale = json.loads(json.dumps(policy))
    stale["image_prompt"]["contract_sha256"] = "0" * 64
    with pytest.raises(EvaluationContractError, match="image prompt contract"):
        entrypoint._normalize_runtime_policy(stale, require_image_prompt=True)

    # A legacy receipt remains usable for a text-only run, but cannot be
    # upgraded to approve a selected verified image without this evidence.
    path = tmp_path / "legacy-text-only-policy.json"
    path.write_text(json.dumps(legacy)); path.chmod(0o600)
    monkeypatch.setenv("RAVEN_EVALUATION_POLICY_PATH", str(path))
    monkeypatch.setattr(jobs, "native_library_runtime_policy_evidence", lambda: policy)
    assert "image_prompt" not in load_verified_evaluation_runtime_policy()["policy"]
    with pytest.raises(EvaluationContractError, match="image prompt policy is missing"):
        load_verified_evaluation_runtime_policy(require_image_prompt=True)


def test_runtime_policy_binds_enabled_exact_prompt_tokenizer_artifacts() -> None:
    from scr.stores.library.medmo_prompt_tokenizer import MEDMO_PROMPT_TOKENIZER_REVISION

    policy = _runtime_policy()
    policy["prompt_tokenizer"] = {
        "enabled": True,
        "revision": MEDMO_PROMPT_TOKENIZER_REVISION,
        "tokenizer_sha256": "a" * 64,
        "tokenizer_config_sha256": "b" * 64,
        "chat_template_sha256": "c" * 64,
    }
    assert entrypoint._normalize_runtime_policy(policy)["prompt_tokenizer"]["enabled"] is True
    policy["prompt_tokenizer"]["chat_template_sha256"] = "not-a-hash"
    with pytest.raises(EvaluationContractError, match="prompt tokenizer"):
        entrypoint._normalize_runtime_policy(policy)


def test_affected_case_entrypoint_refuses_reserved_or_unknown_case_ids() -> None:
    root = Path(__file__).resolve().parents[4]
    cases = load_frozen_cases(
        root / "test" / "evaluation" / "ophthalmology_questions.v1.json",
        expected_dataset_version="ophthalmology-eval-v1.7",
    )

    with pytest.raises(EvaluationContractError, match="reserved UI"):
        entrypoint._validate_affected_case_ids(cases=cases, affected_case_ids=frozenset({"oph-v1-013"}))
    with pytest.raises(EvaluationContractError, match="frozen bundle"):
        entrypoint._validate_affected_case_ids(cases=cases, affected_case_ids=frozenset({"not-frozen"}))
    entrypoint._validate_affected_case_ids(cases=cases, affected_case_ids=frozenset({"oph-v1-001"}))


def _mapping(path: Path, *, unknown_case: bool = False) -> Path:
    path.write_text(json.dumps({
        "owner_user_id": "evaluation.fixture@example.invalid",
        "site": "library-e2e.test",
        "channel_id": "evaluation-channel",
        "source_bindings_by_version": {
            "33333333-3333-3333-3333-333333333333": {
                "resource_id": str(_RESOURCE), "source_id": "nei-public-source", "original_digest": "a" * 64,
            },
        },
        "default_selection": {
            "course_ref": "course/" + "a" * 64,
            "chapter_refs": ["chapter:public-source"],
            "private_resource_ids": [],
        },
        "selections_by_case": (
            {"unknown": {"course_ref": "course/" + "a" * 64}}
            if unknown_case
            else {"oph-v1-001": {"course_ref": "course/" + "a" * 64}}
        ),
    }), encoding="utf-8")
    return path


def test_mapping_uses_only_fixture_identity_catalog_ids_and_canonical_selection(tmp_path: Path) -> None:
    mapping = IsolatedEvaluationMapping.from_path(_mapping(tmp_path / "mapping.json"))

    binding = mapping.source_bindings_by_version[UUID("33333333-3333-3333-3333-333333333333")]
    assert (binding.resource_id, binding.source_id, binding.original_digest) == (_RESOURCE, "nei-public-source", "a" * 64)
    assert mapping.default_selection.course_ref == "course/" + "a" * 64
    assert mapping.default_selection.chapter_refs == ("chapter:public-source",)


def test_preflight_rejects_case_selector_outside_the_exact_frozen_bundle(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    with pytest.raises(EvaluationContractError, match="unknown case"):
        preflight_isolated_evaluation(
            dataset_path=root / "test" / "evaluation" / "ophthalmology_questions.v1.json",
            expected_dataset_version="ophthalmology-eval-v1.7",
            expected_dataset_sha256=sha256((root / "test" / "evaluation" / "ophthalmology_questions.v1.json").read_bytes()).hexdigest(),
            mapping_path=_mapping(tmp_path / "mapping.json", unknown_case=True),
        )


def test_selected_preflight_requires_only_the_selected_adversarial_control(tmp_path: Path) -> None:
    """A one-case capture cannot be blocked by an unrelated frozen control."""
    root = Path(__file__).resolve().parents[4]
    dataset = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    expected = sha256(dataset.read_bytes()).hexdigest()
    mapping_path = _mapping(tmp_path / "mapping.json")

    # oph-v1-001 is the bundle's adversarial control, but this exact selected
    # case is a separate development case and never injects that control.
    _mapping_result, cases = preflight_isolated_evaluation(
        dataset_path=dataset,
        expected_dataset_version="ophthalmology-eval-v1.7",
        expected_dataset_sha256=expected,
        mapping_path=mapping_path,
        required_case_ids=frozenset({"oph-v1-014"}),
    )
    assert any(case.case_id == "oph-v1-014" for case in cases)

    # Selecting the control itself still requires both its source selection
    # and exact retained binding.
    with pytest.raises(EvaluationContractError, match="exact retained control binding"):
        preflight_isolated_evaluation(
            dataset_path=dataset,
            expected_dataset_version="ophthalmology-eval-v1.7",
            expected_dataset_sha256=expected,
            mapping_path=mapping_path,
            required_case_ids=frozenset({"oph-v1-001"}),
        )


def test_selected_preflight_rejects_unknown_or_reserved_ui_case_before_clients(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    dataset = root / "test" / "evaluation" / "ophthalmology_questions.v1.json"
    kwargs = dict(
        dataset_path=dataset,
        expected_dataset_version="ophthalmology-eval-v1.7",
        expected_dataset_sha256=sha256(dataset.read_bytes()).hexdigest(),
        mapping_path=_mapping(tmp_path / "mapping.json"),
    )
    for selected in (frozenset({"unknown"}), frozenset({"oph-v1-013"}), frozenset()):
        with pytest.raises(EvaluationContractError, match="dispatchable frozen bundle"):
            preflight_isolated_evaluation(**kwargs, required_case_ids=selected)


def test_preflight_allows_only_the_exact_reviewed_three_case_historical_packet(tmp_path: Path) -> None:
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_VERSION

    root = Path(__file__).resolve().parents[4]
    dataset = root / "test" / "evaluation" / "ophthalmology_historical_regression.v1.json"
    mapping_path = _mapping(tmp_path / "mapping.json")
    mapping = json.loads(mapping_path.read_text())
    mapping["selections_by_case"] = {}
    mapping_path.write_text(json.dumps(mapping), encoding="utf-8")

    _mapping_result, cases = preflight_isolated_evaluation(
        dataset_path=dataset,
        expected_dataset_version=HISTORICAL_REGRESSION_VERSION,
        expected_dataset_sha256=sha256(dataset.read_bytes()).hexdigest(),
        mapping_path=mapping_path,
    )
    assert len(cases) == 3


# The two schema-preflight tests below are the only tests in this module that
# touch a database, and they are exactly the kind that must not run on SQLite:
# `preflight_isolated_evaluation_schema` reads `rag_alembic_version` and the
# reflected nullability of `rag_library_versions.index_profile` and six
# `retrieval_results` analytics columns.  They used to assert that against a
# hand-written SQLite schema -- a restatement of the test author's belief
# about the migrations, not a check of them.  They now run against the real
# migrated MariaDB head, where a drift between the preflight's expectations
# and what Alembic actually produces is visible.


@pytest.mark.non_rag_mariadb
def test_schema_preflight_requires_the_profile_head_before_any_evaluation_loop(
    migrated_native_schema,
) -> None:
    """Accept the real migrated head; reject a genuinely older recorded head."""

    factory = lambda: Session(migrated_native_schema)  # noqa: E731
    preflight_isolated_evaluation_schema(session_factory=factory)

    # Record an older revision, then restore it.  Only the version row is
    # touched: no DDL, so nothing can be left half-migrated for a later test.
    with migrated_native_schema.begin() as connection:
        current = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
        connection.execute(
            text("UPDATE rag_alembic_version SET version_num = '20261007_answer_decision'")
        )
    try:
        with pytest.raises(EvaluationContractError, match="required library profile head"):
            preflight_isolated_evaluation_schema(session_factory=factory)
    finally:
        with migrated_native_schema.begin() as connection:
            connection.execute(
                text("UPDATE rag_alembic_version SET version_num = :revision"), {"revision": current}
            )
    preflight_isolated_evaluation_schema(session_factory=factory)


@pytest.mark.non_rag_mariadb
def test_schema_preflight_rejects_a_partial_hybrid_analytics_migration(
    synthetic_mariadb_target, migrated_native_schema
) -> None:
    """A correct head with only some analytics columns must still be refused.

    The partial schema is built in a sibling throwaway schema on the same
    guarded loopback server, created and dropped by this test.  It is checked
    against the same `rag_nonrag_test_` prefix the fixture enforces, so this
    cannot name -- let alone drop -- anything but its own scratch schema.
    """

    from sqlalchemy import create_engine as _create_engine

    from test.conftest import SYNTHETIC_SCHEMA_PREFIX

    scratch = synthetic_mariadb_target.database + "_preflight"
    assert scratch.startswith(SYNTHETIC_SCHEMA_PREFIX) and scratch.isidentifier()
    base, _, _ = synthetic_mariadb_target.url.rpartition("/")
    admin = _create_engine(base + "/", hide_parameters=True)
    try:
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{scratch}`"))
            connection.execute(
                text(f"CREATE DATABASE `{scratch}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            )
        engine = _create_engine(base + "/" + scratch, hide_parameters=True)
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE rag_alembic_version (version_num VARCHAR(64) NOT NULL)"))
                connection.execute(text("CREATE TABLE rag_library_versions (index_profile VARCHAR(16) NOT NULL)"))
                # Only the first of the six analytics columns is present.
                connection.execute(text("CREATE TABLE retrieval_results (sparse_score FLOAT NULL)"))
                connection.execute(
                    text("INSERT INTO rag_alembic_version (version_num) VALUES (:head)"), {"head": CURRENT_SCHEMA_REVISION}
                )
            with pytest.raises(EvaluationContractError, match="required library profile head"):
                preflight_isolated_evaluation_schema(session_factory=lambda: Session(engine))
        finally:
            engine.dispose()
    finally:
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{scratch}`"))
        admin.dispose()


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize(
    ("cited_column", "accepted"),
    [(None, False), ("cited TINYINT(1) NULL DEFAULT 0", False), ("cited TINYINT(1) NOT NULL DEFAULT 0", True)],
    ids=["cited-missing", "cited-nullable", "cited-not-null"],
)
def test_schema_preflight_requires_a_not_null_cited_column(
    synthetic_mariadb_target, migrated_native_schema, cited_column, accepted,
) -> None:
    """``select(RetrievalResult)`` reads ``cited``; the preflight must require it.

    Every other column the preflight inspects is present and correct, so the
    only variable is ``cited``.  The accepted case proves the scratch schema is
    otherwise complete, so the two refusals are about ``cited`` alone.
    """

    from sqlalchemy import create_engine as _create_engine

    from test.conftest import SYNTHETIC_SCHEMA_PREFIX

    scratch = synthetic_mariadb_target.database + "_cited"
    assert scratch.startswith(SYNTHETIC_SCHEMA_PREFIX) and scratch.isidentifier()
    base, _, _ = synthetic_mariadb_target.url.rpartition("/")
    admin = _create_engine(base + "/", hide_parameters=True)
    columns = [
        "sparse_score FLOAT NULL", "fused_rank_score FLOAT NULL", "score_basis VARCHAR(32) NULL",
        "collection_policy_version VARCHAR(32) NULL", "rag_library_pages_json TEXT NULL",
        "rag_library_source_spans_json TEXT NULL",
    ]
    if cited_column is not None:
        columns.append(cited_column)
    try:
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{scratch}`"))
            connection.execute(
                text(f"CREATE DATABASE `{scratch}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            )
        engine = _create_engine(base + "/" + scratch, hide_parameters=True)
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE rag_alembic_version (version_num VARCHAR(64) NOT NULL)"))
                connection.execute(text("CREATE TABLE rag_library_versions (index_profile VARCHAR(16) NOT NULL)"))
                connection.execute(text(f"CREATE TABLE retrieval_results ({', '.join(columns)})"))
                connection.execute(
                    text("INSERT INTO rag_alembic_version (version_num) VALUES (:head)"), {"head": CURRENT_SCHEMA_REVISION}
                )
            if accepted:
                preflight_isolated_evaluation_schema(session_factory=lambda: Session(engine))
            else:
                with pytest.raises(EvaluationContractError, match="required library profile head"):
                    preflight_isolated_evaluation_schema(session_factory=lambda: Session(engine))
        finally:
            engine.dispose()
    finally:
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{scratch}`"))
        admin.dispose()


@pytest.mark.parametrize(
    "revision",
    ["20261012_library_multicourse", "20261013_library_utc_default", "20261014_local_identity_boundary"],
)
def test_evaluation_schema_heads_are_only_the_cited_head(revision) -> None:
    import scr.stores.library.evaluation_entrypoint as entrypoint

    assert entrypoint._EVALUATION_SCHEMA_HEADS == frozenset({CURRENT_SCHEMA_REVISION})
    assert revision not in entrypoint._EVALUATION_SCHEMA_HEADS


def test_paid_policy_missing_or_mismatched_fails_before_runtime_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The policy receipt is an independent pre-dispatch requirement."""

    monkeypatch.delenv("RAVEN_EVALUATION_POLICY_PATH", raising=False)
    with pytest.raises(EvaluationContractError, match="not configured"):
        load_verified_evaluation_runtime_policy()

    policy_path = tmp_path / "policy.json"
    policy = _runtime_policy()
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    policy_path.chmod(0o600)
    monkeypatch.setenv("RAVEN_EVALUATION_POLICY_PATH", str(policy_path))
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setattr(jobs, "native_library_runtime_policy_evidence", lambda: _runtime_policy(rerank=True))
    with pytest.raises(EvaluationContractError, match="does not match"):
        load_verified_evaluation_runtime_policy()

    monkeypatch.setattr(jobs, "native_library_runtime_policy_evidence", lambda: _runtime_policy())
    receipt = load_verified_evaluation_runtime_policy()
    assert receipt["policy"] == policy
    assert isinstance(receipt["fingerprint"], str) and len(receipt["fingerprint"]) == 64
    assert isinstance(receipt["receipt_sha256"], str) and len(receipt["receipt_sha256"]) == 64


def test_mapping_rejects_a_paid_runtime_policy_for_another_collection_profile(tmp_path: Path) -> None:
    mapping = IsolatedEvaluationMapping.from_path(_mapping(tmp_path / "mapping.json"))
    receipt = {"policy": _runtime_policy()}
    mapping.require_runtime_policy(receipt)

    mismatched = _runtime_policy()
    mismatched["collection_policy_version"] = "qdrant-v1"
    with pytest.raises(EvaluationContractError, match="collection policy"):
        mapping.require_runtime_policy({"policy": mismatched})


def test_evaluation_cleanup_closes_every_resource_after_runtime_close_failure() -> None:
    closed: list[str] = []

    class _Runtime:
        async def close(self) -> None:
            closed.append("runtime")
            raise RuntimeError("runtime close failed")

    class _Chat:
        async def close(self) -> None:
            closed.append("chat")

    class _Resource:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    with pytest.raises(RuntimeError, match="runtime close failed"):
        asyncio.run(entrypoint._close_isolated_evaluation_resources(
            runtime=_Runtime(), chat=_Chat(), pipeline=_Resource("pipeline"), reranker=_Resource("reranker"),
        ))
    assert closed == ["runtime", "chat", "pipeline", "reranker"]


def test_evaluation_construction_failure_closes_partial_chat_pipeline_and_reranker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    closed: list[str] = []

    class _Mapping:
        owner_user_id = "owner"
        site = "site"
        channel_id = "channel"
        collection_policy_version = "hybrid-v1"
        source_bindings_by_version: dict[UUID, object] = {}

        def require_runtime_policy(self, _policy: object) -> None:
            return None

    class _Resource:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    class _Chat:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def close(self) -> None:
            closed.append("chat")

    class _Resolver:
        @staticmethod
        def from_chunk_map(**_kwargs: object) -> object:
            raise RuntimeError("anchor setup failed")

    monkeypatch.setattr(entrypoint, "load_verified_evaluation_runtime_policy", lambda: {"fingerprint": "a" * 64})
    monkeypatch.setattr(entrypoint, "preflight_isolated_evaluation", lambda **_kwargs: (_Mapping(), ()))
    monkeypatch.setattr(entrypoint, "_provenance_contract", lambda **_kwargs: object())
    monkeypatch.setattr(entrypoint.DatabaseSettings, "from_environment", lambda: object())
    monkeypatch.setattr(entrypoint, "create_session_factory", lambda _settings: object())
    monkeypatch.setattr(entrypoint, "preflight_isolated_evaluation_schema", lambda **_kwargs: None)
    monkeypatch.setattr(entrypoint.RavenChatServiceSettings, "from_environment", lambda: SimpleNamespace(site="site"))
    monkeypatch.setattr(entrypoint.ServiceAuthSettings, "from_environment", lambda: object())
    monkeypatch.setattr(
        entrypoint,
        "compose_native_library_context",
        lambda **_kwargs: (object(), _Resource("pipeline"), _Resource("reranker")),
    )
    monkeypatch.setattr(entrypoint, "MedMoHttpChatClient", _Chat)
    monkeypatch.setattr(entrypoint, "FrozenManifestAnchorResolver", _Resolver)

    with pytest.raises(RuntimeError, match="anchor setup failed"):
        asyncio.run(entrypoint.run_isolated_evaluation(
            dataset_path=tmp_path / "dataset.json",
            expected_dataset_version="v1",
            expected_dataset_sha256="a" * 64,
            chunk_map_path=tmp_path / "chunks.json",
            source_manifest_path=tmp_path / "sources.json",
            mapping_path=tmp_path / "mapping.json",
            artifact_path=tmp_path / "ledger.json",
            expected_chunk_map_version="chunks-v1",
            expected_chunk_map_sha256="b" * 64,
            expected_source_manifest_version="sources-v1",
            expected_source_manifest_sha256="c" * 64,
        ))
    assert closed == ["chat", "pipeline", "reranker"]


def test_reranker_gate_changes_require_a_new_frozen_receipt(tmp_path, monkeypatch):
    import scr.integrations.raven_job_service as jobs
    policy = _runtime_policy(rerank=True)
    policy['reranker_calibration'] = dict(enabled=True, sha256='a'*64,
        calibration_version='development-v1', min_relevance=0.5, transform='sigmoid-v1', format='reranker-calibration-v3', evidence_sha256='b'*64, development_dataset_sha256='c'*64)
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(policy))
    path.chmod(0o600)
    monkeypatch.setenv('RAVEN_EVALUATION_POLICY_PATH', str(path))
    monkeypatch.setattr(jobs, 'native_library_runtime_policy_evidence', lambda: policy)
    before = load_verified_evaluation_runtime_policy()['fingerprint']
    for field, changed in [('sha256', 'b'*64), ('min_relevance', 0.6), ('calibration_version', 'development-v2')]:
        actual = json.loads(json.dumps(policy))
        actual['reranker_calibration'][field] = changed
        monkeypatch.setattr(jobs, 'native_library_runtime_policy_evidence', lambda: actual)
        with pytest.raises(EvaluationContractError, match='does not match'):
            load_verified_evaluation_runtime_policy()
    path.write_text(json.dumps(actual))
    assert load_verified_evaluation_runtime_policy()['fingerprint'] != before


@pytest.mark.parametrize('change', [dict(min_relevance=True), dict(min_relevance=1.1),
    dict(transform='min-max'), dict(sha256='bad')])
def test_invalid_reranker_gate_policy_is_rejected(change):
    policy = _runtime_policy(rerank=True)
    policy['reranker_calibration'] = dict(enabled=True, sha256='a'*64,
        calibration_version='development-v1', min_relevance=0.5, transform='sigmoid-v1', format='reranker-calibration-v3', evidence_sha256='b'*64, development_dataset_sha256='c'*64)
    policy['reranker_calibration'].update(change)
    with pytest.raises(EvaluationContractError):
        entrypoint._normalize_runtime_policy(policy)


def test_structured_output_mode_cannot_change_under_old_receipt(tmp_path, monkeypatch):
    import scr.integrations.raven_job_service as jobs
    policy = _runtime_policy()
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(policy)); path.chmod(0o600)
    monkeypatch.setenv('RAVEN_EVALUATION_POLICY_PATH', str(path))
    actual = {**policy, 'structured_answer': {'enabled': True, 'contract_sha256': 'a'*64}}
    monkeypatch.setattr(jobs, 'native_library_runtime_policy_evidence', lambda: actual)
    with pytest.raises(EvaluationContractError, match='does not match'):
        load_verified_evaluation_runtime_policy()
    path.write_text(json.dumps(actual))
    assert load_verified_evaluation_runtime_policy()['policy']['structured_answer']['enabled']


def test_structured_policy_hash_binds_only_the_image_v3_schema_variants(monkeypatch):
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    policy = jobs.native_library_runtime_policy_evidence()
    structured = entrypoint._normalize_runtime_policy(policy)["structured_answer"]

    assert structured["enabled"] is True
    # Only the v3 educational image contract is structured (2026-11-02).
    for image_only in (False, True):
        value = jobs._structured_answer_response_format(image_only=image_only)
        assert value["json_schema"]["name"] == "raven_library_image_educational_v3"
        assert "visual_observation" not in value["json_schema"]["schema"]["properties"]["kind"]["enum"]
    assert policy["query_rewrite"] == {"enabled": False}


def test_the_runtime_policy_binds_the_active_prompt_system_contract(monkeypatch):
    import scr.integrations.raven_job_service as jobs
    from scr.stores.library.retrieval_context import (
        source_grounded_prompt_contract_evidence,
        source_grounded_v10_prompt_contract_evidence,
    )

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    monkeypatch.delenv("RAVEN_PROMPT_SYSTEM", raising=False)
    assert jobs.native_library_runtime_policy_evidence()["prompt_contract"] == dict(source_grounded_prompt_contract_evidence())
    monkeypatch.setenv("RAVEN_PROMPT_SYSTEM", "v10")
    assert jobs.native_library_runtime_policy_evidence()["prompt_contract"] == dict(source_grounded_v10_prompt_contract_evidence())


def test_fresh_verified_ui_cases_cannot_be_auto_dispatched_as_affected_cases():
    root = Path(__file__).resolve().parents[4]
    path = root/'test/evaluation/ophthalmology_validation.v2.json'
    cases = load_frozen_cases(path, expected_dataset_version=json.loads(path.read_text())['dataset_version'])
    for case in cases:
        if case.dispatch_mode == 'verified_ui':
            with pytest.raises(EvaluationContractError, match='reserved UI'):
                entrypoint._validate_affected_case_ids(cases=cases, affected_case_ids=frozenset({case.case_id}))
    entrypoint._validate_affected_case_ids(cases=cases, affected_case_ids=frozenset({cases[0].case_id}))


def test_preflight_fresh_ui_ids_does_not_require_historical_ids(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[4]
    path = root/'test/evaluation/ophthalmology_validation.v2.json'
    monkeypatch.setattr(entrypoint.IsolatedEvaluationMapping, 'from_path', lambda _: SimpleNamespace(selections_by_case={}))
    _, cases = preflight_isolated_evaluation(dataset_path=path, expected_dataset_version=json.loads(path.read_text())['dataset_version'], expected_dataset_sha256=sha256(path.read_bytes()).hexdigest(), mapping_path=tmp_path/'unused')
    assert len(cases) == 30


def test_extraction_policy_receipt_rejects_missing_or_stale_policy():
    policy=_runtime_policy()
    assert entrypoint._normalize_runtime_policy(policy)['extraction_quality_policy']['version']=='arabic-sensitive-cross-parser-v1'
    policy['extraction_quality_policy']['config_sha256']='0'*64
    with pytest.raises(EvaluationContractError,match='extraction quality'):
        entrypoint._normalize_runtime_policy(policy)
    policy.pop('extraction_quality_policy')
    with pytest.raises(EvaluationContractError): entrypoint._normalize_runtime_policy(policy)


def test_extraction_implementation_bytes_change_policy_and_missing_source_fails_closed(monkeypatch,tmp_path):
    import scr.stores.documents.pdf_quality_policy as policy
    original=policy.pdf_extraction_quality_policy_evidence()
    source=Path(policy.__file__)
    (tmp_path/'pdf_quality_policy.py').write_bytes(source.read_bytes())
    extractor=tmp_path/'extraction.py'
    extractor.write_bytes(source.with_name('extraction.py').read_bytes())
    monkeypatch.setattr(policy,'__file__',str(tmp_path/'pdf_quality_policy.py'))
    assert policy.pdf_extraction_quality_policy_evidence()==original
    extractor.write_bytes(extractor.read_bytes()+b'\n# altered gate implementation\n')
    changed=policy.pdf_extraction_quality_policy_evidence()
    assert changed['implementation_sha256']!=original['implementation_sha256']
    assert changed['config_sha256']==original['config_sha256']
    runtime=_runtime_policy();runtime['extraction_quality_policy']=original
    with pytest.raises(EvaluationContractError,match='extraction quality'):
        entrypoint._normalize_runtime_policy(runtime)
    extractor.unlink()
    with pytest.raises(ValueError,match='unavailable'): policy.pdf_extraction_quality_policy_evidence()
    extractor.write_bytes(b"x"*(1024*1024+1))
    with pytest.raises(ValueError,match='invalid'): policy.pdf_extraction_quality_policy_evidence()


def test_signed_capture_writer_is_opaque_0600_and_never_overwrites(tmp_path):
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as embedding_revision
    from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as reranker_revision
    candidate = SimpleNamespace(
        point_id=UUID("11111111-1111-1111-1111-111111111111"), resource_id=_RESOURCE,
        version_id=UUID("33333333-3333-3333-3333-333333333333"), chunk_index=0,
        retrieval_rank=1, extraction_manifest_sha256="a" * 64, chunk_policy_sha256="b" * 64,
        text_sha256="c" * 64, raw_reranker_score=0.25,
    )
    execution = SimpleNamespace(capture_status="captured_pending_export", capture_query_sha256="d" * 64,
        capture_rerank_query_sha256="e" * 64,
        capture_embedding_revision=embedding_revision, capture_reranker_revision=reranker_revision,
        capture_candidates=(candidate,))
    path = tmp_path / "capture.json"
    payload = entrypoint.write_signed_retrieval_rerank_capture(artifact_path=path, execution=execution)
    assert payload["candidates"][0]["text_sha256"] == "c" * 64
    assert payload["format"] == "signed-retrieval-rerank-capture-v2"
    assert payload["query_sha256"] == "d" * 64 and payload["rerank_query_sha256"] == "e" * 64
    assert "Source-backed fact" not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    prior = path.read_bytes()
    with pytest.raises(EvaluationContractError, match="already exists"):
        entrypoint.write_signed_retrieval_rerank_capture(artifact_path=path, execution=execution)
    assert path.read_bytes() == prior


def test_signed_capture_writer_rejects_duplicate_identity_and_huge_score(tmp_path):
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as embedding_revision
    from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as reranker_revision
    base = dict(resource_id=_RESOURCE, version_id=UUID("33333333-3333-3333-3333-333333333333"), chunk_index=0,
        extraction_manifest_sha256="a" * 64, chunk_policy_sha256="b" * 64, text_sha256="c" * 64)
    execution = SimpleNamespace(capture_status="captured_pending_export", capture_query_sha256="d" * 64,
        capture_rerank_query_sha256="e" * 64,
        capture_embedding_revision=embedding_revision, capture_reranker_revision=reranker_revision,
        capture_candidates=(
            SimpleNamespace(**base, point_id=UUID("11111111-1111-1111-1111-111111111111"), retrieval_rank=1, raw_reranker_score=0.1),
            SimpleNamespace(**base, point_id=UUID("22222222-2222-2222-2222-222222222222"), retrieval_rank=2, raw_reranker_score=10**10000),
        ))
    with pytest.raises(EvaluationContractError, match="candidate"):
        entrypoint.write_signed_retrieval_rerank_capture(artifact_path=tmp_path / "capture.json", execution=execution)


def test_signed_capture_writer_round_trips_existing_structural_validator(tmp_path):
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as embedding_revision
    from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as reranker_revision
    from tools.evaluate_semantic_chunking import load_signed_retrieval_rerank_capture
    query = "user: immutable test query"
    rerank_query = "immutable test query"
    candidate = SimpleNamespace(point_id=UUID("11111111-1111-1111-1111-111111111111"), resource_id=_RESOURCE,
        version_id=UUID("33333333-3333-3333-3333-333333333333"), chunk_index=0, retrieval_rank=1,
        extraction_manifest_sha256="a" * 64, chunk_policy_sha256="b" * 64, text_sha256="c" * 64, raw_reranker_score=-0.25)
    execution = SimpleNamespace(capture_status="captured_pending_export", capture_query_sha256=sha256(query.encode()).hexdigest(),
        capture_rerank_query_sha256=sha256(rerank_query.encode()).hexdigest(),
        capture_embedding_revision=embedding_revision, capture_reranker_revision=reranker_revision, capture_candidates=(candidate,))
    path = tmp_path / "capture.json"
    entrypoint.write_signed_retrieval_rerank_capture(artifact_path=path, execution=execution)
    parsed = load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)
    assert parsed.candidates[0].chunk_index == 0
    assert parsed.raw_reranker_scores == ((candidate.point_id, -0.25),)
    assert parsed.query_sha256 == sha256(query.encode()).hexdigest()
    assert parsed.rerank_query_sha256 == sha256(rerank_query.encode()).hexdigest()
    # The search query and the reranker query are separate bindings: the
    # labelled search text cannot stand in for the bare reranker text.
    with pytest.raises(ValueError, match="rerank query does not match"):
        load_signed_retrieval_rerank_capture(path, query=query, rerank_query=query)


@pytest.mark.parametrize("rerank_hash", [None, "", "e" * 63, "E" * 64, 7])
def test_signed_capture_writer_refuses_a_missing_rerank_query_hash(tmp_path, rerank_hash):
    """M9.7: a capture that does not bind the reranker's own query is not written."""
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as embedding_revision
    from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as reranker_revision
    candidate = SimpleNamespace(point_id=UUID("11111111-1111-1111-1111-111111111111"), resource_id=_RESOURCE,
        version_id=UUID("33333333-3333-3333-3333-333333333333"), chunk_index=0, retrieval_rank=1,
        extraction_manifest_sha256="a" * 64, chunk_policy_sha256="b" * 64, text_sha256="c" * 64, raw_reranker_score=0.5)
    fields = dict(capture_status="captured_pending_export", capture_query_sha256="d" * 64,
        capture_embedding_revision=embedding_revision, capture_reranker_revision=reranker_revision, capture_candidates=(candidate,))
    if rerank_hash is not None:
        fields["capture_rerank_query_sha256"] = rerank_hash
    path = tmp_path / "capture.json"
    with pytest.raises(EvaluationContractError, match="retrieval capture provenance is unavailable"):
        entrypoint.write_signed_retrieval_rerank_capture(artifact_path=path, execution=SimpleNamespace(**fields))
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("rerank", [
    {"enabled": True, "timeout_seconds": 20},
    {"enabled": True, "timeout_seconds": 20, "query_construction": "labelled-search-query-v0"},
    {"enabled": True, "timeout_seconds": 20, "query_construction": None},
])
def test_runtime_policy_refuses_a_rerank_section_without_the_bare_question_construction(rerank):
    """M9.7: a receipt from before bare-question reranking cannot authorize a run."""
    policy = _runtime_policy(rerank=True)
    assert entrypoint._normalize_runtime_policy(policy)["rerank"]["query_construction"] == "bare-question-v1"
    policy["rerank"] = rerank
    with pytest.raises(EvaluationContractError, match="reranker query construction does not match"):
        entrypoint._normalize_runtime_policy(policy)


def test_runtime_policy_refuses_a_v2_reranker_calibration_receipt():
    policy = _runtime_policy(rerank=True)
    policy["reranker_calibration"] = dict(enabled=True, sha256="a"*64,
        calibration_version="development-v1", min_relevance=0.5, transform="sigmoid-v1",
        format="reranker-calibration-v3", evidence_sha256="b"*64, development_dataset_sha256="c"*64)
    assert entrypoint._normalize_runtime_policy(policy)["reranker_calibration"]["format"] == "reranker-calibration-v3"
    policy["reranker_calibration"]["format"] = "reranker-calibration-v2"
    with pytest.raises(EvaluationContractError, match="reranker calibration is invalid"):
        entrypoint._normalize_runtime_policy(policy)


def test_signed_capture_writer_missing_revision_leaves_no_artifact(tmp_path):
    execution = SimpleNamespace(capture_status="not_captured_missing_provider_revision", capture_query_sha256=None,
        capture_embedding_revision=None, capture_reranker_revision=None, capture_candidates=())
    path = tmp_path / "capture.json"
    with pytest.raises(EvaluationContractError, match="unavailable"):
        entrypoint.write_signed_retrieval_rerank_capture(artifact_path=path, execution=execution)
    assert not path.exists()


# ---------------------------------------------------------------------------
# Search-profile scoping (P13).  Both isolated entrypoints below construct the
# evaluation runtime that names the ``recall`` sweep, and the live student job
# runner must never name it.  These are static checks on purpose: they hold
# without a database, a Qdrant, a signed client or a single paid call.
# ---------------------------------------------------------------------------


def _prepare_call_keywords(module) -> list[frozenset[str]]:
    """Every keyword set passed to an ``….prepare(…)`` call in one module.

    ``functools.partial(obj.prepare, …)`` counts as such a call: that is how
    the native job runner reaches the assembler across a thread boundary, so
    looking only at direct calls would miss the one site that matters.
    """

    import ast
    import inspect

    def _is_prepare(node) -> bool:
        return isinstance(node, ast.Attribute) and node.attr == "prepare"

    found: list[frozenset[str]] = []
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if not isinstance(node, ast.Call):
            continue
        if _is_prepare(node.func):
            found.append(frozenset(keyword.arg for keyword in node.keywords if keyword.arg))
        elif node.args and _is_prepare(node.args[0]):
            found.append(frozenset(keyword.arg for keyword in node.keywords if keyword.arg))
    return found


def test_both_isolated_entrypoints_construct_the_recall_profile_runtime() -> None:
    """The answer run and the retrieval-only run share one widened runtime.

    The entrypoints build the assembler through
    ``compose_native_library_context``, which the live student path uses too,
    so the sweep width cannot be set there. It is set by the runtime both
    entrypoints construct, and this pins that both of them construct it.
    """

    import ast
    import inspect

    from scr.stores.library.evaluation_runtime import (
        EVALUATION_SEARCH_PROFILE,
        IsolatedNativeLibraryEvaluationRuntime,
    )
    from scr.stores.library.qdrant import SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL

    assert entrypoint.IsolatedNativeLibraryEvaluationRuntime is IsolatedNativeLibraryEvaluationRuntime
    assert EVALUATION_SEARCH_PROFILE == SEARCH_PROFILE_RECALL != SEARCH_PROFILE_LIVE

    tree = ast.parse(inspect.getsource(entrypoint))
    constructing = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "IsolatedNativeLibraryEvaluationRuntime"
            for call in ast.walk(node)
        )
    }
    assert constructing == {"run_isolated_evaluation", "run_isolated_retrieval_evaluation"}


def test_the_student_job_runner_never_names_a_search_profile() -> None:
    """No student-facing path may request the recall sweep.

    The native job runner and the evaluation runtime share one assembler
    instance, so the only thing separating a student request from the wider
    sweep is that the runner names no profile and therefore inherits the live
    default. A regression that added one here would widen every student
    search; this is the assertion that catches it.
    """

    import scr.integrations.raven_job_service as job_service
    import scr.stores.library.evaluation_runtime as evaluation_runtime

    student_calls = _prepare_call_keywords(job_service)
    assert student_calls, "the native job runner's assembler call was not found"
    assert all("search_profile" not in keywords for keywords in student_calls)

    # The mirror image, so the test cannot pass by the keyword having been
    # removed everywhere: every evaluation-side call still names it.
    evaluation_calls = _prepare_call_keywords(evaluation_runtime)
    assert evaluation_calls and all(
        "search_profile" in keywords for keywords in evaluation_calls
    )


# M13 T18: the retrieval cycle is bound by the receipt, and the retired
# evaluation-gated "neighbours as separate sources" receipt refuses.


def test_runtime_policy_binds_the_retrieval_cycle():
    policy = _runtime_policy(rerank=True)
    assert entrypoint._normalize_runtime_policy(policy)["retrieval_cycle"] == {
        "candidates": 20, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2, "min_relevance": 0.1,
        "near_duplicate_threshold": 0.8,
    }
    policy["retrieval_cycle"] = {"candidates": 30, "keep": 5, "neighbor_seeds": 0, "neighbors_per_seed": 2}
    policy["neighbors"] = {"enabled": False}
    normalized = entrypoint._normalize_runtime_policy(policy)["retrieval_cycle"]
    # A receipt frozen before the relevance floor (2026-11-03) states no floor,
    # and one frozen before the near-duplicate threshold (2026-11-10) keeps every duplicate.
    assert normalized["candidates"] == 30 and normalized["min_relevance"] is None
    assert normalized["near_duplicate_threshold"] is None


@pytest.mark.parametrize("cycle", [
    None,
    {"candidates": 20, "keep": 3, "neighbor_seeds": 3},
    {"candidates": 20, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2, "extra": 1},
    {"candidates": 51, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2},
    {"candidates": 2, "keep": 3, "neighbor_seeds": 2, "neighbors_per_seed": 2},
    {"candidates": 20, "keep": 3, "neighbor_seeds": 4, "neighbors_per_seed": 2},
    {"candidates": 20, "keep": True, "neighbor_seeds": 1, "neighbors_per_seed": 2},
    {"candidates": "20", "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2},
    {"candidates": 20, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2, "min_relevance": 1.5},
    {"candidates": 20, "keep": 3, "neighbor_seeds": 3, "neighbors_per_seed": 2, "min_relevance": "0.1"},
])
def test_runtime_policy_refuses_a_missing_or_impossible_retrieval_cycle(cycle):
    policy = _runtime_policy(rerank=True)
    if cycle is None:
        policy.pop("retrieval_cycle")
    else:
        policy["retrieval_cycle"] = cycle
    with pytest.raises(EvaluationContractError, match="runtime policy is invalid"):
        entrypoint._normalize_runtime_policy(policy)


@pytest.mark.parametrize("neighbors", [
    # The retired mode: neighbours as separate sources behind an evaluation hash.
    {"enabled": True, "timeout_seconds": 15, "evaluation_sha256": "a" * 64},
    {"enabled": True, "timeout_seconds": 15, "context": "separate-sources-v0"},
    # Enabled neighbours must match a cycle that widens sources, and back.
    {"enabled": False},
])
def test_runtime_policy_refuses_a_neighbour_section_that_does_not_match_the_merge(neighbors):
    policy = _runtime_policy(rerank=True)
    policy["neighbors"] = neighbors
    with pytest.raises(EvaluationContractError, match="runtime policy is invalid"):
        entrypoint._normalize_runtime_policy(policy)
