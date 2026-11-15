"""Reserve and fence one private re-extraction copy."""
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select

from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.core import LibraryRepository
from scr.stores.library.private_upload_reservation import (
    private_upload_writer, recover_private_upload, reserve_private_upload,
)


def _binding(session, row, path, digest, epoch):
    resource = session.get(RagLibraryResource, row.id, with_for_update=True)
    if (resource is None or resource.scope != "private" or resource.publication_state != "private"
            or resource.lms_source_key is not None
            or resource.owner_user_id != row.owner_user_id or resource.owner_identity_epoch != epoch
            or resource.course_ref != row.course_ref or resource.active_version_id != row.active_version_id):
        raise RetirementOperationConflict("private restage binding changed")
    source = session.get(RagLibraryVersion, row.active_version_id, with_for_update=True)
    if (source is None or source.resource_id != row.id or source.source_kind != "file"
            or source.source_name is None or source.source_media_type is None or source.original_relative_path != path
            or source.original_digest != digest):
        raise RetirementOperationConflict("private restage source changed")


def restage_one(factory, originals, row, *, path, digest, site, identity_resolver, revision):
    """Hold the subject fence through source copy, version staging and reservation commit."""
    epoch = identity_resolver(row.owner_user_id)
    if not epoch or row.owner_identity_epoch is None or row.owner_identity_epoch != epoch:
        raise RetirementOperationConflict("private restage identity unavailable")
    if not isinstance(path, str) or not isinstance(digest, str):
        raise RetirementOperationConflict("private restage original unavailable")
    version_id = uuid4()
    filename = path.split("/", 3)[-1]
    planned = originals.relative_path_for(retention="private", resource_id=row.id,
                                          version_id=version_id, filename=filename)
    reserved = False
    committed = False
    staged = False
    try:
        with factory() as session, session.begin():
            reserve_private_upload(session, site=site, owner_user_id=row.owner_user_id,
                identity_epoch=epoch, resource_id=row.id, version_id=version_id, relative_path=planned)
            _binding(session, row, path, digest, epoch)
        reserved = True
        with private_upload_writer(factory, root=str(originals.root), site=site,
                owner_user_id=row.owner_user_id, identity_epoch=epoch, version_id=version_id,
                identity_resolver=identity_resolver) as (session, reservation):
            _binding(session, row, path, digest, epoch)
            existing = session.scalar(select(RagLibraryVersion.id).where(
                RagLibraryVersion.resource_id == row.id, RagLibraryVersion.idempotency_key == revision).limit(1))
            if existing is None:
                written, copied = originals.copy_private_original(source_relative_path=path, expected_digest=digest,
                    resource_id=row.id, version_id=version_id)
                if written != planned or copied != digest:
                    raise RetirementOperationConflict("private restage copy changed")
                actor = LibraryActor(row.owner_user_id, frozenset(), frozenset({row.course_ref}), identity_epoch=epoch)
                repository = LibraryRepository(session)
                version = repository.stage_reextract_version(actor=actor, resource_id=row.id,
                    source_version_id=row.active_version_id, version_id=version_id,
                    original_relative_path=written, idempotency_key=revision,
                    request_digest=sha256(f"{revision}|{row.active_version_id}".encode()).hexdigest())
                if version.id != version_id:
                    raise RetirementOperationConflict("private restage version changed")
                repository.accept_index_job(actor=actor, resource_id=row.id, version_id=version.id)
                reservation.state = "attached"
                staged = True
        committed = staged
        if not committed:
            recover_private_upload(factory, original_store=originals, root=str(originals.root), version_id=version_id)
        return committed
    except BaseException:
        if reserved and not committed:
            try:
                recover_private_upload(factory, original_store=originals, root=str(originals.root), version_id=version_id)
            except Exception:
                pass  # Durable reservation remains for recovery or retirement.
        raise
