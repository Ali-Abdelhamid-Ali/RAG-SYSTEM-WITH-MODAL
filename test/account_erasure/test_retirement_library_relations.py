"""Crossed child foreign keys must not cascade into another resource."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class CrossedRelationsTests(SQLFinalizerFixture):
    def test_foreign_resource_child_of_target_version_refuses_atomically(self):
        for model in (RagLibraryJob, RagLibrarySearchLease):
            with self.subTest(model=model.__name__):
                target, foreign, version, child = (uuid4() for _ in range(4))
                with self.factory.begin() as session:
                    for ident, owner, epoch in ((target, self.owner, self.epoch), (foreign, 'other@example.invalid', 'b'*64)):
                        session.add(RagLibraryResource(id=ident, scope='private', owner_user_id=owner,
                            owner_identity_epoch=epoch, course_ref='course', title='resource',
                            publication_state='deleted', created_by_user_id=owner))
                    session.flush()
                    session.add(RagLibraryVersion(id=version, resource_id=target, version_number=1,
                        state='deleted', original_retention='private', created_by_user_id=self.owner))
                    session.flush()
                    session.add(RagLibraryJob(id=uuid4(), job_key=uuid4().hex, resource_id=target,
                        version_id=version, kind='cleanup', state='completed'))
                    if model is RagLibraryJob:
                        session.add(model(id=child, job_key=uuid4().hex, resource_id=foreign,
                            version_id=version, kind='cleanup', state='completed'))
                    else:
                        session.add(model(id=child, resource_id=foreign, version_id=version,
                            holder=uuid4().hex, expires_at=datetime.now(timezone.utc)+timedelta(hours=1)))
                with self.factory() as session:
                    self.assertEqual(session.connection().exec_driver_sql('PRAGMA foreign_keys').scalar(), 1)
                with self.assertRaisesRegex(RetirementOperationConflict, 'resource/version'): self.run_final()
                with self.factory.begin() as session:
                    self.assertIsNotNone(session.get(model, child))
                    self.assertIsNotNone(session.get(RagLibraryResource, target))
                    self.assertIsNotNone(session.get(RagLibraryResource, foreign))
                    self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))
                    session.delete(session.get(model, child))
                    session.delete(session.get(RagLibraryResource, target))
                    session.delete(session.get(RagLibraryResource, foreign))
