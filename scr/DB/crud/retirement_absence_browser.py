"""Browser-auth absence proof with the existing configured-tenant contract."""
from scr.DB.crud.retirement_absence_query import require_empty
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_tenant import RetirementTenantScope


class BrowserAbsence:
    def require_absent(self, session, binding, *, tenant_scope, category):
        if category != 'browser': raise ValueError('invalid absence proof category')
        if tenant_scope is not None and (not isinstance(tenant_scope, RetirementTenantScope)
                                          or tenant_scope.site != binding.site):
            raise RetirementOperationConflict('retirement tenant binding conflicts')
        issuer = tenant_scope.browser_issuer if tenant_scope is not None else None
        owner = binding.owner_user_id
        for model in (BrowserAuthFamily, BrowserAuthIdentity):
            require_empty(session, [model.owner_user_id, model.issuer], model.owner_user_id == owner,
                          lambda row: row[0] == owner and (issuer is None or row[1] == issuer))
