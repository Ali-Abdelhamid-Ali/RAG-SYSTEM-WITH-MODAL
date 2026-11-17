"""Run library reconciliation after locking and validating the subject fence."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.stores.access.retirement_cleanup_admission import eligible_cleanup_jobs as _eligible_jobs


def reconcile_retirement_resources(session_factory, *, reference, limit, library_data):
    require_library_data(library_data)
    with session_factory.begin() as session:
        _eligible_jobs(session, reference, limit, library_data)
        operation = session.get(IdentityRetirementOperation, reference)
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        return library_data.reconcile(session, binding, limit=limit)
