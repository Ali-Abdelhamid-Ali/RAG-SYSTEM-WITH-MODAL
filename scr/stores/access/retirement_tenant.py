"""Trusted deployment scope for historical rows that predate site/epoch columns."""
from dataclasses import dataclass
from urllib.parse import urlsplit
from sqlalchemy import select
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.stores.access.retirement_browser_sql import remove_nominal_browser_auth
from scr.stores.access.retirement_completion_contract import _site
from scr.stores.access.retirement_operation import RetirementOperationConflict


@dataclass(frozen=True, slots=True)
class RetirementTenantScope:
    site: str
    browser_issuer: str | None = None

    def __post_init__(self):
        _site(self.site)
        if self.browser_issuer is not None:
            value = self.browser_issuer
            if not isinstance(value, str) or value != value.strip():
                raise ValueError('retirement browser issuer is invalid')
            parsed = urlsplit(value)
            if (parsed.scheme != 'https'
                    or parsed.hostname != self.site or parsed.path or parsed.query or parsed.fragment
                    or parsed.username or parsed.password or parsed.netloc != parsed.netloc.lower()):
                raise ValueError('retirement browser issuer does not match the configured tenant')
            parsed.port

    @classmethod
    def from_environment(cls, environ):
        site = environ.get('RAVEN_CHAT_SITE')
        issuer = environ.get('RAVEN_BROWSER_PROVIDER_ISSUER') or None
        if not site:
            if issuer:
                raise ValueError('retirement browser issuer requires a configured site')
            return None
        return cls(site=site, browser_issuer=issuer)


def tenant_from_app_state(state, site):
    browser = getattr(state, 'browser_auth_settings', None)
    if browser is not None and browser.site != site:
        raise ValueError('retirement browser tenant conflicts with the configured site')
    return RetirementTenantScope(site=site, browser_issuer=browser.provider_issuer if browser is not None else None)


def remove_retirement_browser_auth(session, operation, tenant_scope):
    """Absence needs no guessed issuer; existing credentials require its authority."""
    owner = operation.owner_user_id
    if tenant_scope is not None:
        if not isinstance(tenant_scope, RetirementTenantScope) or tenant_scope.site != operation.site:
            raise RetirementOperationConflict('retirement tenant binding conflicts')
        if tenant_scope.browser_issuer is not None:
            return remove_nominal_browser_auth(session, owner=owner, site=operation.site,
                configured_site=tenant_scope.site, issuer=tenant_scope.browser_issuer)
    for model in (BrowserAuthFamily, BrowserAuthIdentity):
        candidates = session.scalars(select(model).where(model.owner_user_id == owner).with_for_update())
        if any(row.owner_user_id == owner for row in candidates):
            raise RetirementOperationConflict('browser cleanup requires the configured issuer')
    return dict(browser_access=0, browser_refresh=0, browser_families=0, browser_identities=0)
