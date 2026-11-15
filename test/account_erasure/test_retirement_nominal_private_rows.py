"""Nominal legacy cleanup preserves other sites, issuers and owners."""
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import select
from scr.DB.crud.raven_provenance import canonical_raven_provenance_key
from scr.DB.models.browser_session import BrowserAuthAccess, BrowserAuthFamily, BrowserAuthIdentity, BrowserAuthRefresh
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_browser_sql import remove_nominal_browser_auth
from scr.stores.access.retirement_approved_facts import remove_nominal_approved_facts
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_foreign_approver import pseudonymize_foreign_fact_approver
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class NominalRowsTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        BrowserAuthRefresh.__table__.create(self.engine)
        BrowserAuthAccess.__table__.create(self.engine)

    def browser(self, ident, owner, issuer):
        with self.factory.begin() as session:
            session.add(BrowserAuthIdentity(identity_hash=ident,owner_binding_hash=ident,issuer=issuer,subject=ident,owner_user_id=owner))
            session.add(BrowserAuthFamily(id=ident,issuer=issuer,subject=ident,owner_user_id=owner,
                scope_hash='a'*64,created=0,expires=9999999999,revoked=False)); session.flush()
            session.add(BrowserAuthRefresh(token_hash='r'+ident,family_id=ident,status='current'))
            session.add(BrowserAuthAccess(token_hash='a'+ident,family_id=ident,expires=9999999999))

    def fact(self, *, owner=None, site='site', epoch=None, approver=None, corrupt=False):
        ident=uuid4(); owner=owner or self.owner; approver=approver or owner
        key=canonical_raven_provenance_key(record_type='approved_fact',values=(owner,site,'channel','message',str(ident)))
        with self.factory.begin() as session:
            session.add(UserMemoryFact(id=ident,user_id=owner,owner_identity_epoch=epoch,approved_by_user_id=approver,
                record_type='approved_fact',kind='preference',content='synthetic',approved_at=datetime.now(timezone.utc),
                raven_site=site,raven_channel_id='channel',raven_source_message_id='message',
                raven_provenance_key='bad' if corrupt else key))
        return ident

    def test_browser_binding_removes_only_configured_issuer_and_owner(self):
        for ident,owner,issuer in (('mine',self.owner,'https://site'),('other_site',self.owner,'https://other'),
                                   ('other_owner','other@example.invalid','https://site')):
            self.browser(ident,owner,issuer)
        with self.assertRaises(ValueError):
            with self.factory.begin() as session:
                remove_nominal_browser_auth(session,owner=self.owner,site='site',configured_site='wrong',issuer='https://site')
        with self.factory.begin() as session:
            counts=remove_nominal_browser_auth(session,owner=self.owner,site='site',configured_site='site',issuer='https://site')
        self.assertEqual(list(counts.values()),[1,1,1,1])
        with self.factory() as session:
            for model in (BrowserAuthFamily,BrowserAuthIdentity):
                self.assertIsNone(session.get(model,'mine'))
                self.assertIsNotNone(session.get(model,'other_site')); self.assertIsNotNone(session.get(model,'other_owner'))
            self.assertIsNone(session.get(BrowserAuthAccess,'amine'))
            self.assertIsNotNone(session.get(BrowserAuthRefresh,'rother_site'))

    def test_facts_remove_current_and_nominal_but_preserve_other_scope(self):
        mine=self.fact(epoch=self.epoch); legacy=self.fact(); other_epoch=self.fact(epoch='b'*64)
        other_site=self.fact(site='other'); other_owner=self.fact(owner='other@example.invalid')
        with self.factory.begin() as session:
            self.assertEqual(remove_nominal_approved_facts(session,owner=self.owner,site='site',epoch=self.epoch),2)
        with self.factory() as session:
            for ident in (mine,legacy): self.assertIsNone(session.get(UserMemoryFact,ident))
            for ident in (other_epoch,other_site,other_owner): self.assertIsNotNone(session.get(UserMemoryFact,ident))

    def test_invalid_fact_rolls_back_previous_changes(self):
        mine=self.fact(); bad=self.fact(corrupt=True)
        with self.assertRaises(RetirementOperationConflict):
            with self.factory.begin() as session:
                remove_nominal_approved_facts(session,owner=self.owner,site='site',epoch=self.epoch)
        with self.factory() as session:
            self.assertIsNotNone(session.get(UserMemoryFact,mine)); self.assertIsNotNone(session.get(UserMemoryFact,bad))

    def test_other_owners_fact_keeps_content_and_provenance_with_opaque_approver(self):
        other=self.fact(owner='other@example.invalid',approver=self.owner)
        foreign_site=self.fact(owner='other@example.invalid',site='other',approver=self.owner)
        mine=self.fact(approver='reviewer@example.invalid')
        alias='retired-'+'c'*32+'@account.invalid'
        with self.factory() as session:
            before=session.get(UserMemoryFact,other)
            original=(before.user_id,before.content,before.raven_provenance_key,before.approved_at)
        with self.factory.begin() as session:
            self.assertEqual(pseudonymize_foreign_fact_approver(session,owner=self.owner,site='site',retained_alias=alias),1)
            self.assertEqual(remove_nominal_approved_facts(session,owner=self.owner,site='site',epoch=self.epoch),1)
        with self.factory() as session:
            kept=session.get(UserMemoryFact,other)
            self.assertEqual((kept.user_id,kept.content,kept.raven_provenance_key,kept.approved_at),original)
            self.assertEqual(kept.approved_by_user_id,alias)
            self.assertEqual(session.get(UserMemoryFact,foreign_site).approved_by_user_id,self.owner)
            self.assertIsNone(session.get(UserMemoryFact,mine))

    def test_alias_requires_canonical_non_owner_value(self):
        with self.factory.begin() as session:
            for alias in ('person@example.invalid','retired-'+'A'*32+'@account.invalid',self.owner):
                with self.subTest(alias=alias),self.assertRaises(ValueError):
                    pseudonymize_foreign_fact_approver(session,owner=self.owner,site='site',retained_alias=alias)

    def test_browser_and_pseudonymization_roll_back_together(self):
        self.browser('mine',self.owner,'https://site')
        foreign=self.fact(owner='other@example.invalid',approver=self.owner)
        alias='retired-'+'c'*32+'@account.invalid'
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with self.factory.begin() as session:
                remove_nominal_browser_auth(session,owner=self.owner,site='site',configured_site='site',issuer='https://site')
                pseudonymize_foreign_fact_approver(session,owner=self.owner,site='site',retained_alias=alias)
                raise RuntimeError('rollback')
        with self.factory() as session:
            self.assertIsNotNone(session.get(BrowserAuthFamily,'mine'))
            self.assertIsNotNone(session.get(BrowserAuthRefresh,'rmine'))
            self.assertEqual(session.get(UserMemoryFact,foreign).approved_by_user_id,self.owner)
