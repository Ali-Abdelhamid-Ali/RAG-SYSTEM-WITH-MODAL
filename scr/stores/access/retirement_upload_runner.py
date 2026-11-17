"""Resume cleanup of private file reservations before staging library jobs."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.shared.retirement_contract import RetirementOperationConflict


def run_retirement_upload_recovery(session_factory, *, reference: str, original_store, library_data) -> int:
    require_library_data(library_data)
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {'accepted', 'cleaning'}:
            raise RetirementOperationConflict('retirement operation is unavailable')
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        ids = library_data.writing_upload_ids(session, binding)
    for version_id in ids:
        library_data.recover_upload(session_factory, store=original_store, reference=reference, version_id=version_id)
    return len(ids)
