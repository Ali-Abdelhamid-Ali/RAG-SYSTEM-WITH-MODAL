"""Answering-owned jobs, mobile images and turn absence proof."""
from types import SimpleNamespace
from sqlalchemy import or_, select
from scr.DB.crud.retirement_absence_query import require_empty
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_mobile_turns import verified_turn_epoch


class AnsweringAbsence:
    def require_absent(self, session, binding, *, tenant_scope, category):
        owner, site, epoch = binding.owner_user_id, binding.site, binding.identity_epoch
        if category == 'jobs':
            return self._jobs(session, owner, site, epoch)
        if category == 'images':
            return self._images(session, owner, site, epoch)
        if category == 'turns':
            return self._turns(session, owner, site, epoch)
        raise ValueError('invalid absence proof category')

    def _jobs(self, session, owner, site, epoch):
        model = RagChatJob
        require_empty(session, [model.owner_user_id, model.site, model.owner_identity_epoch],
            (model.owner_user_id == owner) & (model.site == site)
            & or_(model.owner_identity_epoch.is_(None), model.owner_identity_epoch == epoch),
            lambda row: row[:2] == (owner, site) and row[2] in (None, epoch))

    def _images(self, session, owner, site, epoch):
        model = QuestionImageReservation
        require_empty(session, [model.owner_user_id, model.site, model.identity_epoch],
            (model.owner_user_id == owner) & (model.site == site) & (model.identity_epoch == epoch),
            lambda row: row == (owner, site, epoch))

    def _turns(self, session, owner, site, epoch):
        fields = ['job_id', 'owner_user_id', 'site', 'channel_id']
        query = select(*(getattr(MobileAssistantTurn, name) for name in fields)).where(
            MobileAssistantTurn.owner_user_id == owner, MobileAssistantTurn.site == site).with_for_update()
        for values in session.execute(query):
            turn = SimpleNamespace(**dict(zip(fields, values)))
            if (turn.owner_user_id, turn.site) == (owner, site) and verified_turn_epoch(
                    session, turn, owner=owner, site=site) == epoch:
                raise RetirementOperationConflict('retired mobile turn attribution remains')
