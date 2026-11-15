"""Read unbound identity evidence across existing data slices in one transaction."""
from sqlalchemy import or_, select
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.user_memory_fact import UserMemoryFact


class SQLLegacyEvidenceProjection:
    @staticmethod
    def statements(binding):
        owner = binding.owner_user_id
        queries = ((RagChatJob, (RagChatJob.owner_user_id == owner) &
                    (RagChatJob.site == binding.site) & RagChatJob.owner_identity_epoch.is_(None)),
                   (RagLibraryResource, (RagLibraryResource.scope == 'private') &
                    (RagLibraryResource.owner_user_id == owner) & RagLibraryResource.owner_identity_epoch.is_(None)),
                   (UserMemoryFact, or_(UserMemoryFact.user_id == owner, UserMemoryFact.approved_by_user_id == owner) &
                    UserMemoryFact.owner_identity_epoch.is_(None) &
                    or_(UserMemoryFact.raven_site.is_(None), UserMemoryFact.raven_site == binding.site)),
                   (BrowserAuthFamily, BrowserAuthFamily.owner_user_id == owner),
                   (BrowserAuthIdentity, BrowserAuthIdentity.owner_user_id == owner))
        return tuple(select(1).select_from(model).where(condition).limit(1).with_for_update()
                     for model, condition in queries)

    def has_unbound(self, session, binding):
        return any(session.scalar(statement) is not None for statement in self.statements(binding))
