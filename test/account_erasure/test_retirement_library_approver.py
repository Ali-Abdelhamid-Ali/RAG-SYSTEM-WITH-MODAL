"""Clear nominal approvers without changing shared library content."""
from datetime import datetime, timezone
from uuid import uuid4
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_library_approver import clear_nominal_library_approvals
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class LibraryApproverTests(SQLFinalizerFixture):
    def test_clear_shared_library_approver_preserves_other_owners_version(self):
        resource,version=uuid4(),uuid4()
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=resource,scope='public',owner_user_id=None,course_ref='course',
                title='shared',publication_state='published',created_by_user_id='other@example.invalid'))
            session.flush()
            session.add(RagLibraryVersion(id=version,resource_id=resource,version_number=1,state='active',
                original_retention='public',created_by_user_id='other@example.invalid',
                approved_by_user_id=self.owner,approved_at=datetime.now(timezone.utc)))
        with self.factory() as session:
            before=session.get(RagLibraryVersion,version)
            original=(before.resource_id,before.created_by_user_id,before.approved_at)
        with self.factory.begin() as session:
            self.assertEqual(clear_nominal_library_approvals(session,owner=self.owner,site='site',configured_site='site'),1)
        with self.factory() as session:
            kept=session.get(RagLibraryVersion,version)
            self.assertIsNone(kept.approved_by_user_id)
            self.assertEqual((kept.resource_id,kept.created_by_user_id,kept.approved_at),original)
            self.assertIsNotNone(session.get(RagLibraryResource,resource))

    def test_library_clear_is_atomic_and_leaves_case_distinct_approver(self):
        resource,one,two=uuid4(),uuid4(),uuid4()
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=resource,scope='public',owner_user_id=None,course_ref='course',
                title='shared',publication_state='published',created_by_user_id='other@example.invalid'))
            session.flush()
            for ident,number,approver in ((one,1,self.owner),(two,2,self.owner.upper())):
                session.add(RagLibraryVersion(id=ident,resource_id=resource,version_number=number,state='active',
                    original_retention='public',created_by_user_id='other@example.invalid',approved_by_user_id=approver))
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with self.factory.begin() as session:
                clear_nominal_library_approvals(session,owner=self.owner,site='site',configured_site='site')
                raise RuntimeError('rollback')
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryVersion,one).approved_by_user_id,self.owner)
            self.assertEqual(session.get(RagLibraryVersion,two).approved_by_user_id,self.owner.upper())
        with self.factory.begin() as session:
            self.assertEqual(clear_nominal_library_approvals(session,owner=self.owner,site='site',configured_site='site'),1)
        with self.factory() as session:
            self.assertIsNone(session.get(RagLibraryVersion,one).approved_by_user_id)
            self.assertEqual(session.get(RagLibraryVersion,two).approved_by_user_id,self.owner.upper())

    def test_case_insensitive_sql_candidates_are_filtered_byte_exactly(self):
        from types import SimpleNamespace
        rows = [SimpleNamespace(id=uuid4(),approved_by_user_id=self.owner),
                SimpleNamespace(id=uuid4(),approved_by_user_id=self.owner.upper())]
        class CaseInsensitiveDB:
            def __init__(self): self.reads=0
            def scalars(self, query):
                self.reads += 1
                return iter(rows if self.reads == 1 else [])
            def flush(self): pass
        self.assertEqual(clear_nominal_library_approvals(CaseInsensitiveDB(),owner=self.owner,
            site='site',configured_site='site'),1)
        self.assertIsNone(rows[0].approved_by_user_id)
        self.assertEqual(rows[1].approved_by_user_id,self.owner.upper())
