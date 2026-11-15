"""Absence coordination preserves lock order and rejects partial providers."""
from types import SimpleNamespace
import pytest
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.stores.access.retirement_content_proof import require_owned_content_absent


class Provider:
    def __init__(self, label, calls): self.label, self.calls = label, calls
    def require_absent(self, session, binding, *, tenant_scope, category):
        self.calls.append((self.label, category, binding.reference, session, tenant_scope))


def make_ports(calls):
    from scr.integrations.retirement_erasure_composition import create_erasure_ports
    actual = create_erasure_ports()
    return ErasurePorts(*(Provider(label, calls) for label in (
        'answering', 'library', 'conversation', 'retrieval', 'browser')),
        library_remap=actual.library_remap, conversation_remap=actual.conversation_remap,
        answering_sql=actual.answering_sql, library_sql=actual.library_sql,
        conversation_sql=actual.conversation_sql, browser_sql=actual.browser_sql,
        library_cycle=actual.library_cycle, legacy_evidence=actual.legacy_evidence, job_data=actual.job_data)


def test_all_providers_run_in_original_lock_order_and_share_transaction():
    calls = []; session = object(); tenant = object()
    operation = SimpleNamespace(reference='event-123', site='site', owner_user_id='student', identity_epoch='a' * 64)
    require_owned_content_absent(session, operation, tenant_scope=tenant, ports=make_ports(calls))
    assert [(label, category) for label, category, *_ in calls] == [
        ('answering', 'jobs'), ('library', 'resources'), ('conversation', 'facts'),
        ('library', 'uploads'), ('answering', 'images'), ('conversation', 'checkpoints'),
        ('browser', 'browser'), ('answering', 'turns'), ('retrieval', 'retrieval'), ('conversation', 'feedback')]
    assert all(reference == operation.reference and tx is session and scope is tenant
               for _, _, reference, tx, scope in calls)


def test_missing_provider_refuses_before_any_provider_runs():
    calls = []; ports = make_ports(calls)
    object.__setattr__(ports, 'retrieval', None)
    operation = SimpleNamespace(reference='event-123', site='site', owner_user_id='student', identity_epoch='a' * 64)
    with pytest.raises(RetirementOperationConflict, match='provider unavailable'):
        require_owned_content_absent(object(), operation, ports=ports)
    assert calls == []


@pytest.mark.parametrize('adapter_name', ['conversation', 'retrieval'])
def test_missing_matcher_rejected_at_construction_before_query(adapter_name):
    from scr.DB.crud.retirement_absence_conversation import ConversationAbsence
    from scr.DB.crud.retirement_absence_retrieval import RetrievalAbsence
    adapter = {'conversation': ConversationAbsence, 'retrieval': RetrievalAbsence}[adapter_name]
    with pytest.raises(ValueError, match='matcher unavailable'):
        adapter(None)


def test_matcher_dependency_is_immutable():
    from dataclasses import FrozenInstanceError
    from scr.DB.crud.retirement_absence_conversation import ConversationAbsence
    from scr.DB.crud.retirement_absence_retrieval import RetrievalAbsence
    for adapter in (ConversationAbsence(lambda *a, **k: False), RetrievalAbsence(lambda *a, **k: False)):
        with pytest.raises(FrozenInstanceError):
            adapter._matches_job = None


def test_missing_sql_provider_refuses_before_manifest_or_database():
    from dataclasses import replace
    from unittest.mock import Mock
    from scr.integrations.retirement_erasure_composition import create_erasure_ports
    from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
    ports = replace(create_erasure_ports(), answering_sql=None)
    factory = Mock()
    with pytest.raises(RetirementOperationConflict, match='SQL provider unavailable'):
        finalize_retirement_sql(factory, reference='event-123', barrier_token=None, semantic_root='', ports=ports)
    factory.assert_not_called()


def test_missing_cycle_provider_refuses_before_barrier_or_database():
    from dataclasses import replace
    from unittest.mock import Mock
    from scr.integrations.retirement_erasure_composition import create_erasure_ports
    from scr.stores.access.retirement_coordinator import run_retirement_cycle
    ports = replace(create_erasure_ports(), conversation_sql=None)
    factory, barrier = Mock(), Mock()
    with pytest.raises(RetirementOperationConflict, match='conversation provider unavailable'):
        run_retirement_cycle(factory, reference='event-123', original_store=None, image_store=None,
            image_root='', semantic_root='', worker_barrier=barrier, ports=ports)
    factory.assert_not_called()
    barrier.acquire_retirement.assert_not_called()


def test_missing_conversation_data_refuses_before_sql_or_checkpoint_io():
    from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints, verify_checkpoint_receipts
    from scr.stores.access.retirement_memory_state import remove_attributed_memory_state
    def forbidden():
        raise AssertionError('session opened')
    calls = (
        lambda: sweep_retirement_checkpoints(forbidden, reference='r', checkpoint_store=None,
                                             barrier_token=None, conversation_data=None),
        lambda: verify_checkpoint_receipts(None, None, (), conversation_data=None),
        lambda: remove_attributed_memory_state(None, None, conversation_data=None),
    )
    for call in calls:
        with pytest.raises(RetirementOperationConflict, match='conversation provider unavailable'):
            call()
