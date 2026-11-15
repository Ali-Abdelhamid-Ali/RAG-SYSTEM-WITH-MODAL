"""Retrieval-owned evidence absence under a composed job-matcher port."""
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from scr.DB.crud.retirement_absence_query import require_empty
from scr.DB.crud.retirement_retrieval_evidence import retrieval_key, remove_retrieval_evidence
from scr.DB.models.retrieval_result import RetrievalResult


@dataclass(frozen=True, slots=True)
class RetrievalAbsence:
    _matches_job: Callable

    def __post_init__(self):
        if not callable(self._matches_job):
            raise ValueError('retirement evidence matcher unavailable')

    def require_absent(self, session, binding, *, tenant_scope, category):
        if category != 'retrieval': raise ValueError('invalid absence proof category')
        fields = ['raven_owner_user_id', 'raven_site', 'raven_channel_id', 'chat_id',
                  'raven_query_message_id', 'raven_source_revision', 'query_message_id']
        model = RetrievalResult
        def belongs(values):
            row = SimpleNamespace(**dict(zip(fields, values)))
            return ((row.raven_owner_user_id, row.raven_site) == (binding.owner_user_id, binding.site)
                    and self._matches_job(session, retrieval_key(row), epoch=binding.identity_epoch))
        require_empty(session, [getattr(model, field) for field in fields],
            (model.raven_owner_user_id == binding.owner_user_id) & (model.raven_site == binding.site), belongs)

    def remove_evidence(self, session, binding):
        return remove_retrieval_evidence(session, binding, self._matches_job)
