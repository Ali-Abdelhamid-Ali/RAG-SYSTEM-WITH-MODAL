from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import stat
from urllib.parse import urlsplit

PREFIX=re.compile(r'/[a-z0-9][a-z0-9-]{0,47}\Z')
def _origin(value):
    if type(value) is not str or value!=value.strip() or any(ord(c)<33 for c in value):raise ValueError('browser_https_origin_required')
    try:u=urlsplit(value);port=u.port
    except ValueError:raise ValueError('browser_https_origin_required') from None
    if u.scheme!='https' or not u.hostname or u.username or u.password or u.path or u.query or u.fragment or u.netloc!=u.netloc.lower():raise ValueError('browser_https_origin_required')
    return value

def private_bytes(path,maximum=4096):
    p=Path(path)
    if not p.is_absolute() or any(part.is_symlink() for part in [p,*p.parents]):raise ValueError('browser_private_file_invalid')
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_size>maximum:raise ValueError('browser_private_file_invalid')
        with os.fdopen(fd,'rb',closefd=False) as f:raw=f.read(maximum+1)
        if not raw or len(raw)>maximum:raise ValueError('browser_private_file_invalid')
        return raw
    finally:os.close(fd)

@dataclass(frozen=True)
class BrowserAuthSettings:
    public_origin: str
    provider_origin: str
    provider_issuer: str
    internal_authority: str
    client_id: str
    client_secret_file: str=field(repr=False)
    seal_key_file: str=field(repr=False)
    site: str
    context_url: str
    prefix: str='/assistant-api'
    provider_ca_file: str | None=None
    request_timeout: float=5.0
    enabled: bool=False
    def __post_init__(self):
        if type(self.enabled) is not bool:raise ValueError('browser_enabled_boolean_required')
        for value in (self.public_origin,self.provider_origin,self.provider_issuer):_origin(value)
        if self.public_origin!=self.provider_origin or self.provider_issuer!=self.provider_origin:raise ValueError('browser_provider_tenant_mismatch')
        if not PREFIX.fullmatch(self.prefix):raise ValueError('browser_prefix_invalid')
        if any(type(s) is not str or not 0<len(s)<=255 or s!=s.strip() or any(ord(c)<33 or ord(c)>126 for c in s) for s in (self.internal_authority,self.client_id,self.site)):raise ValueError('browser_identity_configuration_invalid')
        if not re.fullmatch(r'[a-z0-9.-]+(?::[0-9]{1,5})?',self.internal_authority):raise ValueError('browser_authority_invalid')
        parsed=urlsplit(self.context_url)
        if self.context_url!=self.provider_origin+'/api/method/raven_chat_bridge.api.native_browser_context':raise ValueError('browser_context_route_invalid')
        if self.site!=urlsplit(self.provider_origin).hostname:raise ValueError('browser_provider_site_mismatch')
        if isinstance(self.request_timeout,bool) or not isinstance(self.request_timeout,(float,int)) or not .1<=self.request_timeout<=15:raise ValueError('browser_timeout_invalid')
    @property
    def redirect_uri(self):return self.public_origin+self.prefix+'/auth/callback'
    @property
    def scope_hash(self):
        return hashlib.sha256(json.dumps({'public_origin':self.public_origin,'issuer':self.provider_issuer,'client_id':self.client_id,'redirect_uri':self.redirect_uri,'site':self.site,'context_url':self.context_url},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def tls_context(self):
        context=ssl.create_default_context(cafile=self.provider_ca_file);context.minimum_version=ssl.TLSVersion.TLSv1_2;return context
    @classmethod
    def from_environment(cls,environment=None):
        env=os.environ if environment is None else environment
        flag=env.get('RAVEN_BROWSER_AUTH_ENABLED','false')
        if flag not in ('true','false'):raise ValueError('browser_enabled_boolean_required')
        if flag=='false':return None
        return cls(public_origin=env.get('RAVEN_BROWSER_PUBLIC_ORIGIN',''),provider_origin=env.get('RAVEN_BROWSER_PROVIDER_ORIGIN',''),provider_issuer=env.get('RAVEN_BROWSER_PROVIDER_ISSUER',''),internal_authority=env.get('RAVEN_BROWSER_INTERNAL_AUTHORITY',''),client_id=env.get('RAVEN_BROWSER_CLIENT_ID',''),client_secret_file=env.get('RAVEN_BROWSER_CLIENT_SECRET_FILE',''),seal_key_file=env.get('RAVEN_BROWSER_SEAL_KEY_FILE',''),site=env.get('RAVEN_CHAT_SITE',''),context_url=env.get('RAVEN_BROWSER_CONTEXT_URL',''),prefix=env.get('RAVEN_BROWSER_PREFIX','/assistant-api'),provider_ca_file=env.get('RAVEN_BROWSER_PROVIDER_CA_FILE') or None,enabled=True)
