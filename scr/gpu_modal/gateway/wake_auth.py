"""Closed metadata-only wake protocol, deliberately separate from inference keys.

Mirrored in the standalone gateway. TLS authenticates replies; the signature
binds the one fixed route, purpose, site, time and random nonce, with no payload.
"""
import base64
import hashlib
import hmac
import re

PATH = '/v1/wake'
PURPOSE = 'assistant-wake-v1'


def signature(key, site, timestamp, nonce):
    if (len(key) != 32 or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,255}', site)
            or not re.fullmatch(r'[0-9]{10}', str(timestamp))
            or not re.fullmatch(r'[a-f0-9]{32}', nonce)):
        raise ValueError('wake_auth_invalid')
    data = '\n'.join((PURPOSE, 'POST', PATH, site, str(timestamp), nonce, hashlib.sha256(b'{}').hexdigest()))
    return hmac.new(key, data.encode('ascii'), hashlib.sha256).hexdigest()


def key_from_ring(ring, key_id=None):
    key_id = ring['active_key_id'] if key_id is None else key_id
    if not isinstance(key_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', key_id):
        raise ValueError('wake_key_invalid')
    key = base64.b64decode(ring['keys'][key_id], validate=True)
    if len(key) != 32:
        raise ValueError('wake_key_invalid')
    return key_id, key


def headers(ring, site, timestamp, nonce):
    key_id, key = key_from_ring(ring)
    return {'X-Wake-Purpose': PURPOSE, 'X-Wake-Site': site, 'X-Wake-Time': str(timestamp),
            'X-Wake-Nonce': nonce, 'X-Wake-Key': key_id,
            'X-Wake-Signature': signature(key, site, timestamp, nonce), 'Content-Type': 'application/json'}


def verify(ring, values, *, site, now):
    if values.get('x-wake-purpose') != PURPOSE or values.get('x-wake-site') != site:
        raise ValueError('wake_auth_invalid')
    timestamp, nonce = values['x-wake-time'], values['x-wake-nonce']
    _, key = key_from_ring(ring, values['x-wake-key'])
    expected = signature(key, site, timestamp, nonce)
    if abs(now - int(timestamp)) > 60 or not hmac.compare_digest(expected, values['x-wake-signature']):
        raise ValueError('wake_auth_invalid')
    return nonce
