"""A minimal terminal record must reject old work after raw ledgers are gone."""
from datetime import datetime
import unittest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.stores.access.retirement_completion_contract import retired_epoch_digest, retirement_binding_digest
from scr.stores.access.retirement_operation import RetirementOperationConflict, require_identity_writable, start_retirement


class CompletionTombstoneTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def setup(connection, _):
            connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
        for model in (RetirementCompletion, IdentityRetirementOperation, IdentityRetirementSubject):
            model.__table__.create(self.engine)
        self.sessions = sessionmaker(self.engine)
        self.binding = dict(reference='operation-123', site='college.invalid',
            owner_user_id='student@example.invalid', identity_epoch='1' * 64)
        with self.sessions.begin() as session:
            session.add(RetirementCompletion(reference=self.binding['reference'], site=self.binding['site'],
                epoch_digest=retired_epoch_digest(self.binding['site'], self.binding['identity_epoch']),
                binding_sha256=retirement_binding_digest(**self.binding), proofs_sha256='2' * 64,
                ready_digest='3' * 64, state='complete', college_completion_digest='4' * 64,
                request_sha256='5' * 64, ready_at=datetime(2026, 11, 15), completed_at=datetime(2026, 11, 15)))

    def test_old_authenticated_epoch_stays_blocked_without_raw_operation(self):
        with self.sessions.begin() as session:
            self.assertIsNone(session.get(IdentityRetirementOperation, self.binding['reference']))
            with self.assertRaises(RetirementOperationConflict):
                require_identity_writable(session, site=self.binding['site'],
                    owner_user_id=self.binding['owner_user_id'], identity_epoch=self.binding['identity_epoch'])
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(IdentityRetirementSubject.owner_user_id)))

    def test_new_account_incarnation_remains_writable(self):
        with self.sessions.begin() as session:
            require_identity_writable(session, site=self.binding['site'],
                owner_user_id=self.binding['owner_user_id'], identity_epoch='6' * 64)

    def test_old_revocation_reference_or_epoch_cannot_recreate_operation(self):
        for changed in ({}, {'reference': 'operation-456'}, {'identity_epoch': '6' * 64}):
            with self.subTest(changed_fields=sorted(changed)):
                with self.assertRaises(RetirementOperationConflict):
                    with self.sessions.begin() as session:
                        start_retirement(session, **dict(self.binding, **changed))
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(IdentityRetirementOperation.reference)))
            self.assertIsNone(session.scalar(select(IdentityRetirementSubject.owner_user_id)))

    def test_new_incarnation_with_new_reference_can_start(self):
        with self.sessions.begin() as session:
            operation = start_retirement(session, **dict(self.binding,
                reference='operation-456', identity_epoch='6' * 64))
            self.assertEqual(operation.state, 'accepted')
