"""Locked answering job data for a retirement transaction."""
from dataclasses import dataclass, field
from sqlalchemy import event, select
from uuid import uuid4
from sqlalchemy.orm import object_session
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.crud.retirement_job_origin import classify_job_origin
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_job_trace import JobTraceInventory, TraceAnswerJob


@dataclass(frozen=True, slots=True)
class JobView:
    id: object
    site: str
    owner_user_id: str
    owner_identity_epoch: str | None
    channel_id: str
    question_message_id: str
    raven_reply_message_id: str | None
    kind: str
    chat_id: object
    source_revision: int
    _token: str | None = field(repr=False, compare=False)


def _view(row, token=None):
    return JobView(row.id, row.site, row.owner_user_id, row.owner_identity_epoch, row.channel_id,
                   row.question_message_id, row.raven_reply_message_id, row.kind, row.chat_id,
                   row.source_revision, token)


_ROWS = 'retirement_locked_jobs'
_LISTENER = 'retirement_locked_jobs_listener'


def _transaction(session):
    return session.get_nested_transaction() or session.get_transaction()


def _register_locked(session, row):
    transaction = _transaction(session)
    if transaction is None:
        raise RetirementOperationConflict('retirement job transaction unavailable')
    if not session.info.get(_LISTENER):
        @event.listens_for(session, 'after_transaction_end')
        def discard_rows(ended_session, ended_transaction):
            registry = ended_session.info.get(_ROWS, {})
            for token, (owner, _) in tuple(registry.items()):
                if owner is ended_transaction:
                    del registry[token]
            if not registry:
                ended_session.info.pop(_ROWS, None)
        session.info[_LISTENER] = True
    token = uuid4().hex
    session.info.setdefault(_ROWS, {})[token] = (transaction, row)
    return token


class RetirementJobData:
    def trace_inventory_rows(self, session, binding):
        rows = session.scalars(select(RagChatJob).where(
            RagChatJob.owner_user_id == binding.owner_user_id).with_for_update())
        answers, excluded = [], []
        scope = (binding.site, binding.owner_user_id, binding.identity_epoch)
        for row in rows:
            if row.owner_user_id != binding.owner_user_id:
                continue
            if (row.site, row.owner_user_id, row.owner_identity_epoch) == scope:
                answers.append(TraceAnswerJob(str(row.id), row.kind, row.channel_id, row.traceparent,
                    str(row.accepted_at) if row.accepted_at else None))
            else:
                excluded.append(str(row.id))
        return JobTraceInventory(tuple(answers), tuple(excluded))

    def current_jobs(self, session, binding):
        rows = session.scalars(select(RagChatJob).where(
            RagChatJob.site == binding.site, RagChatJob.owner_user_id == binding.owner_user_id,
            RagChatJob.owner_identity_epoch == binding.identity_epoch).with_for_update())
        return tuple(_view(row) for row in rows if (row.site, row.owner_user_id, row.owner_identity_epoch) ==
                     (binding.site, binding.owner_user_id, binding.identity_epoch))

    def unbound_jobs(self, session, binding):
        rows = session.scalars(select(RagChatJob).where(
            RagChatJob.site == binding.site, RagChatJob.owner_user_id == binding.owner_user_id,
            RagChatJob.owner_identity_epoch.is_(None)).with_for_update())
        return tuple(_view(row, _register_locked(session, row)) for row in rows if (row.site, row.owner_user_id) ==
                     (binding.site, binding.owner_user_id))

    def origin(self, session, job):
        return classify_job_origin(session, job)

    def bind_unbound(self, session, binding, jobs):
        transaction = _transaction(session)
        registry = session.info.get(_ROWS, {})
        locked = []
        for job in jobs:
            entry = registry.get(job._token)
            if entry is None or transaction is None or entry[0] is not transaction:
                raise RetirementOperationConflict('retirement job binding changed')
            row = entry[1]
            if (object_session(row) is not session or (row.site, row.owner_user_id, row.owner_identity_epoch) !=
                    (binding.site, binding.owner_user_id, None)):
                raise RetirementOperationConflict('retirement job binding changed')
            locked.append(row)
        for row in locked:
            row.owner_identity_epoch = binding.identity_epoch
        session.flush()
