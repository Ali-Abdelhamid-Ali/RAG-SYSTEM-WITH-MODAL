"""Native half of Full PKCE handoff; no API tokens, content or signing keys in UI."""
import hashlib
import secrets

import frappe
from werkzeug.wrappers import Response
from pydantic import ValidationError

from . import full_sessions as sessions, full_control, storage
from .v21_models import BrowserAuthAuthority


def issue(*, transaction_id, pkce_challenge, state_digest, nonce_digest, renew=False, family_id=None):
    try:
        doc, authority = sessions.current(create=not renew)
        if renew and family_id != doc.family_id:
            sessions.deny()
        code = secrets.token_urlsafe(32)
        now = storage.now_ms()
        payload = BrowserAuthAuthority(contract='assistant-v2.1', profile='full-r1',
            domain='browser.renew' if renew else 'browser.bootstrap', owner=authority.owner,
            session_epoch=authority.session_epoch, transaction_id=transaction_id, family_id=doc.family_id,
            code_digest=hashlib.sha256(code.encode('ascii')).hexdigest(), pkce_challenge=pkce_challenge,
            nonce_digest=nonce_digest, state_digest=state_digest, audience='assistant-api',
            origin_site=authority.owner.site, single_use=True, issued_at_ms=now, expires_at_ms=min(now + 60_000, authority.expires_at_ms, doc.expires_at_ms))
        name = storage.identity('full-auth-grant', payload.owner.site, payload.transaction_id)
        if sessions.rows(sessions.GRANT, {'name': name}, ['name'], 2):
            sessions.deny()  # cannot recover or reissue a raw code
        active = sessions.rows(sessions.GRANT, {'family_id': doc.family_id, 'issued_at_ms': ['>', now - 60_000]}, ['name'], 11)
        if len(active) >= 10:
            sessions.deny()
        storage.insert(sessions.GRANT, name, site=payload.owner.site, transaction_id=payload.transaction_id,
            family_id=doc.family_id, session_epoch=doc.session_epoch, code_digest=payload.code_digest,
            authority_digest=full_control.rules.wire_digest(payload), authority_json=payload.model_dump_json(),
            state='pending', issued_at_ms=now, expires_at_ms=payload.expires_at_ms)
        full_control.enqueue(payload, owner=authority.owner, expires_at_ms=payload.expires_at_ms)
        return {'transaction_id': payload.transaction_id, 'family_id': doc.family_id, 'code': code,
            'issued_at_ms': now, 'expires_at_ms': payload.expires_at_ms}
    except (ValidationError, ValueError, TypeError):
        sessions.deny()


@frappe.whitelist(methods=['POST'])
def bootstrap(transaction_id, pkce_challenge, state_digest, nonce_digest):
    return reply(issue(transaction_id=transaction_id, pkce_challenge=pkce_challenge,
        state_digest=state_digest, nonce_digest=nonce_digest))


@frappe.whitelist(methods=['POST'])
def renew(transaction_id, pkce_challenge, state_digest, nonce_digest, family_id):
    return reply(issue(transaction_id=transaction_id, pkce_challenge=pkce_challenge,
        state_digest=state_digest, nonce_digest=nonce_digest, renew=True, family_id=family_id))


@frappe.whitelist(methods=['POST'])
def logout(family_id):
    doc, authority = sessions.current()
    if type(family_id) is not str or family_id != authority.family_id:
        sessions.deny()
    sessions.revoke(doc, reason='logout')
    return reply({'family_id': authority.family_id, 'revoked': True, 'preserve_durable_data': True})


def reply(value):
    # Native Frappe passes Response through: headers must be real HTTP headers.
    return Response(full_control.rules.canonical_json({'message':value}), content_type='application/json',
        headers={'Cache-Control':'no-store','Pragma':'no-cache','X-Content-Type-Options':'nosniff'})
