"""Transactional identity binding for a confirmed retirement operation.

The caller authenticates the confirmation. The subject row serializes starts
and is released only after an independently proven terminal completion.
"""
import re
from sqlalchemy.exc import IntegrityError
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.validation import validate_access_user_id

_REFERENCE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{7,63}\Z")
_EPOCH = re.compile(r"\A[0-9a-f]{64}\Z")


class RetirementOperationConflict(ValueError):
    """The operation or subject is already bound differently."""


class RetirementSubjectRace(RetirementOperationConflict):
    """Concurrent creation requires a complete transaction retry."""


def _subject_locked(session, site, owner_user_id):
    key = {"site": site, "owner_user_id": owner_user_id}
    subject = session.get(IdentityRetirementSubject, key, with_for_update=True)
    if subject is not None:
        return subject
    try:
        subject = IdentityRetirementSubject(**key)
        session.add(subject)
        session.flush()
        return subject
    except IntegrityError as error:
        # The caller must roll back and retry in a fresh transaction.
        raise RetirementSubjectRace("retirement subject concurrent conflict; retry transaction") from error


def start_retirement(session, *, reference: str, site: str, owner_user_id: str, identity_epoch: str):
    """Start or replay the same binding in the caller's transaction."""
    validate_access_user_id(owner_user_id)
    if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
        raise ValueError("retirement reference is invalid")
    if not isinstance(site, str) or not site or site != site.strip() or len(site) > 255:
        raise ValueError("retirement site is invalid")
    if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
        raise ValueError("retirement epoch is invalid")
    row = session.get(IdentityRetirementOperation, reference)
    if row is not None and (row.reference, row.site, row.owner_user_id, row.identity_epoch) != (
        reference, site, owner_user_id, identity_epoch
    ):
        raise RetirementOperationConflict("retirement operation binding conflicts")
    subject = _subject_locked(session, site, owner_user_id)
    row = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if row is not None:
        if (row.reference, row.site, row.owner_user_id, row.identity_epoch) != (reference, site, owner_user_id, identity_epoch):
            raise RetirementOperationConflict("retirement operation binding conflicts")
        return row
    if subject.active_reference is not None:
        raise RetirementOperationConflict("another retirement is active for this identity")
    try:
        row = IdentityRetirementOperation(reference=reference, site=site, owner_user_id=owner_user_id,
                                          identity_epoch=identity_epoch, state="accepted")
        session.add(row)
        session.flush()
    except IntegrityError as error:
        raise RetirementOperationConflict("retirement operation concurrent conflict; retry transaction") from error
    subject.active_reference = reference
    session.flush()
    return row


def release_retirement_subject(session, *, reference: str) -> None:
    """Release only an independently proven completed operation; retain its history."""
    row = session.get(IdentityRetirementOperation, reference)
    if row is None:
        raise RetirementOperationConflict("retirement operation is unavailable")
    subject = _subject_locked(session, row.site, row.owner_user_id)
    row = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if row.state != "complete" or subject.active_reference != reference:
        raise RetirementOperationConflict("retirement operation is not releasable")
    subject.active_reference = None
    session.flush()


def require_subject_writable(session, *, site: str, owner_user_id: str) -> None:
    """Lock the shared subject row and refuse writes during active retirement."""
    validate_access_user_id(owner_user_id)
    if not isinstance(site, str) or not site or site != site.strip() or len(site) > 255:
        raise ValueError("retirement site is invalid")
    if _subject_locked(session, site, owner_user_id).active_reference is not None:
        raise RetirementOperationConflict("identity retirement is active")


def lock_retirement_subject(session, *, site: str, owner_user_id: str):
    """Lock the subject even during retirement, for bounded recovery work."""
    validate_access_user_id(owner_user_id)
    if not isinstance(site, str) or not site or site != site.strip() or len(site) > 255:
        raise ValueError("retirement site is invalid")
    return _subject_locked(session, site, owner_user_id)


def require_identity_writable(session, *, site: str, owner_user_id: str, identity_epoch: str) -> None:
    """Fence active retirement and any already-retired account epoch."""
    if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
        raise ValueError("identity epoch is required")
    require_subject_writable(session, site=site, owner_user_id=owner_user_id)
    from sqlalchemy import select
    retired = session.scalar(select(IdentityRetirementOperation.reference).where(
        IdentityRetirementOperation.site == site, IdentityRetirementOperation.owner_user_id == owner_user_id,
        IdentityRetirementOperation.identity_epoch == identity_epoch,
    ).limit(1))
    if retired is not None:
        raise RetirementOperationConflict("account epoch has a retirement operation")
