"""Short-transaction, owner-scoped persistence for ``model_runs``.

``model_runs`` belongs to the ``answering`` slice: one row per real Gateway
model invocation, started before dispatch, finished after it, and bound to the
callback-confirmed Raven reply.  These writes lived on ``AnalyticsRepository``
until 2026-10-11 (the user's decision ق-ل).  They moved unchanged except for
their exception names, so the answering slice's telemetry writer
(``scr/integrations/model_telemetry.py``) no longer imports ``analytics``.
Analytics reads the table only through ``answer_read_model.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import LargeBinary, String, and_, cast, select
from sqlalchemy.orm import Session

from scr.stores.access import StudentAccessContext

from scr.DB.models.base import utc_now
from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.DB.validation import validate_access_user_id, validate_uuid
from .ownership import DevSessionOwner
from .raven_provenance import canonical_raven_provenance_key


# The ``chats``/``messages`` projection is dropped at the Alembic head
# (``20261002_retire_legacy_chat_projection``), and the legacy RAG controller
# path whose telemetry wrote projection-sourced runs was retired on
# 2026-10-06.  Every projection arm refuses with this one message instead of
# querying a dropped table.
_RETIRED_PROJECTION = "the legacy chat projection was retired; only native Raven sources are accepted"


class ModelRunConflict(ValueError):
    """A model run ID or immutable run binding conflicts."""


class ModelRunNotFound(PermissionError):
    """A model run, or the native source it must match, is absent or inaccessible."""


class ModelRunRepository:
    """Repositories never commit; callers keep each database write transaction short."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def start_model_run(self, *, owner: StudentAccessContext | DevSessionOwner, payload: ModelRunStart) -> ModelRun:
        """Persist the pre-dispatch run for a verified native Raven source.

        A projection (``chat_id``) source is refused: its ``chats``/``messages``
        tables are dropped at the Alembic head, and the legacy RAG telemetry
        that started such runs was retired on 2026-10-06.
        """
        native = payload.native_ref
        if native is None:
            raise ModelRunNotFound(_RETIRED_PROJECTION)
        self._assert_native_owner(owner, native)
        existing = self._session.get(ModelRun, payload.run_id)
        if existing is not None:
            self._assert_same_start(existing, payload)
            return existing
        native_key = (
            canonical_raven_provenance_key(
                record_type="model_run",
                values=(
                    native.owner_user_id, native.site, native.channel_id,
                    native.message_id, str(payload.native_source_revision), str(payload.run_id),
                ),
            )
            if native is not None else None
        )
        run = ModelRun(
            id=payload.run_id,
            chat_id=payload.chat_id,
            raven_owner_user_id=native.owner_user_id if native else None,
            raven_site=native.site if native else None,
            raven_channel_id=native.channel_id if native else None,
            raven_triggering_message_id=native.message_id if native else None,
            raven_source_revision=payload.native_source_revision if native else None,
            raven_provenance_key=native_key,
            triggering_message_id=payload.triggering_message_id,
            logical_request_id=payload.logical_request_id,
            invocation_kind=payload.invocation_kind,
            outcome="started",
            provider=payload.provider,
            configured_model=payload.configured_model,
            prompt_version=payload.prompt_version,
            prompt_messages=([message.model_dump(mode="json") for message in payload.prompt_messages]
                             if payload.prompt_messages is not None else None),
            request_parameters=(payload.request_parameters.model_dump(mode="json")
                                if payload.request_parameters is not None else None),
            input_attachment=(payload.input_attachment.model_dump(mode="json")
                              if payload.input_attachment is not None else None),
        )
        self._session.add(run)
        return run

    def finish_model_run(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        run_id: UUID,
        payload: ModelRunFinish,
        native_ref: RavenMessageRef | None = None,
        native_source_revision: int = 0,
    ) -> ModelRun:
        validate_uuid(run_id, "run_id")
        run = self._session.scalar(select(ModelRun).where(ModelRun.id == run_id).with_for_update())
        if run is None:
            raise ModelRunNotFound("model run is not accessible")
        # Native rows have no fabricated Chat and are authorized from their
        # complete provenance.  A projection row (``chat_id`` set) cannot exist
        # at the head -- ``20261002`` refused to retire the projection while
        # any ``model_runs.chat_id`` was set -- and is refused if one does.
        if run.chat_id is not None:
            raise ModelRunNotFound(_RETIRED_PROJECTION)
        self._assert_native_run_owner(owner, run)
        if native_ref is None:
            raise ModelRunNotFound("verified native source is required to finish this run")
        if (run.raven_owner_user_id, run.raven_site, run.raven_channel_id, run.raven_triggering_message_id, run.raven_source_revision) != (
            native_ref.owner_user_id, native_ref.site, native_ref.channel_id, native_ref.message_id, native_source_revision,
        ):
            raise ModelRunNotFound("native source does not match this model run")
        if run.outcome != "started":
            self._assert_same_finish(run, payload)
            return run
        run.outcome = payload.outcome
        run.gateway_request_id = payload.gateway_request_id
        run.upstream_http_status = payload.upstream_http_status
        run.failure_kind = payload.failure_kind
        run.returned_model = payload.returned_model
        run.completed_at = _database_utc(payload.completed_at or utc_now())
        run.latency_ms = payload.latency_ms
        run.input_tokens = payload.input_tokens
        run.output_tokens = payload.output_tokens
        run.total_tokens = payload.total_tokens
        run.cached_tokens = payload.cached_tokens
        run.usage_source = payload.usage_source
        run.finish_reason = payload.finish_reason
        return run

    def bind_native_model_run_answer(
        self,
        *,
        owner: StudentAccessContext,
        run_id: UUID,
        native_answer: RavenMessageRef,
    ) -> ModelRun:
        """Bind only the callback-confirmed Raven answer reference.

        This is idempotent for the same native reply and never invents a
        projected Message UUID.
        """
        validate_uuid(run_id, "run_id")
        run = self._session.scalar(select(ModelRun).where(ModelRun.id == run_id).with_for_update())
        if run is None or run.chat_id is not None:
            raise ModelRunNotFound("native model run is not accessible")
        self._assert_native_run_owner(owner, run)
        if (run.raven_owner_user_id, run.raven_site, run.raven_channel_id) != (
            native_answer.owner_user_id, native_answer.site, native_answer.channel_id,
        ):
            raise ModelRunNotFound("native answer does not belong to this run")
        if run.outcome != "succeeded":
            raise ModelRunConflict("only a succeeded native run can bind a callback receipt")
        if run.raven_answer_message_id is not None and run.raven_answer_message_id != native_answer.message_id:
            raise ModelRunConflict("native model run is already bound to another answer")
        run.raven_answer_message_id = native_answer.message_id
        return run

    def reconcile_native_answer_run(
        self, *, owner: StudentAccessContext, logical_request_id: str, native_answer: RavenMessageRef
    ) -> ModelRun | None:
        """Bind exactly the callback receipt's succeeded answer run, never a guess."""
        try:
            job_id = UUID(logical_request_id)
        except (TypeError, ValueError):
            raise ModelRunConflict("native logical request ID must be a job UUID") from None
        job = self._session.get(RagChatJob, job_id)
        if (
            job is None or job.kind != "answer" or job.chat_id is not None
            or job.owner_user_id != native_answer.owner_user_id or job.site != native_answer.site
            or job.channel_id != native_answer.channel_id
            or job.state != "delivered"
            or job.raven_reply_message_id != native_answer.message_id
        ):
            raise ModelRunNotFound("native delivery receipt does not match a durable answer job")
        runs = list(self._session.scalars(
            select(ModelRun).where(
                ModelRun.chat_id.is_(None),
                ModelRun.logical_request_id == logical_request_id,
                ModelRun.invocation_kind == "answer",
                ModelRun.outcome == "succeeded",
                ModelRun.raven_owner_user_id == native_answer.owner_user_id,
                ModelRun.raven_site == native_answer.site,
                ModelRun.raven_channel_id == native_answer.channel_id,
                ModelRun.raven_triggering_message_id == job.question_message_id,
                ModelRun.raven_source_revision == job.source_revision,
            ).with_for_update()
        ))
        if not runs:
            return None
        if len(runs) != 1:
            raise ModelRunConflict("native logical request ID has ambiguous succeeded runs")
        return self.bind_native_model_run_answer(owner=owner, run_id=runs[0].id, native_answer=native_answer)

    def reconcile_unbound_raven_answer_runs(
        self, *, limit: int = 100, native_only: bool | None = True
    ) -> int:
        """Repair committed native Raven replies without another model request.

        Only callback-delivered jobs whose Raven reply is already recorded are
        eligible.  The scan is native-only: the projection arm (``chat_id``
        runs bound to a projected ``messages`` reply) was retired with that
        schema.  ``native_only`` survives for callers that still pass it; the
        retired legacy-only scan (``False``) is refused rather than silently
        widened.
        """

        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if native_only is False:
            raise ValueError("the legacy projection reconciliation was retired; only native runs are reconciled")
        if native_only is not None and native_only is not True:
            raise ValueError("native_only must be True or None")
        # The durable job ID is stored as a native UUID on MariaDB but as a
        # canonical string in model telemetry. Compare byte strings after
        # rendering the UUID: this avoids a database-default collation join
        # (the test and production schemas may use different collations).
        # It also remains portable to SQLite/PostgreSQL without assuming a
        # server-specific UUID parser or collation name.
        job_request_key = cast(cast(RagChatJob.id, String(36)), LargeBinary)
        run_request_key = cast(ModelRun.logical_request_id, LargeBinary)
        native_candidate = and_(
            ModelRun.chat_id.is_(None), ModelRun.raven_answer_message_id.is_(None),
            RagChatJob.chat_id.is_(None), RagChatJob.state == "delivered",
            RagChatJob.raven_reply_message_id.is_not(None),
            ModelRun.raven_owner_user_id == RagChatJob.owner_user_id,
            ModelRun.raven_site == RagChatJob.site,
            ModelRun.raven_channel_id == RagChatJob.channel_id,
            ModelRun.raven_triggering_message_id == RagChatJob.question_message_id,
            ModelRun.raven_source_revision == RagChatJob.source_revision,
        )
        candidates = list(
            self._session.scalars(
                select(ModelRun)
                .join(RagChatJob, job_request_key == run_request_key)
                .where(
                    ModelRun.invocation_kind == "answer",
                    ModelRun.outcome == "succeeded",
                    ModelRun.logical_request_id.is_not(None),
                    native_candidate,
                )
                .order_by(ModelRun.completed_at.asc(), ModelRun.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        repaired = 0
        for run in candidates:
            try:
                job_id = UUID(run.logical_request_id or "")
            except ValueError:
                continue
            try:
                # One stale/conflicting receipt must not roll back another
                # valid repair selected by this bounded maintenance pass.
                with self._session.begin_nested():
                    job = self._session.get(RagChatJob, job_id)
                    if job is None or job.kind != "answer":
                        continue
                    owner = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
                    if job.chat_id is not None:
                        continue
                    if job.state != "delivered" or not all((job.site, job.channel_id, job.raven_reply_message_id)):
                        continue
                    # ``run`` was selected through this exact durable job
                    # ID. Bind that row directly rather than re-querying
                    # every succeeded run for the logical request: the
                    # latter can be skipped by a concurrent maintenance
                    # pass and starve later limit-one repairs.
                    if (
                        run.raven_owner_user_id != job.owner_user_id
                        or run.raven_site != job.site
                        or run.raven_channel_id != job.channel_id
                        or run.raven_triggering_message_id != job.question_message_id
                        or run.raven_source_revision != job.source_revision
                    ):
                        continue
                    native_answer = RavenMessageRef(
                        owner_user_id=job.owner_user_id,
                        site=job.site,
                        channel_id=job.channel_id,
                        message_id=job.raven_reply_message_id,
                    )
                    self.bind_native_model_run_answer(
                        owner=owner, run_id=run.id, native_answer=native_answer,
                    )
                    repaired += 1
            except (ModelRunConflict, ModelRunNotFound):
                continue
        return repaired

    @staticmethod
    def _assert_native_owner(owner: StudentAccessContext | DevSessionOwner, native: RavenMessageRef) -> None:
        if isinstance(owner, DevSessionOwner) or validate_access_user_id(owner.user_id) != native.owner_user_id:
            raise ModelRunNotFound("native Raven source is not accessible")

    @staticmethod
    def _assert_native_run_owner(owner: StudentAccessContext | DevSessionOwner, run: ModelRun) -> None:
        if isinstance(owner, DevSessionOwner) or run.raven_owner_user_id != validate_access_user_id(owner.user_id):
            raise ModelRunNotFound("native model run is not accessible")

    @staticmethod
    def _assert_same_start(run: ModelRun, payload: ModelRunStart) -> None:
        prompt_messages = (
            [message.model_dump(mode="json") for message in payload.prompt_messages]
            if payload.prompt_messages is not None
            else None
        )
        request_parameters = (
            payload.request_parameters.model_dump(mode="json") if payload.request_parameters is not None else None
        )
        input_attachment = (
            payload.input_attachment.model_dump(mode="json") if payload.input_attachment is not None else None
        )
        native = payload.native_ref
        if (run.chat_id, run.raven_owner_user_id, run.raven_site, run.raven_channel_id,
            run.raven_triggering_message_id, run.triggering_message_id, run.invocation_kind, run.provider,
            run.configured_model, run.logical_request_id, run.prompt_version, run.prompt_messages,
            run.request_parameters, run.input_attachment) != (
            payload.chat_id, native.owner_user_id if native else None, native.site if native else None,
            native.channel_id if native else None, native.message_id if native else None,
            payload.triggering_message_id, payload.invocation_kind, payload.provider, payload.configured_model,
            payload.logical_request_id, payload.prompt_version, prompt_messages, request_parameters, input_attachment,
        ):
            raise ModelRunConflict("model run ID is already bound to different data")

    @staticmethod
    def _assert_same_finish(run: ModelRun, payload: ModelRunFinish) -> None:
        fields = ("outcome", "gateway_request_id", "upstream_http_status", "failure_kind", "returned_model",
                  "latency_ms", "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
                  "usage_source", "finish_reason")
        if any(getattr(run, field) != getattr(payload, field) for field in fields):
            raise ModelRunConflict("model run is already finished with different data")


def _database_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)
