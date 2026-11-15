"""Bind production absence adapters for the retirement readiness entry points."""
from scr.integrations.retirement_legacy_projection import SQLLegacyEvidenceProjection
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.DB.crud.retirement_cycle_answering import AnsweringCycle
from scr.stores.access.retirement_cycle_library import LibraryCycle
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from scr.stores.Orchestration.retirement_cycle_conversation import ConversationCycle
from scr.DB.crud.retirement_sql_answering import AnsweringSQL
from scr.DB.crud.retirement_sql_library import LibrarySQL
from scr.DB.crud.retirement_sql_conversation import ConversationSQL
from scr.DB.crud.retirement_sql_browser import BrowserSQL
from scr.DB.crud.retirement_absence_answering import AnsweringAbsence
from scr.DB.crud.retirement_absence_browser import BrowserAbsence
from scr.DB.crud.retirement_absence_conversation import ConversationAbsence
from scr.DB.crud.retirement_absence_library import LibraryAbsence
from scr.DB.crud.retirement_absence_retrieval import RetrievalAbsence
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.stores.library.retirement_provenance import LibraryRemap
from scr.DB.crud.retirement_foreign_approver import ConversationRemap
from scr.DB.crud.retirement_job_evidence import matching_job_epoch


def create_erasure_ports():
    return ErasurePorts(answering=AnsweringAbsence(), library=LibraryAbsence(),
        conversation=ConversationAbsence(matching_job_epoch), retrieval=RetrievalAbsence(matching_job_epoch), browser=BrowserAbsence(),
        library_remap=LibraryRemap(), conversation_remap=ConversationRemap(), answering_sql=AnsweringSQL(),
        library_sql=LibrarySQL(), conversation_sql=ConversationSQL(), browser_sql=BrowserSQL(),
        library_cycle=LibraryCycle(LibraryLifecycleData()), answering_cycle=AnsweringCycle(), conversation_cycle=ConversationCycle(), legacy_evidence=SQLLegacyEvidenceProjection(), job_data=RetirementJobData())
