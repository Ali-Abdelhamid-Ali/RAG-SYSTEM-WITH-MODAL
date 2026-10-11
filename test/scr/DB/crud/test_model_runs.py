"""Native ModelRun repository writers against guarded disposable MariaDB.

``crud/model_runs.py`` (``answering``) holds these writes since 2026-10-11; the
two tests moved here unchanged from ``test_analytics.py``.

The provider values below are synthetic fixture values.  They prove repository
persistence and NULL handling, not a provider call or provider verification.
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.model_runs import ModelRunConflict, ModelRunNotFound, ModelRunRepository
from scr.DB.models import ModelRun
from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext


def _native_reference(owner: str) -> RavenMessageRef:
    return RavenMessageRef(
        owner_user_id=owner,
        site="synthetic.test",
        channel_id=f"thread-{uuid4().hex}",
        message_id=f"source-{uuid4().hex}",
    )


@pytest.mark.non_rag_mariadb
def test_native_model_run_start_and_finish_commit_all_supplied_provider_metadata(
    migrated_native_schema,
) -> None:
    """Start commits before the simulated network gap; finish uses a new session."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = _native_reference(access.user_id)
    run_id = uuid4()
    logical_request_id = str(uuid4())

    with Session(migrated_native_schema) as session:
        ModelRunRepository(session).start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id,
                native_ref=reference,
                native_source_revision=1,
                invocation_kind="answer",
                provider="synthetic-provider",
                configured_model="synthetic-model",
                logical_request_id=logical_request_id,
                prompt_version="synthetic-prompt-v1",
                prompt_messages=[{"role": "user", "content": "synthetic question"}],
                request_parameters={"model": "synthetic-model", "max_tokens": 8},
            ),
        )
        session.commit()

    completed_at = datetime.now(UTC)
    with Session(migrated_native_schema) as session:
        ModelRunRepository(session).finish_model_run(
            owner=access,
            run_id=run_id,
            native_ref=reference,
            native_source_revision=1,
            payload=ModelRunFinish(
                outcome="succeeded",
                gateway_request_id="synthetic-gateway-request",
                upstream_http_status=200,
                returned_model="synthetic-returned-model",
                completed_at=completed_at,
                latency_ms=9,
                input_tokens=2,
                output_tokens=3,
                total_tokens=5,
                cached_tokens=0,
                usage_source="upstream_reported",
                finish_reason="stop",
            ),
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(ModelRun, run_id)
        assert stored is not None
        assert (
            stored.chat_id,
            stored.raven_owner_user_id,
            stored.raven_site,
            stored.raven_channel_id,
            stored.raven_triggering_message_id,
            stored.raven_source_revision,
            stored.raven_answer_message_id,
        ) == (
            None,
            access.user_id,
            reference.site,
            reference.channel_id,
            reference.message_id,
            1,
            None,
        )
        assert stored.raven_provenance_key and len(stored.raven_provenance_key) == 64
        assert (
            stored.logical_request_id,
            stored.gateway_request_id,
            stored.invocation_kind,
            stored.outcome,
            stored.upstream_http_status,
            stored.failure_kind,
            stored.provider,
            stored.configured_model,
            stored.returned_model,
            stored.prompt_version,
        ) == (
            logical_request_id,
            "synthetic-gateway-request",
            "answer",
            "succeeded",
            200,
            None,
            "synthetic-provider",
            "synthetic-model",
            "synthetic-returned-model",
            "synthetic-prompt-v1",
        )
        assert stored.prompt_messages == [{"role": "user", "content": "synthetic question"}]
        assert stored.request_parameters == {"model": "synthetic-model", "max_tokens": 8, "temperature": None}
        assert stored.input_attachment is None
        assert stored.started_at is not None
        # MariaDB DATETIME has no timezone payload; the repository normalized
        # the UTC instant before persistence and the dialect returns it naive.
        assert stored.completed_at == completed_at.replace(tzinfo=None)
        assert stored.started_at <= stored.completed_at
        assert (
            stored.latency_ms,
            stored.input_tokens,
            stored.output_tokens,
            stored.total_tokens,
            stored.cached_tokens,
            stored.usage_source,
            stored.finish_reason,
        ) == (9, 2, 3, 5, 0, "upstream_reported", "stop")


@pytest.mark.non_rag_mariadb
def test_native_model_run_failed_without_usage_keeps_unknown_fields_null(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = _native_reference(access.user_id)
    run_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = ModelRunRepository(session)
        repository.start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id, native_ref=reference, native_source_revision=0,
                invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            ),
        )
        repository.finish_model_run(
            owner=access, run_id=run_id, native_ref=reference, native_source_revision=0,
            payload=ModelRunFinish(outcome="failed", failure_kind="known_rejection"),
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(ModelRun, run_id)
        assert stored is not None
        assert stored.outcome == "failed"
        assert stored.failure_kind == "known_rejection"
        assert stored.completed_at is not None
        assert (
            stored.gateway_request_id, stored.upstream_http_status, stored.returned_model,
            stored.latency_ms, stored.input_tokens, stored.output_tokens, stored.total_tokens,
            stored.cached_tokens, stored.usage_source, stored.finish_reason,
        ) == (None, None, None, None, None, None, None, None, None, None)


def test_model_run_errors_keep_the_base_classes_every_caller_maps() -> None:
    """Callers map ``PermissionError`` to not-found and ``ValueError`` to conflict."""

    assert issubclass(ModelRunNotFound, PermissionError)
    assert issubclass(ModelRunConflict, ValueError)


@pytest.mark.non_rag_mariadb
def test_model_run_writer_refuses_projection_absent_conflicting_and_unsucceeded_binds(
    migrated_native_schema,
) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = _native_reference(access.user_id)
    run_id = uuid4()
    start = ModelRunStart(
        run_id=run_id, native_ref=reference, native_source_revision=1,
        invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
    )
    with Session(migrated_native_schema) as session:
        repository = ModelRunRepository(session)
        with pytest.raises(ModelRunNotFound, match="legacy chat projection was retired"):
            repository.start_model_run(owner=access, payload=ModelRunStart(
                run_id=uuid4(), chat_id=uuid4(), invocation_kind="answer",
                provider="synthetic-provider", configured_model="synthetic-model",
            ))
        with pytest.raises(ModelRunNotFound, match="not accessible"):
            repository.finish_model_run(
                owner=access, run_id=uuid4(), native_ref=reference, native_source_revision=1,
                payload=ModelRunFinish(outcome="failed"),
            )
        repository.start_model_run(owner=access, payload=start)
        session.flush()
        with pytest.raises(ModelRunConflict, match="already bound to different data"):
            repository.start_model_run(owner=access, payload=start.model_copy(update={"provider": "other-provider"}))
        answer = reference.model_copy(update={"message_id": f"answer-{uuid4().hex}"})
        with pytest.raises(ModelRunConflict, match="only a succeeded native run"):
            repository.bind_native_model_run_answer(owner=access, run_id=run_id, native_answer=answer)
        session.rollback()
