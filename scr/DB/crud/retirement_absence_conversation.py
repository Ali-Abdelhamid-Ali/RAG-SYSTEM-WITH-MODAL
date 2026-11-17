"""Conversation-owned facts, checkpoints and feedback absence proof."""
from dataclasses import dataclass
from types import SimpleNamespace
from collections.abc import Callable
from sqlalchemy import or_
from scr.DB.crud.retirement_absence_query import require_empty
from scr.DB.crud.retirement_feedback_evidence import feedback_key, remove_feedback_evidence
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.user_memory_fact import UserMemoryFact


@dataclass(frozen=True, slots=True)
class ConversationAbsence:
    _matches_job: Callable

    def __post_init__(self):
        if not callable(self._matches_job):
            raise ValueError('retirement evidence matcher unavailable')

    def require_absent(self, session, binding, *, tenant_scope, category):
        owner, site, epoch = binding.owner_user_id, binding.site, binding.identity_epoch
        if category == 'facts':
            return self._facts(session, owner, site, epoch)
        if category == 'checkpoints':
            return self._checkpoints(session, owner, site, epoch)
        if category == 'feedback':
            return self._feedback(session, binding)
        raise ValueError('invalid absence proof category')

    def _facts(self, session, owner, site, epoch):
        model = UserMemoryFact
        require_empty(session, [model.user_id, model.raven_site, model.owner_identity_epoch],
            (model.user_id == owner) & or_(model.raven_site.is_(None), model.raven_site == site)
            & or_(model.owner_identity_epoch.is_(None), model.owner_identity_epoch == epoch),
            lambda row: row[0] == owner and row[1] in (None, site) and row[2] in (None, epoch))

    def _checkpoints(self, session, owner, site, epoch):
        model = CheckpointOwnership
        require_empty(session, [model.owner_user_id, model.site, model.identity_epoch],
            (model.owner_user_id == owner) & (model.site == site) & (model.identity_epoch == epoch),
            lambda row: row == (owner, site, epoch))

    def _feedback(self, session, binding):
        fields = ['raven_owner_user_id', 'raven_site', 'raven_channel_id', 'chat_id',
                  'raven_message_id', 'message_id']
        model = MessageFeedback
        def belongs(values):
            row = SimpleNamespace(**dict(zip(fields, values)))
            return ((row.raven_owner_user_id, row.raven_site) == (binding.owner_user_id, binding.site)
                    and self._matches_job(session, feedback_key(row), epoch=binding.identity_epoch))
        require_empty(session, [getattr(model, field) for field in fields],
            (model.raven_owner_user_id == binding.owner_user_id) & (model.raven_site == binding.site), belongs)

    def remove_evidence(self, session, binding):
        return remove_feedback_evidence(session, binding, self._matches_job)
