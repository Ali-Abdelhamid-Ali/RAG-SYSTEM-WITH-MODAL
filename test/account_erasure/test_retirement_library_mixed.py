"""Mixed legacy and proven resource cleanup staging regression."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import func, select
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_operation import start_retirement
import test_retirement_operation as fixture


class MixedLibraryCleanupTests(unittest.TestCase):
    setUp = fixture.RetirementOperationTests.setUp
    add_resource = fixture.RetirementOperationTests.add_resource

    def test_legacy_does_not_block_staging_proven_resources_or_change_others(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            target, version = self.add_resource(session)
            legacy, legacy_version = self.add_resource(session, epoch=None)
            other_epoch, other_version = self.add_resource(session, epoch="b" * 64)
            public, public_version = self.add_resource(session, scope="public")
            other_owner, owner_version = self.add_resource(session, owner="other@example.com")
        def snapshot(session, model, ident):
            row = session.get(model, ident)
            return tuple(getattr(row, column.key) for column in model.__table__.columns)
        untouched_resources = (legacy, other_epoch, public, other_owner)
        untouched_versions = (legacy_version, other_version, public_version, owner_version)
        with self.factory() as session:
            before = {(model, ident): snapshot(session, model, ident)
                      for model, ids in ((RagLibraryResource, untouched_resources),
                                         (RagLibraryVersion, untouched_versions)) for ident in ids}
        for _ in range(2):
            with self.factory.begin() as session:
                self.assertEqual(stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), 1)
                job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version))
                self.assertEqual((job.kind, job.state), ("cleanup", "pending"))
                self.assertEqual(session.get(RagLibraryResource, target).publication_state, "deletion_pending")
                self.assertEqual(session.scalar(select(func.count()).select_from(RagLibraryJob)), 1)
                self.assertEqual({key: snapshot(session, *key) for key in before}, before)
        with self.factory.begin() as session:
            # Simulate a finished worker to isolate the legacy progress check.
            session.get(RagLibraryResource, target).publication_state = "deleted"
            session.get(RagLibraryVersion, version).state = "deleted"
            session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version)).state = "completed"
            session.flush()
            self.assertEqual(advance_retirement_library(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), "library_jobs_completed")
            self.assertEqual(session.get(IdentityRetirementSubject, {"site": "site", "owner_user_id": self.subject["owner_user_id"]}).active_reference, self.subject["reference"])
            self.assertEqual({key: snapshot(session, *key) for key in before}, before)


if __name__ == "__main__": unittest.main()
