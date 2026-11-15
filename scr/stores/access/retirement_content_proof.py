"""Verify absence of the retired incarnation's owned content without deleting it."""
from types import SimpleNamespace
from sqlalchemy import or_, select
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_answer_evidence import _matching_jobs
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_mobile_turns import verified_turn_epoch
from scr.stores.access.retirement_tenant import RetirementTenantScope


def _empty(session, fields, predicate, belongs):
    for row in session.execute(select(*fields).where(predicate).with_for_update()):
        if belongs(tuple(row)):
            raise RetirementOperationConflict('retired account content remains')


def _answer_evidence(session, *, owner, site, epoch):
    common = ['raven_owner_user_id', 'raven_site', 'raven_channel_id', 'chat_id']
    for model, extra, retrieval in (
        (RetrievalResult, ['raven_query_message_id', 'raven_source_revision', 'query_message_id'], True),
        (MessageFeedback, ['raven_message_id', 'message_id'], False),
    ):
        fields = common + extra
        query = select(*(getattr(model, field) for field in fields)).where(
            model.raven_owner_user_id == owner, model.raven_site == site).with_for_update()
        for values in session.execute(query):
            row = SimpleNamespace(**dict(zip(fields, values)))
            if (row.raven_owner_user_id, row.raven_site) != (owner, site):
                continue
            if _matching_jobs(session, row, epoch=epoch, retrieval=retrieval):
                raise RetirementOperationConflict('retired answer evidence remains')


def require_owned_content_absent(session, operation, *, tenant_scope=None):
    """Known other incarnations/sites remain protected; unbound owned rows refuse.

    Foreign approval/creator references are metadata handled by the terminal
    College alias step, not a reason to remove another student's content.
    """
    owner, site, epoch = operation.owner_user_id, operation.site, operation.identity_epoch
    exact = lambda row: row == (owner, site, epoch)
    _empty(session, [RagChatJob.owner_user_id, RagChatJob.site, RagChatJob.owner_identity_epoch],
        (RagChatJob.owner_user_id == owner) & (RagChatJob.site == site)
        & or_(RagChatJob.owner_identity_epoch.is_(None), RagChatJob.owner_identity_epoch == epoch),
        lambda row: row[0:2] == (owner, site) and row[2] in (None, epoch))
    _empty(session, [RagLibraryResource.owner_user_id, RagLibraryResource.owner_identity_epoch],
        (RagLibraryResource.owner_user_id == owner) & (RagLibraryResource.scope == 'private')
        & or_(RagLibraryResource.owner_identity_epoch.is_(None), RagLibraryResource.owner_identity_epoch == epoch),
        lambda row: row[0] == owner and row[1] in (None, epoch))
    _empty(session, [UserMemoryFact.user_id, UserMemoryFact.raven_site, UserMemoryFact.owner_identity_epoch],
        (UserMemoryFact.user_id == owner)
        & or_(UserMemoryFact.raven_site.is_(None), UserMemoryFact.raven_site == site)
        & or_(UserMemoryFact.owner_identity_epoch.is_(None), UserMemoryFact.owner_identity_epoch == epoch),
        lambda row: row[0] == owner and row[1] in (None, site) and row[2] in (None, epoch))
    for model in (PrivateUploadReservation, QuestionImageReservation, CheckpointOwnership):
        _empty(session, [model.owner_user_id, model.site, model.identity_epoch],
            (model.owner_user_id == owner) & (model.site == site) & (model.identity_epoch == epoch), exact)
    if tenant_scope is not None and (not isinstance(tenant_scope, RetirementTenantScope) or tenant_scope.site != site):
        raise RetirementOperationConflict('retirement tenant binding conflicts')
    issuer = tenant_scope.browser_issuer if tenant_scope is not None else None
    for model in (BrowserAuthFamily, BrowserAuthIdentity):
        _empty(session, [model.owner_user_id, model.issuer], model.owner_user_id == owner,
               lambda row: row[0] == owner and (issuer is None or row[1] == issuer))
    fields = ['job_id', 'owner_user_id', 'site', 'channel_id']
    turns = select(*(getattr(MobileAssistantTurn, field) for field in fields)).where(
        MobileAssistantTurn.owner_user_id == owner, MobileAssistantTurn.site == site).with_for_update()
    for values in session.execute(turns):
        turn = SimpleNamespace(**dict(zip(fields, values)))
        if (turn.owner_user_id, turn.site) != (owner, site):
            continue
        if verified_turn_epoch(session, turn, owner=owner, site=site) == epoch:
            raise RetirementOperationConflict('retired mobile turn attribution remains')
    _answer_evidence(session, owner=owner, site=site, epoch=epoch)
