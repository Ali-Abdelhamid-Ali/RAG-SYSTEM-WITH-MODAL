"""Dedicated Full file/control egress. No student authority or paid operation."""
import asyncio
import secrets
from urllib.parse import urlsplit

import httpx

from . import config, service_auth, storage
from .transport_tls import bridge_tls_verify
from . import v21_models as models, v21_rules as rules

CAP = 1_048_576
RECEIPT_CAP = 16_384


def enabled():
    if not config.full_academic_transport_enabled():
        raise ValueError('academic_transport_disabled')


def sdk_principal(value):
    # Project ACTUAL verified SDK claims. Never substitute the expected purpose.
    return models.SDKPrincipal(site=value.site, purpose=value.purpose.value,
        owner_pseudonym=value.owner_user_id, channel_id=value.channel_id)


def _headers(method, url, purpose, body, nonce, owner=None, channel=None):
    enabled()
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != urlsplit(config.backend_url()).netloc
            or parsed.username or parsed.password or parsed.query or parsed.fragment or len(body) > CAP):
        raise ValueError('academic_transport_target')
    core = service_auth._core()
    key = service_auth.settings(purpose).signing_key(purpose=service_auth.service_purpose(purpose), site=config.site())
    facts = core.ServiceAuthRequest(method=method, scheme=parsed.scheme, authority=parsed.netloc,
        path=parsed.path, query='', headers={}, body=body)
    headers = core.sign_http_request(facts, key=key, owner_user_id=owner, channel_id=channel, nonce=nonce)
    headers['Content-Type'] = 'application/json'
    return headers


def _verify(method, url, body, headers, purpose, *, owner_bound):
    if len(headers)!=len({name.lower() for name in headers}):
        raise ValueError('academic_transport_duplicate_header')
    core = service_auth._core()
    parsed = urlsplit(url)
    facts = core.ServiceAuthRequest(method=method, scheme=parsed.scheme, authority=parsed.netloc,
        path=parsed.path, query=parsed.query, headers=headers, body=body)
    return asyncio.run(core.verify_http_request(facts, settings=service_auth.settings(purpose),
        purpose=service_auth.service_purpose(purpose), expected_site=config.site(),
        replay_store=service_auth.ResponseReplayStore(), require_owner_channel=owner_bound))


HTTP_SECONDS = 12
CONNECT_SECONDS = 3


async def _http_async(method, url, body, headers, cap, *, tls_verify):
    """One cooperative I/O deadline, not a hard DNS/executor/cleanup bound.

    No DB or Frappe-local access occurs in this coroutine. Cancellation covers
    connect/TLS, headers and every raw-body read; no retry or redirect is allowed.
    asyncio resolver executor shutdown and shielded transport cleanup may outlive
    the deadline. We deliberately do not hide those residuals with threads/signals.
    """
    limits=httpx.Limits(max_connections=1,max_keepalive_connections=0)
    transport=httpx.AsyncHTTPTransport(verify=tls_verify,retries=0,limits=limits,
        http1=True,http2=False,trust_env=False)
    async with asyncio.timeout(HTTP_SECONDS):
        # Finite TCP and TLS connect sub-budgets reach httpcore's Exception
        # cleanup before outer cancellation (3s + 3s < 12s). Reads/writes/pool
        # remain governed by the one outer deadline, not restartable read timers.
        async with httpx.AsyncClient(transport=transport,timeout=httpx.Timeout(None,connect=CONNECT_SECONDS),trust_env=False,
                follow_redirects=False,headers={'Accept-Encoding':'identity'}) as client:
            async with client.stream(method,url,content=body,headers=headers) as response:
                names=[name.lower() for name,value in response.headers.raw]
                if len(names)!=len(set(names)):
                    raise ValueError('academic_transport_duplicate_header')
                data=bytearray()
                # Signed response bytes are never transparently decompressed.
                async for chunk in response.aiter_raw():
                    if len(data)+len(chunk)>cap:
                        raise ValueError('academic_transport_response_limit')
                    data.extend(chunk)
                return response.status_code,bytes(data),dict(response.headers)


