"""Browser credential removal under the configured tenant policy."""
from scr.stores.access.retirement_tenant import remove_retirement_browser_auth


class BrowserSQL:
    def remove(self, session, binding, *, tenant_scope):
        return remove_retirement_browser_auth(session, binding, tenant_scope)
