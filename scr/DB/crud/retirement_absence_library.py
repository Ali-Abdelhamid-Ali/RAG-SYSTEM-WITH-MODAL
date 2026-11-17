"""Library-owned resources and private upload reservation absence proof."""
from sqlalchemy import or_
from scr.DB.crud.retirement_absence_query import require_empty
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource


class LibraryAbsence:
    def require_absent(self, session, binding, *, tenant_scope, category):
        owner, site, epoch = binding.owner_user_id, binding.site, binding.identity_epoch
        if category == 'resources':
            return self._resources(session, owner, epoch)
        if category == 'uploads':
            return self._uploads(session, owner, site, epoch)
        raise ValueError('invalid absence proof category')

    def _resources(self, session, owner, epoch):
        model = RagLibraryResource
        require_empty(session, [model.owner_user_id, model.owner_identity_epoch],
            (model.owner_user_id == owner) & (model.scope == 'private')
            & or_(model.owner_identity_epoch.is_(None), model.owner_identity_epoch == epoch),
            lambda row: row[0] == owner and row[1] in (None, epoch))

    def _uploads(self, session, owner, site, epoch):
        model = PrivateUploadReservation
        require_empty(session, [model.owner_user_id, model.site, model.identity_epoch],
            (model.owner_user_id == owner) & (model.site == site) & (model.identity_epoch == epoch),
            lambda row: row == (owner, site, epoch))
