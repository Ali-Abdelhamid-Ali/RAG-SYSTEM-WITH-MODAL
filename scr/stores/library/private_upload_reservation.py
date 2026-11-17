"""Durable reservations and writer/recovery fencing for private file bytes."""
from contextlib import contextmanager
import re
from uuid import UUID
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryVersion
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject, require_identity_writable
from scr.stores.library.contracts import validate_relative_original_path
from scr.stores.library.semantic_scope_lock import semantic_version_lock
from scr.stores.library.private_upload_recovery import remove_reserved_private_files
from scr.stores.library.private_upload_identity import require_fresh_private_identity

_EPOCH = re.compile(r"\A[0-9a-f]{64}\Z")


def reserve_private_upload(session, *, site: str, owner_user_id: str, identity_epoch: str,
                           resource_id: UUID, version_id: UUID, relative_path: str):
    """Record a planned path under the same subject lock as retirement start."""
    if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
        raise ValueError("private upload identity epoch is required")
    if not isinstance(resource_id, UUID) or not isinstance(version_id, UUID):
        raise ValueError("private upload identifiers are invalid")
    path = validate_relative_original_path(relative_path)
    if not path.startswith(f"private/{resource_id}/{version_id}/"):
        raise ValueError("private upload path does not match its reservation")
    require_identity_writable(session, site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
    row = session.get(PrivateUploadReservation, version_id, with_for_update=True)
    if row is not None:
        if (row.site, row.owner_user_id, row.identity_epoch, row.resource_id, row.relative_path) != (
            site, owner_user_id, identity_epoch, resource_id, path
        ) or row.state != "writing":
            raise RetirementOperationConflict("private upload reservation conflicts")
        return row
    row = PrivateUploadReservation(site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch,
        resource_id=resource_id, version_id=version_id, relative_path=path, state="writing")
    session.add(row)
    session.flush()
    return row


@contextmanager
def private_upload_writer(session_factory, *, root: str, site: str, owner_user_id: str,
                          identity_epoch: str, version_id: UUID, identity_resolver):
    """Hold filesystem then subject locks through the bounded write and DB stage."""
    with semantic_version_lock(root, version_id):
        with session_factory() as session:
            with session.begin():
                require_fresh_private_identity(session, site=site, owner_user_id=owner_user_id,
                                               identity_epoch=identity_epoch, resolver=identity_resolver)
                row = session.get(PrivateUploadReservation, version_id, with_for_update=True)
                if (row is None or row.state != "writing" or row.site != site or row.owner_user_id != owner_user_id
                        or row.identity_epoch != identity_epoch):
                    raise RetirementOperationConflict("private upload reservation is unavailable")
                yield session, row


def recover_private_upload(session_factory, *, original_store, root: str, version_id: UUID, reference: str | None = None) -> None:
    """Resolve a crashed writer while holding its flock and the active subject lock."""
    with semantic_version_lock(root, version_id):
        with session_factory() as session:
            with session.begin():
                row = session.get(PrivateUploadReservation, version_id)
                if row is None:
                    raise RetirementOperationConflict("private upload reservation is unavailable")
                subject = lock_retirement_subject(session, site=row.site, owner_user_id=row.owner_user_id)
                if reference is None:
                    if subject.active_reference is not None:
                        raise RetirementOperationConflict("retirement must own upload recovery")
                else:
                    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
                    if (operation is None or subject.active_reference != reference or operation.site != row.site
                        or operation.owner_user_id != row.owner_user_id or operation.identity_epoch != row.identity_epoch):
                        raise RetirementOperationConflict("private upload recovery identity conflicts")
                row = session.get(PrivateUploadReservation, version_id, with_for_update=True)
                if row.state in {"attached", "cleaned"}:
                    return
                if row.state != "writing":
                    raise RetirementOperationConflict("private upload reservation state is invalid")
                version = session.get(RagLibraryVersion, version_id, with_for_update=True)
                if version is not None:
                    if version.resource_id != row.resource_id or version.original_relative_path != row.relative_path:
                        raise RetirementOperationConflict("private upload version binding conflicts")
                    row.state = "attached"
                    return
                other = session.scalar(select(RagLibraryVersion.id).where(
                    RagLibraryVersion.original_relative_path == row.relative_path
                ).limit(1))
                if other is not None:
                    raise RetirementOperationConflict("private upload path is still referenced")
                if str(original_store.root) != str(root):
                    raise RetirementOperationConflict("private upload recovery root conflicts")
                remove_reserved_private_files(root=root, relative_path=row.relative_path,
                    resource_id=row.resource_id, version_id=row.version_id)
                row.state = "cleaned"