def _http(method, url, body, headers, cap):
    # Refuse BEFORE constructing a coroutine or issuing HTTP in a running loop.
    try:asyncio.get_running_loop()
    except RuntimeError:pass
    else:raise ValueError('academic_transport_running_loop')
    tls_verify=bridge_tls_verify()
    return asyncio.run(_http_async(method,url,body,headers,cap,tls_verify=tls_verify))


def put_part(part, *, contract_set_digest):
    """Return a verified PART receipt only, never original/index/cleanup readiness."""
    enabled()
    if type(part) is models.AcademicFilePart:
        purpose, branch, owner, channel, binding = 'library-admin', 'academic', None, None, None
    elif type(part) is models.NativeImagePart:
        purpose, branch = 'library', 'images'
        binding = part.binding
        owner, channel = binding.conversation.owner.owner_pseudonym, binding.conversation.channel_id
    else:
        raise ValueError('academic_transport_type')
    rules.validate_native_file_part(part)
    body = rules.canonical_json(part.model_dump(mode='json'))
    if len(body) > CAP or part.resource.site != config.site():
        raise ValueError('academic_transport_request_limit')
    path = f'/v2/bridge/files/full-r1/{branch}/{part.transfer_id}/parts/{part.part_index}'
    url = config.backend_url() + path
    nonce = secrets.token_hex(24)
    headers = _headers('PUT', url, purpose, body, nonce, owner, channel)
    signed_request_actual = _verify('PUT', url, body, headers, purpose, owner_bound=owner is not None)
    storage.release_connection()
    try:
        status, raw, response_headers = _http('PUT', url, body, headers, RECEIPT_CAP)
    finally:
        storage.begin_fresh()
    # Dedicated receipts use the actual library purpose. The signed request is
    # also self-verified above; neither principal is copied from expected claims.
    actual = _verify('PUT', url, raw, response_headers, purpose, owner_bound=owner is not None)
    storage.release_connection()  # SDK nonce is durable even when typed receipt/CAS is later refused.
    model = models.AcademicPartReceipt if purpose == 'library-admin' else models.NativeImagePartReceipt
    receipt = model.model_validate(rules.parse_json(raw, maximum_bytes=RECEIPT_CAP))
    # Request claims were constructed from these server-owned part bindings and
    # actually signed above. Response claims come ONLY from SDK verification.
    request_principal = sdk_principal(signed_request_actual)
    rules.validate_native_part_receipt(receipt, part, request_body=body, request_method='PUT',
        request_path=path, request_nonce=nonce, request_principal=request_principal,
        response_principal=sdk_principal(actual), registered_binding=binding,
        negotiated_contract_set_digest=contract_set_digest, expected_contract_set_digest=config.full_contract_set_digest())
    if status != 200:
        raise ValueError('academic_transport_status')
    return receipt


def control(request):
    """Academic metadata only. Full auth outbox and A0 control are unchanged."""
    enabled()
    if (type(request) is not models.FullControl or request.purpose != 'library-admin'
            or request.owner is not None or request.channel_id is not None or request.direction != 'native-to-rag'
            or any(event.payload.domain not in {'academic.catalog', 'academic.tombstone'} for event in request.events)):
        raise ValueError('academic_control_scope')
    body = rules.canonical_json(request.model_dump(mode='json'))
    if len(body) > CAP or request.site != config.site():
        raise ValueError('academic_control_limit')
    url = config.backend_url() + '/v2/bridge/control'
    headers = _headers('POST', url, 'library-admin', body, request.poll_nonce)
    storage.release_connection()
    try:
        status, raw, response_headers = _http('POST', url, body, headers, CAP)
    finally:
        storage.begin_fresh()
    service_auth.verify_response(method='POST', url=url, body=raw, headers=response_headers,
        site=request.site, owner=None, channel=None)
    storage.release_connection()  # Commit nonce only; no ACK/source/grant transition here.
    response = models.FullResponse.model_validate(rules.parse_json(raw))
    rules.validate_response(response, request, body)
    if status != 200 or response.events:
        # C4b-1 never issues service permits or processes unsolicited checkpoints.
        raise ValueError('academic_control_response')
    return response
