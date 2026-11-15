"""Library-owned preflight and SQL cleanup for a proven subject epoch."""
from sqlalchemy import delete, select
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_exact_rows import exact_owned_rows
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_library_relations import require_consistent_library_children


class LibrarySQL:
    def lock_uploads(self, session, binding):
        rows = exact_owned_rows(session, PrivateUploadReservation, owner=binding.owner_user_id,
                                site=binding.site, epoch=binding.identity_epoch)
        return tuple(row.version_id for row in rows)

    def preflight_resources(self, session, binding, *, root_hash):
        if advance_retirement_library(session, reference=binding.reference) != 'library_jobs_completed':
            raise RetirementOperationConflict('library cleanup incomplete')
        rows = exact_owned_rows(session, RagLibraryResource, owner=binding.owner_user_id, site=binding.site,
            epoch=binding.identity_epoch, epoch_field='owner_identity_epoch', site_field=None,
            predicates=(RagLibraryResource.scope == 'private',))
        ids = tuple(row.id for row in rows if row.scope == 'private')
        versions = list(session.scalars(select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id.in_(ids)).with_for_update()))
        require_consistent_library_children(session, ids)
        for version in versions:
            receipt = session.get(RetirementSemanticReceipt, (binding.reference, version), with_for_update=True)
            if receipt is None or receipt.root_fingerprint != root_hash:
                raise RetirementOperationConflict('semantic cleanup incomplete')
        return ids

    def remove_resources(self, session, ids):
        return session.execute(delete(RagLibraryResource).where(RagLibraryResource.id.in_(ids))).rowcount

    def remove_uploads(self, session, ids):
        return session.execute(delete(PrivateUploadReservation).where(PrivateUploadReservation.version_id.in_(ids))).rowcount
