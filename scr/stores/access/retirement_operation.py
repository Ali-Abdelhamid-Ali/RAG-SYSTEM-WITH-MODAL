"""Transactional identity binding for a confirmed retirement operation.

The caller authenticates the confirmation. The subject row serializes starts
and is released only after an independently proven terminal completion.
"""
from sqlalchemy.exc import IntegrityError
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.validation import validate_access_user_id
from scr.shared.retirement_contract import EPOCH as _EPOCH, REFERENCE as _REFERENCE, RetirementOperationConflict
from scr.DB.identity_write_guard import (
    _deny_retired_epoch as _deny_retired_epoch,
    _subject_for_epoch as _subject_for_epoch,
    _subject_locked as _subject_locked,
    lock_retirement_subject as lock_retirement_subject,
    require_identity_writable as require_identity_writable,
    require_subject_writable as require_subject_writable,
)
from scr.shared.retirement_contract import RetirementSubjectRace as RetirementSubjectRace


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
    subject = _subject_for_epoch(session, site=site, owner_user_id=owner_user_id,
        identity_epoch=identity_epoch, reference=reference)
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
