"""Shared transactional account-write admission, independent of cleanup workflow."""
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_, select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.validation import validate_access_user_id
from scr.shared.retirement_contract import EPOCH as _EPOCH, RetirementOperationConflict, RetirementSubjectRace
from scr.shared.retirement_epoch_contract import retired_epoch_digest


def _deny_retired_epoch(session, *, site, identity_epoch, reference=None):
    predicate = RetirementCompletion.epoch_digest == retired_epoch_digest(site, identity_epoch)
    if reference is not None:
        predicate = or_(predicate, RetirementCompletion.reference == reference)
    # A current locking read must see a completion that committed while this
    # transaction waited for the subject, even with an older RR snapshot.
    terminal = session.scalar(select(RetirementCompletion.reference).where(
        RetirementCompletion.state.in_(('finalizing', 'complete')), predicate).limit(1).with_for_update())
    if terminal is not None:
        raise RetirementOperationConflict('account epoch is retired')


def _subject_for_epoch(session, *, site, owner_user_id, identity_epoch, reference=None):
    # Lock the existing row or its insertion gap, but do not persist a raw name
    # until the terminal check has passed. A caller may catch a refusal and
    # commit; refusal must never leave a resurrected identity row behind.
    subject = session.get(IdentityRetirementSubject,
        {'site': site, 'owner_user_id': owner_user_id}, with_for_update=True)
    _deny_retired_epoch(session, site=site, identity_epoch=identity_epoch, reference=reference)
    return subject if subject is not None else _subject_locked(session, site, owner_user_id)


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
    validate_access_user_id(owner_user_id)
    if not isinstance(site, str) or not site or site != site.strip() or len(site) > 255:
        raise ValueError('retirement site is invalid')
    subject = _subject_for_epoch(session, site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
    if subject.active_reference is not None:
        raise RetirementOperationConflict('identity retirement is active')
    retired = session.scalar(select(IdentityRetirementOperation.reference).where(
        IdentityRetirementOperation.site == site, IdentityRetirementOperation.owner_user_id == owner_user_id,
        IdentityRetirementOperation.identity_epoch == identity_epoch,
    ).limit(1).with_for_update())
    if retired is not None:
        raise RetirementOperationConflict("account epoch has a retirement operation")
