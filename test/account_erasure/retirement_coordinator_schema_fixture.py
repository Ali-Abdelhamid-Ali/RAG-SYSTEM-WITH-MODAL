"""SQL tables needed by the coordinator's scoped Raven and final SQL checks."""
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)


def extra_models():
    return (RetirementRavenManifest, RetirementRavenReceipt, RagChatJob, MobileAssistantTurn,
            BrowserAuthFamily, BrowserAuthIdentity, UserMemoryFact, MessageFeedback,
            RetrievalResult, RetirementSQLReceipt, RetirementTraceInventory, RetirementTraceProviderInventory,
            RetirementTraceReceipt, RetirementTraceScopeReceipt)
