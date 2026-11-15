"""Transaction-scoped contracts for proving retirement content absence."""
from dataclasses import dataclass
from typing import Protocol
from scr.shared.retirement_contract import RetirementOperationConflict


@dataclass(frozen=True, slots=True)
class RetirementBinding:
    reference: str
    site: str
    owner_user_id: str
    identity_epoch: str


class AbsencePort(Protocol):
    def require_absent(self, session, binding: RetirementBinding, *, tenant_scope: object, category: str) -> None: ...


class LibraryRemapPort(Protocol):
    def clear_approvals(self, session, binding: RetirementBinding, *, configured_site: str) -> int: ...
    def remap_creators(self, session, binding: RetirementBinding, *, configured_site: str, retained_alias: str) -> object: ...


class ConversationRemapPort(Protocol):
    def remap_foreign_approver(self, session, binding: RetirementBinding, *, retained_alias: str) -> int: ...


class EvidencePort(AbsencePort, Protocol):
    def remove_evidence(self, session, binding: RetirementBinding) -> int: ...


class AnsweringSQLPort(Protocol):
    def lock_images(self, session, binding: RetirementBinding) -> object: ...
    def verify_images(self, proof: object) -> None: ...
    def erase_images(self, session, binding: RetirementBinding, *, store: object, root: str) -> dict: ...
    def remove_turns(self, session, binding: RetirementBinding) -> int: ...
    def remove_jobs(self, session, binding: RetirementBinding) -> int: ...
    def remove_image_reservations(self, session, proof: object) -> int: ...


class LibrarySQLPort(Protocol):
    def lock_uploads(self, session, binding: RetirementBinding) -> object: ...
    def preflight_resources(self, session, binding: RetirementBinding, *, root_hash: str) -> object: ...
    def remove_resources(self, session, proof: object) -> int: ...
    def remove_uploads(self, session, proof: object) -> int: ...


class ConversationSQLPort(Protocol):
    def lock_checkpoints(self, session, binding: RetirementBinding) -> object: ...
    def verify_checkpoints(self, session, binding: RetirementBinding, proof: object) -> None: ...
    def remove_approved_facts(self, session, binding: RetirementBinding) -> int: ...
    def remove_memory(self, session, binding: RetirementBinding) -> int: ...
    def remove_checkpoints(self, session, proof: object) -> int: ...


class BrowserSQLPort(Protocol):
    def remove(self, session, binding: RetirementBinding, *, tenant_scope: object) -> dict: ...


@dataclass(frozen=True, slots=True)
class ErasurePorts:
    answering: AbsencePort
    library: AbsencePort
    conversation: EvidencePort
    retrieval: EvidencePort
    browser: AbsencePort
    library_remap: LibraryRemapPort
    conversation_remap: ConversationRemapPort
    answering_sql: AnsweringSQLPort
    library_sql: LibrarySQLPort
    conversation_sql: ConversationSQLPort
    browser_sql: BrowserSQLPort

    def validate(self) -> None:
        if any(not callable(getattr(port, 'require_absent', None)) for port in (
                self.answering, self.library, self.conversation, self.retrieval, self.browser)):
            raise RetirementOperationConflict('retirement absence provider unavailable')
        if (not callable(getattr(self.library_remap, 'clear_approvals', None))
                or not callable(getattr(self.library_remap, 'remap_creators', None))
                or not callable(getattr(self.conversation_remap, 'remap_foreign_approver', None))):
            raise RetirementOperationConflict('retirement remap provider unavailable')

    def validate_sql(self) -> None:
        self.validate()
        required = ((self.answering_sql, ('lock_images', 'verify_images', 'erase_images', 'remove_turns', 'remove_jobs', 'remove_image_reservations')),
            (self.library_sql, ('lock_uploads', 'preflight_resources', 'remove_resources', 'remove_uploads')),
            (self.conversation_sql, ('lock_checkpoints', 'verify_checkpoints', 'remove_approved_facts', 'remove_memory', 'remove_checkpoints')),
            (self.browser_sql, ('remove',)), (self.retrieval, ('remove_evidence',)), (self.conversation, ('remove_evidence',)))
        if any(not callable(getattr(port, method, None)) for port, methods in required for method in methods):
            raise RetirementOperationConflict('retirement SQL provider unavailable')
