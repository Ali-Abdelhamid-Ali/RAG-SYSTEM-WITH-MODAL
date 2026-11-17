"""Legacy projection preserves query order, locking, and fail-closed injection."""
import pytest
from sqlalchemy.dialects import mysql
from scr.integrations.retirement_legacy_projection import SQLLegacyEvidenceProjection
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding
from scr.stores.access.retirement_legacy_progress import legacy_evidence_status


BINDING = RetirementBinding('ref', 'site', 'owner', 'a' * 64)


def test_statements_remain_ordered_locked_and_short_circuit():
    adapter = SQLLegacyEvidenceProjection()
    statements = adapter.statements(BINDING)
    sql = [str(item.compile(dialect=mysql.dialect())).lower() for item in statements]
    for query, table in zip(sql, ('rag_chat_jobs', 'rag_library_resources', 'user_memory_facts',
                                   'browser_auth_families', 'browser_auth_identities'), strict=True):
        assert table in query and 'limit' in query and query.endswith('for update')
    class Session:
        def __init__(self, found): self.found, self.seen = found, []
        def scalar(self, statement):
            self.seen.append(statement)
            return 1 if len(self.seen) == self.found else None
    for found in (1, 2, 3, 4, 5, 6):
        session = Session(found)
        assert adapter.has_unbound(session, BINDING) is (found <= 5)
        assert len(session.seen) == min(found, 5)


def test_missing_projection_fails_before_transaction():
    class Factory:
        def begin(self): raise AssertionError('database access attempted')
    with pytest.raises(RetirementOperationConflict, match='provider unavailable'):
        legacy_evidence_status(Factory(), reference='ref', projection=None)
