"""Remove nominal browser credentials only under a trusted site/issuer binding."""
from urllib.parse import urlsplit
from sqlalchemy import delete, select
from scr.DB.models.browser_session import BrowserAuthAccess, BrowserAuthFamily, BrowserAuthIdentity, BrowserAuthRefresh


def remove_nominal_browser_auth(session, *, owner, site, configured_site, issuer):
    """Caller proves configured issuer belongs to site and holds the account fence.

    Browser rows predate epochs and have no site column. Never infer issuer from
    an email address; preserve other issuers and byte-distinct owner identities.
    """
    if (not all(isinstance(v, str) and v and v == v.strip() for v in (owner, site, configured_site, issuer))
            or site != configured_site):
        raise ValueError('browser retirement issuer binding unavailable')
    try:
        origin = urlsplit(issuer)
        if (origin.scheme != 'https' or origin.hostname != site or origin.username or origin.password
                or origin.path or origin.query or origin.fragment or origin.netloc != origin.netloc.lower()):
            raise ValueError
        origin.port  # Reject malformed ports without accepting a partial parse.
    except ValueError:
        raise ValueError('browser retirement issuer binding unavailable') from None
    families = list(session.scalars(select(BrowserAuthFamily).where(
        BrowserAuthFamily.owner_user_id == owner, BrowserAuthFamily.issuer == issuer).with_for_update()))
    identities = list(session.scalars(select(BrowserAuthIdentity).where(
        BrowserAuthIdentity.owner_user_id == owner, BrowserAuthIdentity.issuer == issuer).with_for_update()))
    family_ids = [row.id for row in families if row.owner_user_id == owner and row.issuer == issuer]
    identity_ids = [row.identity_hash for row in identities if row.owner_user_id == owner and row.issuer == issuer]
    counts = {'browser_access': 0, 'browser_refresh': 0, 'browser_families': 0, 'browser_identities': 0}
    if family_ids:
        counts['browser_access'] = session.execute(delete(BrowserAuthAccess).where(BrowserAuthAccess.family_id.in_(family_ids))).rowcount
        counts['browser_refresh'] = session.execute(delete(BrowserAuthRefresh).where(BrowserAuthRefresh.family_id.in_(family_ids))).rowcount
        counts['browser_families'] = session.execute(delete(BrowserAuthFamily).where(BrowserAuthFamily.id.in_(family_ids))).rowcount
    if identity_ids:
        counts['browser_identities'] = session.execute(delete(BrowserAuthIdentity).where(BrowserAuthIdentity.identity_hash.in_(identity_ids))).rowcount
    return counts
