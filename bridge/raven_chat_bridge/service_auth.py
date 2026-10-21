"""Outbound RFC9421 signer and nonce-bound response verifier; no inbound verifier.

Response nonces use the native SQL inbox. No bridge replay Redis is used.
"""
import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import re
from functools import lru_cache
from urllib.parse import urlsplit

import frappe

from . import config, storage


class BridgeServiceAuthError(RuntimeError):
    pass


def _core():
    try:
        return importlib.import_module('raven_service_auth.service_auth')
    except ImportError:
        raise BridgeServiceAuthError('Assistant authentication unavailable') from None


def json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def service_purpose(name):
    if name not in ('jobs', 'chat-metadata', 'library-admin', 'result-write'):
        raise BridgeServiceAuthError('Assistant purpose denied')
    return _core().ServicePurpose(name)


@lru_cache(maxsize=8)
def _settings(path, authority):
    # The standalone package's settings require a Redis URI even with an injected
    # ReplayStore. It is a non-routable placeholder: never opened by this adapter.
    return _core().ServiceAuthSettings.from_keyring_file(environment='production', authority=authority,
        keyring_file=path, replay_redis_url='redis://unused-response-ledger.invalid/0')


def settings(purpose):
    if frappe.conf.get('raven_service_auth_mode') != 'signed' or frappe.conf.get('raven_service_auth_environment') != 'production':
        raise BridgeServiceAuthError('Assistant authentication unavailable')
    field = {'jobs': 'raven_service_auth_outbound_keyring_file', 'chat-metadata': 'raven_service_auth_outbound_keyring_file',
             'library-admin': 'raven_service_auth_library_keyring_file', 'result-write': 'assistant_response_keyring_file'}[purpose]
    path = frappe.conf.get(field)
    if not isinstance(path, str) or not path.startswith('/'):
        raise BridgeServiceAuthError('Assistant authentication unavailable')
    return _settings(path, frappe.conf.get('raven_service_auth_api_authority'))


def signed_headers(*, method, url, purpose, site, owner_user_id, channel_id, body):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != frappe.conf.get('raven_service_auth_api_authority') or parsed.username or parsed.password or parsed.fragment:
        raise BridgeServiceAuthError('Assistant authority denied')
    if purpose.value not in ('jobs', 'chat-metadata', 'library-admin'):
        raise BridgeServiceAuthError('Assistant purpose denied')
    if method == 'POST' and parsed.path == '/v2/bridge/control':
        # The control poll nonce and the authenticated RFC9421 nonce are one
        # value. Independent random nonces make every valid exchange refuse.
        nonce = json.loads(body)['poll_nonce']
        core = _core()
        facts = core.ServiceAuthRequest(method=method, scheme=parsed.scheme, authority=parsed.netloc,
            path=parsed.path, query=parsed.query, headers={}, body=body)
        return core.sign_http_request(facts, key=settings(purpose.value).signing_key(purpose=purpose, site=site),
            owner_user_id=owner_user_id, channel_id=channel_id, nonce=nonce)
    return _core().sign_service_request(settings=settings(purpose.value), purpose=purpose, site=site,
        method=method, transport_url=url, body=body, owner_user_id=owner_user_id, channel_id=channel_id)


class ResponseReplayStore:
    async def consume(self, *, key, ttl_seconds):  # noqa: ARG002 - ReplayStore signature; durable ledger retains nonces
        name = storage.identity('response-nonce', config.site(), key)
        # One connection / stream leader at a time; SQL UNIQUE is authoritative
        # across leaders and process restarts. Savepoint contains only duplicates.
        frappe.db.savepoint('assistant_response_nonce')
        try:
            storage.insert(storage.INBOX, name, site=config.site(), record_kind='event', event_id=name,
                           payload_digest=key, fence=0, committed_at=storage.utc(storage.now_ms()))
        except frappe.DuplicateEntryError:
            frappe.db.rollback(save_point='assistant_response_nonce')
            return False
        return True


def verify_response(*, method, url, body, headers, site, owner, channel):
    """Verify a synthetic request over RESPONSE bytes with response-only key."""
    core = _core()
    parsed = urlsplit(url)
    normalized = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in normalized:
            raise BridgeServiceAuthError('Assistant response denied')
        normalized[lower] = value
    request = core.ServiceAuthRequest(method=method, scheme=parsed.scheme, authority=parsed.netloc,
        path=parsed.path, query=parsed.query, body=body, headers=normalized)
    try:
        principal = asyncio.run(core.verify_http_request(request, settings=settings('result-write'),
            purpose=service_purpose('result-write'), expected_site=site, replay_store=ResponseReplayStore(),
            require_owner_channel=owner is not None))
        if (principal.owner_user_id, principal.channel_id) != (owner, channel):
            raise BridgeServiceAuthError('Assistant response denied')
    except Exception:  # noqa: BLE001 - public refusal contains no claims or exception text
        raise BridgeServiceAuthError('Assistant response denied') from None


WAKE_PATH = '/v1/wake'
WAKE_PURPOSE = 'assistant-wake-v1'


def wake_signature(key, site, timestamp, nonce):
    if (len(key) != 32 or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,255}', site)
            or not re.fullmatch(r'[0-9]{10}', str(timestamp))
            or not re.fullmatch(r'[a-f0-9]{32}', nonce)):
        raise ValueError('wake_auth_invalid')
    data = '\n'.join((WAKE_PURPOSE, 'POST', WAKE_PATH, site, str(timestamp), nonce, hashlib.sha256(b'{}').hexdigest()))
    return hmac.new(key, data.encode('ascii'), hashlib.sha256).hexdigest()


def wake_key_from_ring(ring, key_id=None):
    key_id = ring['active_key_id'] if key_id is None else key_id
    if not isinstance(key_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', key_id):
        raise ValueError('wake_key_invalid')
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32:
        raise ValueError('wake_key_invalid')
    return key_id, key


def wake_headers(ring, site, timestamp, nonce):
    key_id, key = wake_key_from_ring(ring)
    return {'X-Wake-Purpose': WAKE_PURPOSE, 'X-Wake-Site': site, 'X-Wake-Time': str(timestamp),
            'X-Wake-Nonce': nonce, 'X-Wake-Key': key_id,
            'X-Wake-Signature': wake_signature(key, site, timestamp, nonce), 'Content-Type': 'application/json'}
