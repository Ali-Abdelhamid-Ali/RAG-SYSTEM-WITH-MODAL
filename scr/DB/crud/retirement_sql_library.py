"""Library-owned preflight and SQL cleanup for a proven subject epoch."""
from sqlalchemy import delete, select
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.shared.retirement_library_contract import LibraryResourceProof
from scr.DB.identity_rows import exact_owned_rows
from scr.stores.library.retirement_relations import require_consistent_library_children


class LibrarySQL:
    def lock_uploads(self, session, binding):
        rows = exact_owned_rows(session, PrivateUploadReservation, owner=binding.owner_user_id,
                                site=binding.site, epoch=binding.identity_epoch)
        return tuple(row.version_id for row in rows)

    def preflight_resources(self, session, binding):
        rows = exact_owned_rows(session, RagLibraryResource, owner=binding.owner_user_id, site=binding.site,
            epoch=binding.identity_epoch, epoch_field='owner_identity_epoch', site_field=None,
            predicates=(RagLibraryResource.scope == 'private',))
        ids = tuple(row.id for row in rows if row.scope == 'private')
        versions = list(session.scalars(select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id.in_(ids)).with_for_update()))
        require_consistent_library_children(session, ids)
        return LibraryResourceProof(ids, tuple(versions))

    def remove_resources(self, session, ids):
        return session.execute(delete(RagLibraryResource).where(RagLibraryResource.id.in_(ids))).rowcount

    def remove_uploads(self, session, ids):
        return session.execute(delete(PrivateUploadReservation).where(PrivateUploadReservation.version_id.in_(ids))).rowcount
