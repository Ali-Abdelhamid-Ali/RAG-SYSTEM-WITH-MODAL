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


class RetirementJobDataPort(Protocol):
    def trace_inventory_rows(self, session, binding): ...
    def current_jobs(self, session, binding): ...
    def unbound_jobs(self, session, binding): ...
    def origin(self, session, job): ...
    def bind_unbound(self, session, binding, jobs): ...


def require_job_data(provider):
    if any(not callable(getattr(provider, name, None)) for name in
           ('current_jobs', 'unbound_jobs', 'origin', 'bind_unbound', 'trace_inventory_rows')):
        raise RetirementOperationConflict('retirement job provider unavailable')


class LegacyEvidencePort(Protocol):
    def has_unbound(self, session, binding: RetirementBinding) -> bool: ...


class LibraryRemapPort(Protocol):
    def clear_approvals(self, session, binding: RetirementBinding, *, configured_site: str) -> int: ...
    def remap_creators(self, session, binding: RetirementBinding, *, configured_site: str, retained_alias: str) -> object: ...


class ConversationRemapPort(Protocol):
    def remap_foreign_approver(self, session, binding: RetirementBinding, *, retained_alias: str) -> int: ...


class EvidencePort(AbsencePort, Protocol):
    def remove_evidence(self, session, binding: RetirementBinding) -> int: ...


def require_image_data(provider):
    if any(not callable(getattr(provider, name, None)) for name in ('reservation_states', 'owned_reservations', 'reservations_for_key', 'jobs_for_key', 'erase_reserved', 'erase_verified')):
        raise RetirementOperationConflict('retirement image provider unavailable')

class AnsweringSQLPort(Protocol):
    def lock_images(self, session, binding: RetirementBinding) -> object: ...
    def verify_images(self, proof: object) -> None: ...
    def reservation_states(self, session, binding): ...
    def owned_reservations(self, session, binding): ...
    def reservations_for_key(self, session, channel, message, index=None): ...
    def jobs_for_key(self, session, channel, message): ...
    def erase_reserved(self, factory, *, root, store, reservation_id, reference): ...
    def erase_verified(self, store, root, evidence): ...
    def remove_turns(self, session, binding: RetirementBinding) -> int: ...
    def remove_jobs(self, session, binding: RetirementBinding) -> int: ...
    def remove_image_reservations(self, session, proof: object) -> int: ...


class LibrarySQLPort(Protocol):
    def lock_uploads(self, session, binding: RetirementBinding) -> object: ...
    def preflight_resources(self, session, binding: RetirementBinding) -> object: ...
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


def require_library_data(provider):
    if any(not callable(getattr(provider, method, None)) for method in
           ('has_unbound', 'bind_unbound', 'stage', 'is_complete', 'reconcile',
            'writing_upload_ids', 'uploads_settled', 'recover_upload', 'semantic_version_ids',
            'semantic_receipt_groups', 'semantic_checked_digest', 'semantic_scope_lock', 'semantic_remove_scope', 'trace_inventory_rows', 'eligible_jobs', 'run_cleanup_jobs')):
        raise RetirementOperationConflict('retirement library provider unavailable')


class LibraryCyclePort(Protocol):
    def recover_uploads(self, factory, *, reference: str, original_store: object) -> int: ...
    def bind_and_stage(self, session, *, reference: str, lease: object, state: str, retry_failed: bool) -> None: ...
    def advance(self, session, *, reference: str) -> str: ...
    def sweep_semantic(self, factory, *, reference: str, root: str) -> str: ...


class ConversationCyclePort(Protocol):
    def sweep_checkpoints(self, factory, *, reference: str, checkpoint_store: object, lease: object) -> None: ...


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
    library_cycle: LibraryCyclePort
    conversation_cycle: ConversationCyclePort
    legacy_evidence: LegacyEvidencePort
    job_data: RetirementJobDataPort

    def validate(self) -> None:
        require_job_data(self.job_data)
        if not callable(getattr(self.legacy_evidence, 'has_unbound', None)):
            raise RetirementOperationConflict('legacy evidence provider unavailable')
        if any(not callable(getattr(port, 'require_absent', None)) for port in (
                self.answering, self.library, self.conversation, self.retrieval, self.browser)):
            raise RetirementOperationConflict('retirement absence provider unavailable')
        if (not callable(getattr(self.library_remap, 'clear_approvals', None))
                or not callable(getattr(self.library_remap, 'remap_creators', None))
                or not callable(getattr(self.conversation_remap, 'remap_foreign_approver', None))):
            raise RetirementOperationConflict('retirement remap provider unavailable')

    def validate_sql(self) -> None:
        self.validate()
        require_library_data(getattr(self.library_cycle, 'library_data', None))
        required = ((self.answering_sql, ('lock_images', 'verify_images', 'reservation_states', 'owned_reservations', 'reservations_for_key', 'jobs_for_key', 'erase_reserved', 'erase_verified', 'remove_turns', 'remove_jobs', 'remove_image_reservations')),
            (self.library_sql, ('lock_uploads', 'preflight_resources', 'remove_resources', 'remove_uploads')),
            (self.conversation_sql, ('lock_checkpoints', 'verify_checkpoints', 'remove_approved_facts', 'remove_memory', 'remove_checkpoints')),
            (self.browser_sql, ('remove',)), (self.retrieval, ('remove_evidence',)), (self.conversation, ('remove_evidence',)))
        if any(not callable(getattr(port, method, None)) for port, methods in required for method in methods):
            raise RetirementOperationConflict('retirement SQL provider unavailable')

    def validate_cycle(self) -> None:
        self.validate_sql()
        required = ((self.library_cycle, ('recover_uploads', 'bind_and_stage', 'advance', 'sweep_semantic')),
                    (self.conversation_cycle, ('sweep_checkpoints',)))
        if any(not callable(getattr(port, method, None)) for port, methods in required for method in methods):
            raise RetirementOperationConflict('retirement cycle provider unavailable')
