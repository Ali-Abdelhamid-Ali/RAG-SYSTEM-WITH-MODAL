"""Old or unbound worker identities never recreate raw subject rows."""
import tempfile
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
import test_retirement_completion_tombstone as tombstone_fixture


def test_old_epoch_and_missing_epoch_do_not_recreate_subject():
    fixture = tombstone_fixture.CompletionTombstoneTest()
    fixture.setUp()
    try:
        with tempfile.TemporaryDirectory() as root:
            barrier = RetirementWorkerBarrier(root, fixture.sessions)
            args = dict(site=fixture.binding['site'], owner_user_id=fixture.binding['owner_user_id'])
            assert barrier.acquire_worker(**args, identity_epoch=None) is None
            assert barrier.acquire_worker(**args, identity_epoch=fixture.binding['identity_epoch']) is None
            with fixture.sessions() as session:
                assert session.scalar(select(IdentityRetirementSubject.owner_user_id)) is None
            token = barrier.acquire_worker(**args, identity_epoch='6' * 64)
            assert token is not None
            token.close()
    finally:
        fixture.doCleanups()
