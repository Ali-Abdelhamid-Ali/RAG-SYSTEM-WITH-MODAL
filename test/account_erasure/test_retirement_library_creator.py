"""Remap only exact creator identities, retaining shared provenance and bytes."""
from datetime import datetime, timezone
from uuid import uuid4
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_library_creator import remap_nominal_library_creators
from retirement_sql_fixture import SQLFinalizerFixture


class LibraryCreatorTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        self.alias = 'retired-'+'c'*32+'@account.invalid'
        self.resource, self.version, self.other = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as session:
            for ident, creator in ((self.resource,self.owner),(self.other,'other@example.invalid')):
                session.add(RagLibraryResource(id=ident,scope='public',owner_user_id=None,course_ref='course',
                    title='shared material',publication_state='published',created_by_user_id=creator,
                    created_at=datetime(2025,1,1,tzinfo=timezone.utc),updated_at=datetime(2025,1,2,tzinfo=timezone.utc)))
            session.flush()
            session.add(RagLibraryVersion(id=self.version,resource_id=self.resource,version_number=1,state='active',
                original_retention='public',extracted_text='shared content',created_by_user_id=self.owner,
                approved_by_user_id='other@example.invalid',created_at=datetime(2025,1,3,tzinfo=timezone.utc)))

    def remap(self, session, **changes):
        values=dict(owner=self.owner,site='site',configured_site='site',retained_alias=self.alias)
        return remap_nominal_library_creators(session, **(values | changes))

    def test_shared_resource_content_other_identity_and_timestamps_preserved(self):
        with self.factory() as session:
            r=session.get(RagLibraryResource,self.resource); v=session.get(RagLibraryVersion,self.version)
            before=(r.title,r.owner_user_id,r.created_at,r.updated_at,v.extracted_text,v.approved_by_user_id,v.created_at)
        with self.factory.begin() as session: self.assertEqual(self.remap(session),{'library_resources':1,'library_versions':1})
        with self.factory() as session:
            r=session.get(RagLibraryResource,self.resource); v=session.get(RagLibraryVersion,self.version)
            self.assertEqual((r.title,r.owner_user_id,r.created_at,r.updated_at,v.extracted_text,v.approved_by_user_id,v.created_at),before)
            self.assertEqual((r.created_by_user_id,v.created_by_user_id),(self.alias,self.alias))
            self.assertEqual(session.get(RagLibraryResource,self.other).created_by_user_id,'other@example.invalid')

    def test_rollback_and_bad_binding(self):
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with self.factory.begin() as session:
                self.remap(session); raise RuntimeError('rollback')
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryResource,self.resource).created_by_user_id,self.owner)
            self.assertEqual(session.get(RagLibraryVersion,self.version).created_by_user_id,self.owner)
        with self.factory.begin() as session:
            for changes in ({'retained_alias':self.owner},{'configured_site':'other'},{'retained_alias':'not-an-alias'}):
                with self.subTest(changes=changes), self.assertRaises(ValueError): self.remap(session,**changes)

    def test_case_insensitive_query_only_updates_exact_creator_id(self):
        from types import SimpleNamespace
        first, different = uuid4(), uuid4()
        class CaseInsensitiveSession:
            def __init__(self): self.reads=0; self.updated=[]
            def execute(self, statement):
                if statement.is_select:
                    self.reads += 1
                    rows = [SimpleNamespace(id=first,created_by_user_id=self_owner),
                            SimpleNamespace(id=different,created_by_user_id=self_owner.upper())] if self.reads == 1 else []
                    return SimpleNamespace(all=lambda: rows)
                self.updated.append(statement.compile().params)
                return SimpleNamespace(rowcount=1)
        self_owner=self.owner; session=CaseInsensitiveSession()
        self.assertEqual(self.remap(session),{'library_resources':1,'library_versions':0})
        values=list(session.updated[0].values())
        self.assertTrue(any(isinstance(value,list) and value == [first] for value in values))
        self.assertFalse(any(isinstance(value,list) and different in value for value in values))
