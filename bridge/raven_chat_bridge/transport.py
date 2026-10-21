"""Only worker-initiated bounded HTTPS. No fallback, redirect or body logging."""
import secrets
from urllib.parse import urlsplit

import frappe
import requests

from . import config, service_auth, storage
from .transport_tls import bridge_tls_verify
from .v2_models import ControlRequest, FileResponse, Refusal
from .v2_rules import parse_json, sha256, validate_response_binding, validate_response_bytes


def _request(method, url, body, purpose, owner, channel, *, content_type):
    headers = service_auth.signed_headers(method=method, url=url, purpose=service_auth.service_purpose(purpose),
        site=config.site(), owner_user_id=owner, channel_id=channel, body=body)
    headers['Content-Type'] = content_type
    # Every caller's snapshot/lease is committed and native DB released BEFORE
    # touching HTTP. Response verification opens a new short transaction.
    storage.release_connection()
    with requests.request(method, url, data=body, headers=headers, timeout=(3, 8),
                          verify=bridge_tls_verify(), allow_redirects=False, stream=True) as response:
        data = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            data.extend(chunk)
            if len(data) > 1_048_576:
                raise ValueError('size_limit')
        raw = bytes(data)
        response_headers, status = dict(response.headers), response.status_code
    storage.begin_fresh()
    service_auth.verify_response(method=method, url=url, body=raw, headers=response_headers,
        site=config.site(), owner=owner, channel=channel)
    if status != 200:
        Refusal.model_validate(parse_json(raw))
        raise ValueError('unavailable')
    return raw, headers


def exchange(*, purpose, events, owner=None, channel=None, cursor=None):
    request = ControlRequest(contract='assistant-v2', site=config.site(), purpose=purpose,
        poll_nonce=secrets.token_urlsafe(24), cursor=cursor, wait_ms=0 if purpose == 'library-admin' else 250, events=events)
    body = service_auth.json_bytes(request.model_dump(mode='json'))
    if len(body) > 1_048_576:
        raise ValueError('size_limit')
    raw, _ = _request('POST', config.backend_url() + '/v2/bridge/control', body, purpose, owner, channel,
                      content_type='application/json')
    response = _control_response(raw)
    validate_response_binding(response, request=request, request_body=body, owner=owner, channel=channel)
    return response


def _control_response(raw):
    # The frozen v2 ErrorCode currently spells gateway-disabled as unavailable.
    # Accept only this known terminal-status extension from a verified peer;
    # preserve all structural/binding validation and refuse every unknown code.
    # No error/body string is ever rendered in a Raven card.
    if len(raw) > 1_048_576:
        raise ValueError('size_limit')
    payload = parse_json(raw)
    if isinstance(payload, dict) and isinstance(payload.get('events'), list):
        for event in payload['events']:
            if (isinstance(event, dict) and event.get('type') == 'status'
                    and event.get('status') == 'failed' and event.get('code') == 'generation_disabled'):
                event['code'] = 'unavailable'
    return validate_response_bytes(service_auth.json_bytes(payload))


def put_part(part, content):
    if len(content) != part.byte_length or sha256(content) != part.digest:
        raise ValueError('dependency_mismatch')
    url = config.backend_url() + f'/v2/bridge/files/{part.upload_id}/parts/{part.part_no}?catalog_version={part.catalog_version}&generation={part.generation}'
    raw, headers = _request('PUT', url, content, 'library-admin', None, None, content_type='application/octet-stream')
    response = FileResponse.model_validate(parse_json(raw))
    # The auth parser supplies the exact structured nonce, no hand-parsed sfv.
    core = service_auth._core()
    signature = core.http_sfv.Dictionary()
    signature.parse({key.lower(): value for key, value in headers.items()}['signature-input'].encode())
    nonce = next(iter(signature.values())).params['nonce']
    if response.site != config.site() or response.request_digest != sha256(content) or response.poll_nonce != nonce or response.receipt.part != part:
        raise ValueError('response_mismatch')
    return response.receipt


def wake_ping(nonce):
    url = frappe.conf.get('assistant_wake_gateway_url', '')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != frappe.conf.get('assistant_wake_gateway_authority')
            or parsed.username or parsed.password or parsed.path != '/v1/wake' or parsed.query or parsed.fragment):
        raise ValueError('wake_endpoint_invalid')
    headers = service_auth.wake_headers(config.keyring('assistant_wake_keyring_file'), config.site(),
                                storage.now_ms() // 1000, nonce)
    storage.release_connection()
    try:
        with requests.post(url, data=b'{}', headers=headers, timeout=(2, 5), verify=bridge_tls_verify(),
                           allow_redirects=False, stream=True) as response:
            # The status is enough. Never read or log upstream content.
            return {200: 'ready', 202: 'warming', 429: 'capacity_unavailable'}.get(response.status_code, 'unavailable')
    finally:
        storage.begin_fresh()
