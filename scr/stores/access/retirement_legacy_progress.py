"""Classify remaining legacy evidence without assigning records to an account epoch."""
from sqlalchemy import or_, select
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject


def legacy_evidence_status(session_factory, *, reference):
    """Distinguish observed unbound SQL from unproven historical storage coverage."""
    with session_factory.begin() as session:
        operation=session.get(IdentityRetirementOperation,reference)
        if operation is None:
            raise RetirementOperationConflict('retirement operation unavailable')
        subject=lock_retirement_subject(session,site=operation.site,owner_user_id=operation.owner_user_id)
        operation=session.get(IdentityRetirementOperation,reference,with_for_update=True,populate_existing=True)
        if operation is None or subject.active_reference != reference:
            raise RetirementOperationConflict('retirement subject fence unavailable')
        owner=operation.owner_user_id
        queries=((RagChatJob,(RagChatJob.owner_user_id == owner) & (RagChatJob.site == operation.site) & RagChatJob.owner_identity_epoch.is_(None)),
                 (RagLibraryResource,(RagLibraryResource.scope == 'private') &
                  (RagLibraryResource.owner_user_id == owner) & RagLibraryResource.owner_identity_epoch.is_(None)),
                 (UserMemoryFact,or_(UserMemoryFact.user_id == owner,UserMemoryFact.approved_by_user_id == owner) &
                  UserMemoryFact.owner_identity_epoch.is_(None) &
                  or_(UserMemoryFact.raven_site.is_(None),UserMemoryFact.raven_site == operation.site)),
                 (BrowserAuthFamily,BrowserAuthFamily.owner_user_id == owner),
                 (BrowserAuthIdentity,BrowserAuthIdentity.owner_user_id == owner))
        if any(session.scalar(select(1).select_from(model).where(condition).limit(1).with_for_update()) is not None
               for model,condition in queries):
            return 'legacy_identity_evidence_pending'
    return 'no_unbound_identity_rows'
