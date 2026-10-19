"""Short SQLAlchemy transactions; MariaDB row locks are the multiworker fence.

Never call providers inside these transactions. A claimed OAuth transaction is
committed before exchanging its code. Rotation serializes on the family first;
reuse revocation is committed even though the HTTP request is subsequently denied.
"""
import base64
import hashlib
import hmac
import json
import re
import os
import secrets
import time
from uuid import uuid4
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from scr.DB.models.browser_session import (
    BrowserAuthAccess as Access, BrowserAuthFamily as Family,
    BrowserAuthGate as Gate, BrowserAuthIdentity as Identity,
    BrowserAuthRefresh as Refresh, BrowserAuthTransaction as Transaction,
)
from .contracts import (
    ACCESS_SECONDS, FAMILY_SECONDS, TRANSACTION_SECONDS, AccessGrant,
    BrowserDenied, BrowserFamily, BrowserIdentity, BrowserRateLimited, RotationGrant, OAuthTransactionClaim, navigation_thread,
)

def _token(kind): return kind + '_' + secrets.token_urlsafe(32)
def _hash(kind, value):
    if type(value) is not str or len(value) != len(kind) + 44 or not value.startswith(kind + '_'):
        raise BrowserDenied('credential_invalid')
    tail=value[len(kind)+1:]
    if any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for c in tail):
        raise BrowserDenied('credential_invalid')
    return hashlib.sha256((kind+':'+value).encode()).hexdigest()
def _binding(*values): return hashlib.sha256('\0'.join(values).encode()).hexdigest()
def _identity(value):
    if not isinstance(value, BrowserIdentity) or any(type(s) is not str or not 0<len(s)<=255 or s!=s.strip() or any(ord(c)<32 or ord(c)==127 for c in s) for s in (value.issuer,value.subject,value.owner_user_id)):
        raise BrowserDenied('identity_invalid')
    return value

