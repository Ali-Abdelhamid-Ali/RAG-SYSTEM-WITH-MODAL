"""Nonblocking shared/exclusive worker barrier on the existing originals volume.

Every participating process must use the same flock-capable filesystem. Lock
files stay in place; unlinking an open lock inode can split synchronization.
"""
import fcntl
from hashlib import sha256
import json
import os
import stat
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.shared.retirement_contract import RetirementOperationConflict, RetirementSubjectRace
from scr.DB.identity_write_guard import lock_retirement_subject, require_identity_writable
from scr.shared.retirement_contract import RetirementLease as _Lock


class WorkerBarrierBlocked(RuntimeError):
    """A retirement or exclusive drain prevents starting this work."""


class RetirementWorkerBarrier:
    def __init__(self, root: str, session_factory):
        if not isinstance(root, str) or not root or not os.path.isabs(root):
            raise ValueError("worker barrier requires an absolute shared root")
        self._root, self._factory = root, session_factory

    def _canonical_worker_identity(self, *, site, owner_user_id, identity_epoch):
        # Four attempts cover the four simultaneous first admissions exercised
        # by the API contract. Retry only a race raised inside the transaction,
        # after its context has rolled back, never an uncertain commit failure.
        for attempt in range(4):
            body_race = None
            try:
                with self._factory() as session, session.begin():
                    try:
                        require_identity_writable(session, site=site, owner_user_id=owner_user_id,
                                                  identity_epoch=identity_epoch)
                        subject = lock_retirement_subject(session, site=site, owner_user_id=owner_user_id)
                        canonical = subject.site, subject.owner_user_id
                    except RetirementSubjectRace as error:
                        body_race = error
                        raise
                return canonical
            except RetirementSubjectRace as error:
                if error is not body_race or attempt == 3:
                    raise

    def _lock(self, site: str, owner_user_id: str, *, exclusive: bool):
        if any(not isinstance(v, str) or not v for v in (site, owner_user_id)):
            raise ValueError("worker barrier identity is invalid")
        key = sha256(json.dumps(["retirement-worker-v1", site, owner_user_id],
                                separators=(",", ":")).encode()).hexdigest()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root_fd = os.open(self._root, flags)
        try:
            try: os.mkdir(".retirement-worker-locks", 0o700, dir_fd=root_fd)
            except FileExistsError: pass
            directory = os.open(".retirement-worker-locks", flags, dir_fd=root_fd)
            try:
                fd = os.open(key + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            finally:
                os.close(directory)
        finally:
            os.close(root_fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError("worker barrier file is invalid")
            try: fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return None
            token = _Lock(fd)
            token.root = self._root
            return token
        except BaseException:
            os.close(fd)
            raise

    def acquire_worker(self, *, site: str, owner_user_id: str, identity_epoch: str):
        """Acquire shared first, then check SQL fence; None means wait/refuse."""
        if not identity_epoch:
            return None
        # The subject row supplies the database-canonical spelling; hashing a
        # raw user string could split one case-insensitive SQL identity into
        # distinct lock files. Do not hold this transaction while taking flock.
        try:
            canonical_site, canonical_owner = self._canonical_worker_identity(
                site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
        except RetirementOperationConflict:
            return None
        token = self._lock(canonical_site, canonical_owner, exclusive=False)
        if token is None: return None
        try:
            with self._factory() as session, session.begin():
                require_identity_writable(session, site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
                subject = lock_retirement_subject(session, site=site, owner_user_id=owner_user_id)
                if (subject.site, subject.owner_user_id) != (canonical_site, canonical_owner):
                    token.close()
                    return None
            return token
        except RetirementOperationConflict:
            token.close()
            return None
        except BaseException:
            token.close()
            raise

    def acquire_retirement(self, *, reference: str):
        """Read committed fence, acquire exclusive without SQL locks, recheck it."""
        with self._factory() as session:
            operation = session.get(IdentityRetirementOperation, reference)
            if operation is None: raise RetirementOperationConflict("retirement operation is unavailable")
            site, owner = operation.site, operation.owner_user_id
            subject = session.get(IdentityRetirementSubject, {"site": site, "owner_user_id": owner})
            if subject is None or subject.active_reference != reference:
                raise RetirementOperationConflict("retirement subject fence is unavailable")
            canonical_site, canonical_owner = subject.site, subject.owner_user_id
        token = self._lock(canonical_site, canonical_owner, exclusive=True)
        if token is None: return None
        try:
            with self._factory() as session:
                subject = session.get(IdentityRetirementSubject, {"site": site, "owner_user_id": owner})
                if subject is None or subject.active_reference != reference:
                    raise RetirementOperationConflict("retirement subject fence changed")
            token.retirement_reference = reference
            return token
        except BaseException:
            token.close()
            raise
