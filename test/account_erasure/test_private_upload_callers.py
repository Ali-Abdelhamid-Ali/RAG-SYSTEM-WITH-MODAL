"""Browser and StudentFiles reject stale or unavailable identity before writes."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from scr.controllers.basecontroller import DependencyUnavailable
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibraryResourceKeyAlias
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import StudentFiles
from scr.integrations.library_browser import BrowserLibraryService
from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor
from scr.stores.library.storage import LibraryOriginalStore


class PrivateUploadCallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                      RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibraryResourceKeyAlias):
            model.__table__.create(engine)
        self.factory = sessionmaker(engine, expire_on_commit=False)
        self.store = LibraryOriginalStore(Path(self.tmp.name) / "originals")
        self.store.root.mkdir()
        self.actor = LibraryActor(owner_user_id="student@example.com", roles=frozenset(),
                                  allowed_course_refs=frozenset({"course"}), identity_epoch="a" * 64)

    def runtime(self, resolver):
        class Identity:
            def resolve_fresh(_self, **_kwargs): return self.actor
        return IsolatedLibraryRuntime(self.factory, Identity(), self.store, "site", resolver)

    def assert_no_write(self):
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(PrivateUploadReservation)), 0)
        self.assertEqual(list(self.store.root.iterdir()), [])

    def test_studentfiles_stale_and_unavailable_fail_before_writing(self):
        def outage(_owner): raise RuntimeError("unavailable")
        for resolver, error in ((lambda _owner: "b" * 64, LibraryAccessDenied), (outage, DependencyUnavailable)):
            with self.subTest(error=error), self.assertRaises(error):
                StudentFiles(self.runtime(resolver)).stage(actor=self.actor, course_ref="course", filename="a.txt",
                    content_type="text/plain", content=b"private", idempotency_key="upload-request-123")
            self.assert_no_write()

    def test_browser_stale_and_unavailable_fail_before_writing(self):
        async def read_pdf(*_args):
            return SimpleNamespace(filename="a.pdf", content=b"%PDF-1.4 fake", digest="digest")
        async def live_context(_identity):
            return SimpleNamespace(parent_channel="channel", thread_channels=())
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rag_library_manual_upload_enabled=True)))
        identity = SimpleNamespace(owner_user_id=self.actor.owner_user_id)
        context = SimpleNamespace(parent_channel="channel", thread_channels=())
        def outage(_owner): raise RuntimeError("unavailable")
        for resolver, status in ((lambda _owner: "b" * 64, 403), (outage, 503)):
            browser = BrowserLibraryService(SimpleNamespace(read_pdf=read_pdf), live_context)
            async def actor(_request, _owner): return SimpleNamespace(actor=self.actor, runtime=self.runtime(resolver))
            browser._actor = actor
            with self.subTest(status=status), self.assertRaises(HTTPException) as caught:
                asyncio.run(browser.stage_pdf(request, identity=identity, context=context,
                                             channel="channel", source="message", course="course"))
            self.assertEqual(caught.exception.status_code, status)
            self.assert_no_write()

    def test_studentfiles_current_actor_can_stage(self):
        accepted = StudentFiles(self.runtime(lambda _owner: "a" * 64)).stage(actor=self.actor, course_ref="course",
            filename="a.txt", content_type="text/plain", content=b"private", idempotency_key="upload-request-123")
        with self.factory() as session:
            reservation = session.get(PrivateUploadReservation, accepted.version_id)
            self.assertEqual(reservation.state, "attached")
            self.assertTrue((self.store.root / reservation.relative_path).is_file())

    def test_browser_current_actor_can_stage(self):
        async def read_pdf(*_args):
            return SimpleNamespace(filename="a.pdf", content=b"%PDF-1.4 fake", digest="digest")
        async def live_context(_identity):
            return SimpleNamespace(parent_channel="channel", thread_channels=())
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rag_library_manual_upload_enabled=True)))
        identity = SimpleNamespace(owner_user_id=self.actor.owner_user_id)
        context = SimpleNamespace(parent_channel="channel", thread_channels=())
        browser = BrowserLibraryService(SimpleNamespace(read_pdf=read_pdf), live_context)
        async def actor(_request, _owner):
            return SimpleNamespace(actor=self.actor, runtime=self.runtime(lambda _owner: "a" * 64))
        browser._actor = actor
        accepted = asyncio.run(browser.stage_pdf(request, identity=identity, context=context,
                                                 channel="channel", source="message", course="course"))
        with self.factory() as session:
            from uuid import UUID
            reservation = session.get(PrivateUploadReservation, UUID(accepted["version_id"]))
            self.assertEqual(reservation.state, "attached")
            self.assertTrue((self.store.root / reservation.relative_path).is_file())


if __name__ == "__main__": unittest.main()
