"""Library-owned transactional reads and mutations for account retirement."""
from sqlalchemy import select
from scr.stores.library import retirement_semantic_data as semantic, retirement_upload_data as upload
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.core import LibraryRepository
from scr.stores.library.identity_binding import bind_unbound_private_resources
from scr.stores.library.retirement_tombstone import is_cleaned_version
from scr.stores.library.retirement_reconcile import reconcile_resources
from scr.stores.library.retirement_trace_data import trace_inventory_rows
from scr.stores.library.retirement_cleanup_data import eligible_jobs, run_cleanup_jobs


class LibraryLifecycleData:
    trace_inventory_rows = staticmethod(trace_inventory_rows)
    eligible_jobs = staticmethod(eligible_jobs)
    run_cleanup_jobs = staticmethod(run_cleanup_jobs)
    writing_upload_ids = staticmethod(upload.writing_upload_ids)
    uploads_settled = staticmethod(upload.uploads_settled)
    recover_upload = staticmethod(upload.recover_upload)
    semantic_version_ids = staticmethod(semantic.version_ids)
    semantic_receipt_groups = staticmethod(semantic.receipt_version_groups)
    semantic_checked_digest = staticmethod(semantic.checked_digest)
    semantic_scope_lock = staticmethod(semantic.scope_lock)
    semantic_remove_scope = staticmethod(semantic.remove_scope)

    def has_unbound(self, session, binding):
        return session.scalar(select(RagLibraryResource.id).where(
            RagLibraryResource.scope == 'private', RagLibraryResource.owner_user_id == binding.owner_user_id,
            RagLibraryResource.owner_identity_epoch.is_(None)).limit(1).with_for_update()) is not None

    def bind_unbound(self, session, binding):
        return bind_unbound_private_resources(session, owner_user_id=binding.owner_user_id,
                                             identity_epoch=binding.identity_epoch)

    def stage(self, session, binding):
        resources = list(session.scalars(select(RagLibraryResource).where(
            RagLibraryResource.scope == 'private', RagLibraryResource.owner_user_id == binding.owner_user_id,
            RagLibraryResource.owner_identity_epoch == binding.identity_epoch,
        ).order_by(RagLibraryResource.id).with_for_update()))
        repository = LibraryRepository(session)
        total = 0
        for resource in resources:
            if resource.owner_identity_epoch != binding.identity_epoch or resource.publication_state == 'deleted':
                continue
            actor = LibraryActor(owner_user_id=binding.owner_user_id, roles=frozenset(),
                allowed_course_refs=frozenset({resource.course_ref}), identity_epoch=binding.identity_epoch)
            if resource.publication_state == 'deletion_pending':
                jobs = repository.resume_private_resource_deletion(actor=actor, resource_id=resource.id)
            else:
                jobs = repository.request_resource_deletion(actor=actor, resource_id=resource.id)
            total += len(jobs)
        return total

    def is_complete(self, session, binding):
        resources = list(session.scalars(select(RagLibraryResource).where(
            RagLibraryResource.scope == 'private', RagLibraryResource.owner_user_id == binding.owner_user_id,
            RagLibraryResource.owner_identity_epoch == binding.identity_epoch,
        ).order_by(RagLibraryResource.id).with_for_update()))
        for resource in resources:
            versions = list(session.scalars(select(RagLibraryVersion).where(
                RagLibraryVersion.resource_id == resource.id).with_for_update()))
            if resource.publication_state != 'deleted' or resource.active_version_id is not None:
                return False
            if session.scalar(select(RagLibrarySearchLease.id).where(
                    RagLibrarySearchLease.resource_id == resource.id).limit(1)) is not None:
                return False
            if session.scalar(select(RagLibraryJob.id).where(
                RagLibraryJob.resource_id == resource.id, RagLibraryJob.kind.in_(('index', 'reindex')),
                RagLibraryJob.state.in_(('pending', 'processing'))).with_for_update().limit(1)) is not None:
                return False
            for version in versions:
                if not is_cleaned_version(version):
                    return False
                jobs = list(session.scalars(select(RagLibraryJob).where(
                    RagLibraryJob.resource_id == resource.id, RagLibraryJob.version_id == version.id,
                    RagLibraryJob.kind == 'cleanup').with_for_update()))
                if not jobs or any(job.state != 'completed' for job in jobs):
                    return False
        return True

    def reconcile(self, session, binding, *, limit):
        return reconcile_resources(session, binding=binding, limit=limit)
