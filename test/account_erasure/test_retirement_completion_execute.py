"""Connected readiness, raw-ledger pruning, crash recovery and terminal denial."""
from dataclasses import replace
from unittest.mock import patch

from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.retirement_trace import RetirementTraceInventory
from scr.stores.access.retirement_completion_contract import CompletionCommand
from scr.stores.access.retirement_completion_execute import execute_retirement_completion
from scr.stores.access.retirement_completion_ready import prepare_readiness_locked
from scr.stores.access.retirement_operation import RetirementOperationConflict, require_identity_writable
from scr.stores.access.retirement_tenant import RetirementTenantScope


class TerminalExecutionFixture(SyntheticSQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        self.run_final()
        body = dict(reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
        ready = prepare_readiness_locked(self.factory, body, barrier_token=self.token, ports=create_erasure_ports())
        self.command = CompletionCommand(site='site', reference='operation-123',
            ready_digest=ready['ready_digest'], college_completion_digest='d' * 64,
            retained_user_name='retired-' + 'c' * 32 + '@account.invalid')
        self.token.close()

    def execute(self, command=None):
        command = command or self.command
        return execute_retirement_completion(self.factory, command, request_body=command.wire_bytes(),
            worker_barrier=self.barrier, tenant_scope=RetirementTenantScope(site='site'), ports=create_erasure_ports())


class TerminalExecutionTest(TerminalExecutionFixture):
    def test_complete_and_exact_replay_remove_raw_identity_and_inventory(self):
        result = self.execute()
        self.assertIs(result['account_deletion_complete'], True)
        self.assertEqual(result, self.execute())
        with self.factory() as session:
            row = session.get(RetirementCompletion, self.command.reference)
            self.assertEqual(row.state, 'complete')
            self.assertIsNone(row.trace_scope_digest)
            self.assertIsNotNone(row.completed_at)
            self.assertIsNone(session.get(IdentityRetirementOperation, self.command.reference))
            self.assertIsNone(session.get(IdentityRetirementSubject, ('site', self.owner)))
            self.assertIsNone(session.get(RetirementTraceInventory, self.command.reference))

    def test_interrupted_artifacts_leave_committed_fence_and_retry_without_owner(self):
        with patch('scr.stores.access.retirement_completion_execute.remove_accepted_trace_artifacts',
                   side_effect=OSError('synthetic filesystem outage')):
            with self.assertRaises(OSError): self.execute()
        with self.factory.begin() as session:
            row = session.get(RetirementCompletion, self.command.reference)
            self.assertEqual(row.state, 'finalizing')
            self.assertIsNone(session.get(IdentityRetirementOperation, self.command.reference))
            with self.assertRaises(RetirementOperationConflict):
                require_identity_writable(session, site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
        self.assertIs(self.execute()['account_deletion_complete'], True)

    def test_different_alias_or_college_receipt_cannot_replay(self):
        self.execute()
        for change in (dict(retained_user_name='retired-' + 'b' * 32 + '@account.invalid'),
                       dict(college_completion_digest='b' * 64)):
            with self.subTest(change=list(change)):
                with self.assertRaises(RetirementOperationConflict):
                    self.execute(replace(self.command, **change))

    def test_wrong_ready_digest_does_not_prune(self):
        with self.assertRaises(RetirementOperationConflict):
            self.execute(replace(self.command, ready_digest='b' * 64))
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, self.command.reference))
            self.assertEqual(session.get(RetirementCompletion, self.command.reference).state, 'ready')

    def test_changed_proofs_roll_back_before_pruning(self):
        from sqlalchemy import update
        from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
        with self.factory.begin() as session:
            # Model hooks prohibit ordinary mutation; simulate storage corruption
            # through Core to prove terminal verification catches it as well.
            session.execute(update(RetirementSQLReceipt).where(
                RetirementSQLReceipt.reference == self.command.reference).values(counts_json='{}'))
        with self.assertRaises(RetirementOperationConflict): self.execute()
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, self.command.reference))

    def test_completion_keeps_new_incarnation_writable(self):
        self.execute()
        with self.factory.begin() as session:
            require_identity_writable(session, site='site', owner_user_id=self.owner, identity_epoch='b' * 64)
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementSubject, ('site', self.owner)))

    def test_missing_absence_provider_refuses_before_terminal_mutation(self):
        from scr.shared.retirement_erasure_ports import ErasurePorts
        from unittest.mock import Mock
        provider = Mock()
        actual = create_erasure_ports()
        ports = ErasurePorts(provider, provider, provider, None, provider, actual.library_remap, actual.conversation_remap,
                             actual.answering_sql, actual.library_sql, actual.conversation_sql, actual.browser_sql,
                             actual.library_cycle, actual.answering_cycle, actual.conversation_cycle, actual.legacy_evidence, actual.job_data)
        with self.assertRaisesRegex(RetirementOperationConflict, 'provider unavailable'):
            execute_retirement_completion(self.factory, self.command, request_body=self.command.wire_bytes(),
                worker_barrier=self.barrier, tenant_scope=RetirementTenantScope(site='site'), ports=ports)
        provider.require_absent.assert_not_called()
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, self.command.reference))
            self.assertEqual(session.get(RetirementCompletion, self.command.reference).state, 'ready')
