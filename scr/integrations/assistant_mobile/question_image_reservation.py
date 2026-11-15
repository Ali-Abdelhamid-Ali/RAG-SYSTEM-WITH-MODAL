"""Durable mobile-image reservations; caller supplies a verified account epoch."""
import re
from uuid import UUID, uuid5, NAMESPACE_URL

from sqlalchemy import select

from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.stores.access.retirement_operation import require_subject_writable
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence

_EPOCH = re.compile(r'\A[0-9a-f]{64}\Z')


def reserve_image(session, *, site: str, owner_user_id: str, identity_epoch: str,
                  evidence: QuestionImageEvidence) -> UUID:
    """Reserve before bytes are written; the caller commits this transaction."""
    evidence.validate()
    if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
        raise ValueError('image account epoch is invalid')
    require_subject_writable(session, site=site, owner_user_id=owner_user_id)
    retired = session.scalar(select(IdentityRetirementOperation.reference).where(
        IdentityRetirementOperation.site == site, IdentityRetirementOperation.owner_user_id == owner_user_id,
        IdentityRetirementOperation.identity_epoch == identity_epoch).limit(1))
    if retired is not None:
        raise ValueError('image account epoch is retired')
    rid = uuid5(NAMESPACE_URL, f'mobile-image-v1:{evidence.channel_id}:{evidence.message_id}:{evidence.index}')
    row = session.get(QuestionImageReservation, rid, with_for_update=True)
    binding = (site, owner_user_id, identity_epoch, evidence.channel_id, evidence.message_id, evidence.index)
    if row is None:
        row = QuestionImageReservation(id=rid, site=site, owner_user_id=owner_user_id,
            identity_epoch=identity_epoch, channel_id=evidence.channel_id, message_id=evidence.message_id,
            image_index=evidence.index, state='reserved')
        session.add(row); session.flush()
    elif (row.site, row.owner_user_id, row.identity_epoch, row.channel_id, row.message_id, row.image_index) != binding or row.state != 'reserved':
        raise ValueError('image reservation binding conflicts')
    return rid


class GuardedQuestionImageStager:
    """File-only writer: commit reservation, then hold flock and subject through put."""
    def __init__(self, *, stager, session_factory, site, identity_epoch_resolver):
        from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
        if not isinstance(stager._store, FileMobileImageStore):
            raise ValueError('shared file image store is required')
        self._stager, self._factory, self._site = stager, session_factory, site
        self._resolver = identity_epoch_resolver
        self._root = str(stager._store._root)

    @property
    def max_input_bytes(self):
        return self._stager.max_input_bytes

    def stage(self, *, owner_user_id, identity_epoch, channel_id, message_id, content, index=0):
        from scr.stores.library.semantic_scope_lock import semantic_version_lock
        evidence = QuestionImageEvidence(channel_id, message_id, index)
        try:
            epoch = self._resolver(owner_user_id)
            if not identity_epoch or epoch != identity_epoch:
                raise ValueError('image account epoch mismatch')
            with self._factory.begin() as session:
                rid = reserve_image(session, site=self._site, owner_user_id=owner_user_id,
                                    identity_epoch=epoch, evidence=evidence)
        except Exception as error:
            raise RuntimeError('image reservation unavailable') from error
        with semantic_version_lock(self._root, rid):
            with self._factory.begin() as session:
                try:
                    checked = reserve_image(session, site=self._site, owner_user_id=owner_user_id,
                                            identity_epoch=epoch, evidence=evidence)
                    if checked != rid:
                        raise ValueError('image reservation binding conflicts')
                except Exception as error:
                    raise RuntimeError('image reservation unavailable') from error
                return self._stager.stage(channel_id=channel_id, message_id=message_id, content=content, index=index, reservation_id=rid)

    def forget(self, *, channel_id, message_id):
        self._stager.forget(channel_id=channel_id, message_id=message_id)


def erase_reserved_image(session_factory, *, root: str, store, reservation_id: UUID, reference: str) -> None:
    """Clean one authorized reservation under flock then subject lock; no broad scan."""
    from scr.integrations.assistant_mobile.question_image_erasure import erase_and_verify_file_images, verify_image_path_absent
    from scr.stores.access.retirement_operation import _subject_locked
    from scr.stores.library.semantic_scope_lock import semantic_version_lock
    from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
    if not isinstance(store, FileMobileImageStore) or str(store._root) != root:
        raise ValueError('shared file image store is required')
    with semantic_version_lock(root, reservation_id):
        with session_factory.begin() as session:
            row = session.get(QuestionImageReservation, reservation_id)
            if row is None:
                raise ValueError('image reservation is unavailable')
            subject = _subject_locked(session, row.site, row.owner_user_id)
            operation = session.get(IdentityRetirementOperation, reference)
            if (subject.active_reference != reference or operation is None or
                (operation.site, operation.owner_user_id, operation.identity_epoch) !=
                    (row.site, row.owner_user_id, row.identity_epoch)):
                raise ValueError('image reservation retirement mismatch')
            row = session.get(QuestionImageReservation, reservation_id, with_for_update=True)
            if row.state not in ('reserved', 'cleaned'):
                raise ValueError('image reservation state is invalid')
            erase_and_verify_file_images(store, root, (QuestionImageEvidence(row.channel_id, row.message_id, row.image_index),))
            store.delete_reserved_temp(reservation_id)
            verify_image_path_absent(store._root / f".reserved-{reservation_id.hex}")
            row.state = 'cleaned'
            session.flush()
