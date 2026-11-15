"""Fresh account verification under the retirement subject lock."""
from scr.controllers.basecontroller import DependencyUnavailable
from scr.stores.access.retirement_operation import require_identity_writable
from scr.stores.library.contracts import LibraryAccessDenied


def require_fresh_private_identity(session, *, site, owner_user_id, identity_epoch, resolver):
    """Lock the subject and compare the actor epoch with an uncached authority."""
    require_identity_writable(session, site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
    if not callable(resolver):
        raise DependencyUnavailable("current account identity is unavailable")
    try:
        current_epoch = resolver(owner_user_id)
    except Exception as error:
        raise DependencyUnavailable("current account identity is unavailable") from error
    if current_epoch != identity_epoch:
        raise LibraryAccessDenied("private account identity changed")
