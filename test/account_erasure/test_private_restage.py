"""Private re-extraction uses actual reservations, storage and SQL fences."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.library.private_restage import restage_one
from scr.stores.library.core import LibraryRepository
import test_private_upload_api as fixture


class PrivateRestageTests(unittest.TestCase):
    setUp = fixture.PrivateUploadApiTests.setUp
    upload = fixture.PrivateUploadApiTests.upload

    def prepare(self):
        accepted = self.upload()
        with self.factory.begin() as session:
            resource = session.get(RagLibraryResource, accepted.resource_id)
            version = session.get(RagLibraryVersion, accepted.version_id)
            resource.active_version_id = version.id
            row = SimpleNamespace(id=resource.id, active_version_id=version.id, owner_user_id=resource.owner_user_id,
                owner_identity_epoch=resource.owner_identity_epoch, course_ref=resource.course_ref)
            return row, version.original_relative_path, version.original_digest

    def run_one(self, row, path, digest, resolver=lambda _: "a" * 64):
        return restage_one(self.factory, self.store, row, path=path, digest=digest, site="site",
                           identity_resolver=resolver, revision="restage-test")

    def test_commit_and_replay_preserve_originals(self):
        row, path, digest = self.prepare()
        self.assertTrue(self.run_one(row, path, digest))
        self.assertFalse(self.run_one(row, path, digest))
        with self.factory() as session:
            versions = list(session.scalars(select(RagLibraryVersion).where(
                RagLibraryVersion.idempotency_key == "restage-test")))
            self.assertEqual(len(versions), 1)
            self.assertEqual(self.store.read_original(relative_path=versions[0].original_relative_path, max_bytes=1024),
                             b"private content")
            states = list(session.scalars(select(PrivateUploadReservation.state)))
            self.assertEqual(states.count("attached"), 2)
            self.assertEqual(states.count("cleaned"), 1)

    def test_real_orchestration_stages_once_then_empty(self):
        from tools.library_restage_private import restage_private_files
        self.prepare()
        first = restage_private_files(self.factory, self.store, batch=2, site="site", identity_resolver=lambda _: "a" * 64)
        second = restage_private_files(self.factory, self.store, batch=2, site="site", identity_resolver=lambda _: "a" * 64)
        self.assertEqual((first.pending, len(first.staged), first.failed), (1, 1, {}))
        self.assertEqual((second.pending, second.staged, second.failed), (0, [], {}))

    def test_unproven_epoch_and_corrupt_digest_never_write_copy(self):
        row, path, digest = self.prepare()
        with patch.object(self.store, "copy_private_original", wraps=self.store.copy_private_original) as copy:
            for epoch in (None, "b" * 64):
                row.owner_identity_epoch = epoch
                with self.assertRaises(ValueError): self.run_one(row, path, digest)
            copy.assert_not_called()
        row.owner_identity_epoch = "a" * 64
        with self.assertRaises(ValueError): self.run_one(row, path, "0" * 64)

    def test_failure_after_copy_recovers_reservation(self):
        row, path, digest = self.prepare()
        with patch.object(LibraryRepository, "stage_reextract_version", side_effect=RuntimeError("failure")):
            with self.assertRaises(RuntimeError): self.run_one(row, path, digest)
        with self.factory() as session:
            reservations = list(session.scalars(select(PrivateUploadReservation)))
            cleaned = [item for item in reservations if item.state == "cleaned"]
            self.assertEqual(len(cleaned), 1)
            self.assertFalse((self.store.root / cleaned[0].relative_path).exists())

    def test_retirement_before_reservation_refuses_copy(self):
        row, path, digest = self.prepare()
        with self.factory.begin() as session:
            start_retirement(session, reference="synthetic-restage-1", site="site",
                owner_user_id=row.owner_user_id, identity_epoch=row.owner_identity_epoch)
        with patch.object(self.store, "copy_private_original", wraps=self.store.copy_private_original) as copy:
            with self.assertRaises(ValueError): self.run_one(row, path, digest)
            copy.assert_not_called()

    def test_identity_outage_after_reservation_recovers_without_copy(self):
        row, path, digest = self.prepare()
        calls = []
        def resolver(_):
            calls.append(True)
            if len(calls) == 1: return "a" * 64
            raise RuntimeError("identity offline")
        with patch.object(self.store, "copy_private_original", wraps=self.store.copy_private_original) as copy:
            with self.assertRaises(Exception): self.run_one(row, path, digest, resolver)
            copy.assert_not_called()
        with self.factory() as session:
            self.assertEqual(list(session.scalars(select(PrivateUploadReservation.state))).count("cleaned"), 1)

    def test_wrong_owner_cannot_copy_another_resource(self):
        row, path, digest = self.prepare()
        row.owner_user_id = "other@example.com"
        with patch.object(self.store, "copy_private_original", wraps=self.store.copy_private_original) as copy:
            with self.assertRaises(ValueError): self.run_one(row, path, digest)
            copy.assert_not_called()

    def test_retirement_after_reservation_leaves_recovery_to_retirement(self):
        from contextlib import contextmanager
        from scr.stores.library import private_restage
        from scr.stores.library.private_upload_reservation import recover_private_upload
        row, path, digest = self.prepare()
        original_writer = private_restage.private_upload_writer
        @contextmanager
        def racing_writer(*args, **kwargs):
            with self.factory.begin() as session:
                start_retirement(session, reference="synthetic-restage-2", site="site",
                    owner_user_id=row.owner_user_id, identity_epoch=row.owner_identity_epoch)
            with original_writer(*args, **kwargs) as value:
                yield value
        with patch.object(private_restage, "private_upload_writer", racing_writer), \
                patch.object(self.store, "copy_private_original", wraps=self.store.copy_private_original) as copy:
            with self.assertRaises(ValueError): self.run_one(row, path, digest)
            copy.assert_not_called()
        with self.factory() as session:
            pending = list(session.scalars(select(PrivateUploadReservation).where(
                PrivateUploadReservation.state == "writing")))
            self.assertEqual(len(pending), 1)
            version_id = pending[0].version_id
        recover_private_upload(self.factory, original_store=self.store, root=str(self.store.root),
                               version_id=version_id, reference="synthetic-restage-2")
        with self.factory() as session:
            self.assertEqual(session.get(PrivateUploadReservation, version_id).state, "cleaned")
