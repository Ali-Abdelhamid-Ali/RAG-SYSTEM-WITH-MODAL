"""Terminal pruning retains shared content and never crosses operation scope."""
from datetime import datetime
from uuid import uuid4
from sqlalchemy import select
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.access.retirement_tenant import RetirementTenantScope
from scr.stores.access.retirement_terminal_prune import _LEDGERS, prune_terminal_retirement


class TerminalPruneTests(SyntheticSQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        self.run_final()
        self.alias = 'retired-' + 'c' * 32 + '@account.invalid'
        self.resource, self.version = uuid4(), uuid4()
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=self.resource, scope='public', owner_user_id=None,
                course_ref='course', title='shared', publication_state='published', created_by_user_id=self.owner))
            session.flush()
            session.add(RagLibraryVersion(id=self.version, resource_id=self.resource, version_number=1,
                state='active', original_retention='public', extracted_text='shared text',
                created_by_user_id=self.owner, approved_by_user_id=self.owner))
            start_retirement(session, reference='other-operation', site='other',
                owner_user_id=self.owner, identity_epoch='b' * 64)
            session.add(RetirementCacheDrain(reference='other-operation', revoked_at=datetime(2026, 1, 1)))

    def prune(self, session, scope='site'):
        op = session.get(IdentityRetirementOperation, 'operation-123', with_for_update=True)
        return prune_terminal_retirement(session, op, retained_alias=self.alias,
                                         tenant_scope=RetirementTenantScope(site=scope), ports=create_erasure_ports())

    def test_rollback_preserves_ledgers_and_creator(self):
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.factory.begin() as session:
                self.prune(session)
                raise RuntimeError('rollback')
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, 'operation-123'))
            self.assertIsNotNone(session.get(RetirementCacheDrain, 'operation-123'))
            self.assertEqual(session.get(RagLibraryResource, self.resource).created_by_user_id, self.owner)

    def test_prune_preserves_other_site_and_shared_content(self):
        with self.factory.begin() as session: self.prune(session)
        with self.factory() as session:
            self.assertIsNone(session.get(IdentityRetirementOperation, 'operation-123'))
            self.assertIsNone(session.get(IdentityRetirementSubject, ('site', self.owner)))
            self.assertIsNotNone(session.get(IdentityRetirementOperation, 'other-operation'))
            self.assertIsNotNone(session.get(IdentityRetirementSubject, ('other', self.owner)))
            self.assertIsNotNone(session.get(RetirementCacheDrain, 'other-operation'))
            self.assertIsNotNone(session.get(RetirementSQLReceipt, 'operation-123'))
            for model in _LEDGERS:
                self.assertIsNone(session.scalar(select(model.reference).where(model.reference == 'operation-123')))
            resource, version = session.get(RagLibraryResource, self.resource), session.get(RagLibraryVersion, self.version)
            self.assertEqual((resource.title, resource.created_by_user_id), ('shared', self.alias))
            self.assertEqual((version.extracted_text, version.created_by_user_id, version.approved_by_user_id),
                             ('shared text', self.alias, None))

    def test_wrong_tenant_refuses_before_mutation(self):
        with self.assertRaises(RetirementOperationConflict):
            with self.factory.begin() as session: self.prune(session, 'other')
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, 'operation-123'))
            self.assertEqual(session.get(RagLibraryResource, self.resource).created_by_user_id, self.owner)

    def test_receipt_with_unknown_identity_data_refuses(self):
        from sqlalchemy import update
        with self.factory.begin() as session:
            session.execute(update(RetirementSQLReceipt).where(
                RetirementSQLReceipt.reference == 'operation-123').values(counts_json='{"owner":"private"}'))
        with self.assertRaises(RetirementOperationConflict):
            with self.factory.begin() as session: self.prune(session)
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, 'operation-123'))
            self.assertEqual(session.get(RagLibraryResource, self.resource).created_by_user_id, self.owner)

    def test_remap_ports_keep_original_order_and_share_transaction(self):
        from dataclasses import replace
        from unittest.mock import Mock
        actual = create_erasure_ports(); calls = []
        library = Mock()
        conversation = Mock()
        def clear(session, binding, **kwargs):
            calls.append(('clear', session, binding)); return actual.library_remap.clear_approvals(session, binding, **kwargs)
        def creators(session, binding, **kwargs):
            calls.append(('creators', session, binding)); return actual.library_remap.remap_creators(session, binding, **kwargs)
        def approver(session, binding, **kwargs):
            calls.append(('approver', session, binding)); return actual.conversation_remap.remap_foreign_approver(session, binding, **kwargs)
        library.clear_approvals.side_effect = clear
        library.remap_creators.side_effect = creators
        conversation.remap_foreign_approver.side_effect = approver
        ports = replace(actual, library_remap=library, conversation_remap=conversation)
        with self.factory.begin() as session:
            op = session.get(IdentityRetirementOperation, 'operation-123', with_for_update=True)
            prune_terminal_retirement(session, op, retained_alias=self.alias,
                                      tenant_scope=RetirementTenantScope(site='site'), ports=ports)
            assert [call[0] for call in calls] == ['clear', 'creators', 'approver']
            assert all(call[1] is session and call[2].identity_epoch == self.epoch for call in calls)

    def test_missing_remap_port_refuses_before_database_query(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import Mock
        ports = replace(create_erasure_ports(), library_remap=None)
        session = Mock()
        operation = SimpleNamespace(reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
        with self.assertRaisesRegex(RetirementOperationConflict, 'remap provider unavailable'):
            prune_terminal_retirement(session, operation, retained_alias=self.alias,
                                      tenant_scope=RetirementTenantScope(site='site'), ports=ports)
        session.assert_not_called()
        session.get.assert_not_called()
