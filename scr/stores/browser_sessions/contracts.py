from dataclasses import dataclass

ACCESS_SECONDS = 120
FAMILY_SECONDS = 900
TRANSACTION_SECONDS = 300
class BrowserDenied(PermissionError):
    """Closed authorization failure: no credential value in the exception."""
class BrowserRateLimited(RuntimeError):
    pass
@dataclass(frozen=True)
class BrowserIdentity:
    issuer: str
    subject: str
    owner_user_id: str
@dataclass(frozen=True)
class BrowserFamily:
    id: str
    identity: BrowserIdentity
    expires: int
@dataclass(frozen=True, repr=False)
class AccessGrant:
    access_token: str
    expires_in: int
    family: BrowserFamily
@dataclass(frozen=True, repr=False)
class RotationGrant:
    refresh_token: str
    access: AccessGrant

# Navigation intent is not an authorization claim. The callback checks a fresh
# signed native context before using it; no arbitrary URL is accepted.
def navigation_thread(value):
    if value is None:return None
    if type(value) is not str or not 0<len(value)<=255 or len(value.encode('utf-8'))>512 or value!=value.strip() or any(ord(c)<32 or ord(c)==127 for c in value) or any(c in value for c in '/?#\\'):
        raise BrowserDenied('navigation_intent_invalid')
    return value

@dataclass(frozen=True,repr=False)
class OAuthTransactionClaim:
    verifier: str
    thread_channel: str | None=None