class BrowserSessionRepository:
    def __init__(self, session_factory, *, seal_key: bytes, scope_hash: str, clock=time.time):
        if type(seal_key) is not bytes or len(seal_key)!=32 or len(scope_hash)!=64:
            raise ValueError('browser_session_configuration_invalid')
        self.sessions=session_factory; self._seal=AESGCM(seal_key); self._key=seal_key; self.scope_hash=scope_hash; self.clock=clock
    def __repr__(self): return 'BrowserSessionRepository(<redacted>)'
    def _now(self): return int(self.clock())
    def _family(self,row):
        if row is None or row.revoked or row.expires<=self._now() or row.scope_hash!=self.scope_hash:
            raise BrowserDenied('family_unavailable')
        return BrowserFamily(row.id,BrowserIdentity(row.issuer,row.subject,row.owner_user_id),row.expires)
    def _csrf(self,family_id):
        return base64.urlsafe_b64encode(hmac.new(self._key,('csrf:'+family_id+':'+self.scope_hash).encode(),hashlib.sha256).digest()).rstrip(b'=').decode()
    def csrf(self,family): return self._csrf(family.id)
    def validate_csrf(self,family,value):
        if type(value) is not str or len(value)!=43 or not hmac.compare_digest(self._csrf(family.id),value):
            raise BrowserDenied('csrf_denied')
    def new_transaction(self,thread_channel=None):
        thread_channel=navigation_thread(thread_channel)
        now=self._now();state=_token('state');key=_hash('state',state);verifier=secrets.token_urlsafe(32);nonce=os.urandom(12)
        payload=json.dumps({'schema_version':1,'verifier':verifier,'thread_channel':thread_channel},separators=(',',':'),ensure_ascii=False).encode('utf-8')
        sealed=nonce+self._seal.encrypt(nonce,payload,(key+self.scope_hash).encode())
        with self.sessions.begin() as s:
            gate=s.scalar(select(Gate).where(Gate.id=='login-start').with_for_update())
            if gate is None:raise RuntimeError('browser_session_migration_required')
            if gate.window_start+60<=now:gate.window_start=now;gate.count=0
            if gate.count>=10:raise BrowserRateLimited('login_rate_limited')
            gate.count+=1
            s.execute(delete(Transaction).where(Transaction.expires<=now))
            s.execute(delete(Access).where(Access.expires<=now))
            s.execute(delete(Family).where(Family.expires<=now))
            s.add(Transaction(state_hash=key,sealed_verifier=sealed,scope_hash=self.scope_hash,created=now,expires=now+TRANSACTION_SECONDS,status='pending'))
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        return state,challenge
    def claim_transaction(self,state,cookie):
        return self.claim_transaction_details(state,cookie).verifier
    def claim_transaction_details(self,state,cookie):
        if type(cookie) is not str or type(state) is not str or not hmac.compare_digest(state,cookie):raise BrowserDenied('state_cookie_mismatch')
        key=_hash('state',state)
        with self.sessions.begin() as s:
            row=s.scalar(select(Transaction).where(Transaction.state_hash==key).with_for_update())
            if row is None or row.status!='pending' or row.expires<=self._now() or row.scope_hash!=self.scope_hash:raise BrowserDenied('transaction_unavailable')
            row.status='claimed';blob=row.sealed_verifier
        try:
            raw=self._seal.decrypt(blob[:12],blob[12:],(key+self.scope_hash).encode()).decode('utf-8')
            # Pending transactions from the preceding deployment expire in five
            # minutes; their legacy payload contains only the verifier.
            if re.fullmatch(r'[A-Za-z0-9_-]{43}',raw):return OAuthTransactionClaim(raw)
            value=json.loads(raw)
            if type(value) is not dict or set(value)!={'schema_version','verifier','thread_channel'} or type(value['schema_version']) is not int or value['schema_version']!=1 or type(value['verifier']) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}',value['verifier']):raise ValueError('claim_invalid')
            return OAuthTransactionClaim(value['verifier'],navigation_thread(value['thread_channel']))
        except Exception:raise BrowserDenied('transaction_unavailable') from None
    def finish_transaction(self,state,success):
        with self.sessions.begin() as s:
            row=s.scalar(select(Transaction).where(Transaction.state_hash==_hash('state',state)).with_for_update())
            if row is None or row.status!='claimed' or row.scope_hash!=self.scope_hash:raise BrowserDenied('transaction_unavailable')
            row.status='completed' if success else 'rejected';row.sealed_verifier=b''
    def create_family(self,identity):
        identity=_identity(identity);now=self._now();refresh=_token('refresh');fid=uuid4().hex
        ident=_binding(identity.issuer,identity.subject);owner=_binding(identity.issuer,identity.owner_user_id)
        try:
            with self.sessions.begin() as s:
                row=s.scalar(select(Identity).where(Identity.identity_hash==ident).with_for_update())
                other=s.scalar(select(Identity).where(Identity.owner_binding_hash==owner).with_for_update())
                if row is not None and (row.issuer,row.subject,row.owner_user_id)!=(identity.issuer,identity.subject,identity.owner_user_id):raise BrowserDenied('identity_binding_conflict')
                if other is not None and other.identity_hash!=ident:raise BrowserDenied('identity_binding_conflict')
                if row is None:s.add(Identity(identity_hash=ident,owner_binding_hash=owner,issuer=identity.issuer,subject=identity.subject,owner_user_id=identity.owner_user_id))
                s.add(Family(id=fid,issuer=identity.issuer,subject=identity.subject,owner_user_id=identity.owner_user_id,scope_hash=self.scope_hash,created=now,expires=now+FAMILY_SECONDS,revoked=False));s.flush()
                s.add(Refresh(token_hash=_hash('refresh',refresh),family_id=fid,status='current'))
        except IntegrityError:raise BrowserDenied('identity_binding_conflict') from None
        return refresh
    def _refresh_locked(self,s,refresh,*,allow_rotated=False,allow_revoked=False):
        key=_hash('refresh',refresh)
        # Find the immutable FK, then lock the family before locking the token.
        fid=s.scalar(select(Refresh.family_id).where(Refresh.token_hash==key))
        row=s.scalar(select(Family).where(Family.id==fid).with_for_update()) if fid else None
        token=s.scalar(select(Refresh).where(Refresh.token_hash==key).with_for_update()) if row else None
        if token is None:raise BrowserDenied('refresh_unavailable')
        if token.status!='current' and not allow_rotated:
            row.revoked=True
            return row,None
        if allow_revoked:
            if row.scope_hash!=self.scope_hash:raise BrowserDenied('family_unavailable')
            return row,token
        self._family(row)
        return row,token
    def refresh_identity(self,refresh):
        with self.sessions.begin() as s:
            row,token=self._refresh_locked(s,refresh)
            family=self._family(row) if token else None
        if family is None:raise BrowserDenied('refresh_reused')
        return family
    def family_for_logout(self,refresh):
        with self.sessions.begin() as s:
            row,_=self._refresh_locked(s,refresh,allow_rotated=True,allow_revoked=True)
            return BrowserFamily(row.id,BrowserIdentity(row.issuer,row.subject,row.owner_user_id),row.expires)
    def mint_access(self,refresh):
        denied=False;grant=None
        with self.sessions.begin() as s:
            row,token=self._refresh_locked(s,refresh)
            if token is None:denied=True
            else:
                family=self._family(row);access=_token('access');now=self._now();expires=min(row.expires,now+ACCESS_SECONDS)
                s.add(Access(token_hash=_hash('access',access),family_id=row.id,expires=expires))
                grant=AccessGrant(access,expires-now,family)
        if denied:raise BrowserDenied('refresh_reused')
        return grant
    def rotate(self,refresh):
        denied=False;grant=None
        with self.sessions.begin() as s:
            row,old=self._refresh_locked(s,refresh)
            if old is None:denied=True
            else:
                family=self._family(row);old.status='rotated';new=_token('refresh');access=_token('access');now=self._now();expires=min(row.expires,now+ACCESS_SECONDS)
                s.add(Refresh(token_hash=_hash('refresh',new),family_id=row.id,status='current'))
                s.add(Access(token_hash=_hash('access',access),family_id=row.id,expires=expires))
                grant=RotationGrant(new,AccessGrant(access,expires-now,family))
        if denied:raise BrowserDenied('refresh_reused')
        return grant
    def access_identity(self,access):
        with self.sessions() as s:
            token=s.get(Access,_hash('access',access))
            if token is None or token.expires<=self._now():raise BrowserDenied('access_unavailable')
            return self._family(s.get(Family,token.family_id))
    def revoke_family(self,family_id):
        with self.sessions.begin() as s:
            row=s.scalar(select(Family).where(Family.id==family_id).with_for_update())
            if row is not None and row.scope_hash==self.scope_hash:row.revoked=True
