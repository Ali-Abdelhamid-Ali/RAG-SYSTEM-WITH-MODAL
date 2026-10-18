# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Real standalone RFC9421 response profile with native SQL replay persistence."""
import importlib
import secrets

import pytest

from bridge.tests.v2_double import site as site  # noqa: F401


def signed_response(site, monkeypatch, *, body=b'{"contract":"assistant-v2"}', purpose='result-write', owner='owner-a', channel='dm-a'):
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    core = auth._core()
    key = core.ServiceKey(key_id='response-key', secret=secrets.token_bytes(32), site=site.f.local.site,
                          purpose=core.ServicePurpose(purpose), status='active')
    settings = core.ServiceAuthSettings(mode='signed', environment='production', authority='rag.invalid',
        keys=(key,), replay_redis_url='redis://unused-response-ledger.invalid/0')
    monkeypatch.setattr(auth, 'settings', lambda purpose: settings)
    request = core.ServiceAuthRequest(method='POST', scheme='https', authority='rag.invalid', path='/v2/bridge/control',
        query='', headers={}, body=body)
    headers = core.sign_http_request(request, key=key, owner_user_id=owner, channel_id=channel, nonce=secrets.token_urlsafe(24))
    return auth, body, headers


def test_response_signature_uses_response_only_key_and_sql_replay(site, monkeypatch):
    auth, body, headers = signed_response(site, monkeypatch)
    auth.verify_response(method='POST', url='https://rag.invalid/v2/bridge/control', body=body, headers=headers,
                         site=site.f.local.site, owner='owner-a', channel='dm-a')
    site.f.db.commit()
    assert len(site.rows[site.storage.INBOX]) == 1
    with pytest.raises(auth.BridgeServiceAuthError):
        auth.verify_response(method='POST', url='https://rag.invalid/v2/bridge/control', body=body, headers=headers,
                             site=site.f.local.site, owner='owner-a', channel='dm-a')


@pytest.mark.parametrize('change', ['body', 'owner', 'channel', 'url', 'site', 'purpose'])
def test_signed_poll_response_cannot_swap_body_binding_or_target(site, monkeypatch, change):
    auth, body, headers = signed_response(site, monkeypatch, purpose='jobs' if change == 'purpose' else 'result-write')
    kwargs = dict(method='POST', url='https://rag.invalid/v2/bridge/control', body=body, headers=headers,
                  site=site.f.local.site, owner='owner-a', channel='dm-a')
    if change == 'body': kwargs['body'] += b' '
    elif change == 'owner': kwargs['owner'] = 'owner-b'
    elif change == 'channel': kwargs['channel'] = 'dm-b'
    elif change == 'url': kwargs['url'] += '?replayed=1'
    elif change == 'site': kwargs['site'] = 'foreign.invalid'
    with pytest.raises(auth.BridgeServiceAuthError): auth.verify_response(**kwargs)


def test_native_response_replay_storage_failure_denies(site, monkeypatch):
    auth, body, headers = signed_response(site, monkeypatch)
    monkeypatch.setattr(site.storage, 'insert', lambda *a, **kw: (_ for _ in ()).throw(OSError('storage unavailable')))
    with pytest.raises(auth.BridgeServiceAuthError):
        auth.verify_response(method='POST', url='https://rag.invalid/v2/bridge/control', body=body, headers=headers,
                             site=site.f.local.site, owner='owner-a', channel='dm-a')


def test_signed_response_nonce_and_request_digest_cannot_be_substituted(site):
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    request = models.ControlRequest(contract='assistant-v2', site=site.f.local.site, purpose='chat-metadata',
        poll_nonce=secrets.token_urlsafe(24), events=[])
    response = models.ControlResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce=request.poll_nonce,
        request_digest=rules.sha256(b'body'), cursor='cursor-1', acks=[], events=[], more=False)
    rules.validate_response_binding(response, request=request, request_body=b'body', owner='owner-a', channel='dm-a')
    for modified in (response.model_copy(update={'poll_nonce': secrets.token_urlsafe(24)}), response.model_copy(update={'request_digest': 'f' * 64})):
        with pytest.raises(ValueError): rules.validate_response_binding(modified, request=request, request_body=b'body', owner='owner-a', channel='dm-a')


def test_raw_file_part_and_signed_receipt_bind_nonce_query_digest_and_catalog(site, monkeypatch):
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    transport = importlib.import_module('raven_chat_bridge.transport')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    core = auth._core()
    keys = {purpose: core.ServiceKey(key_id='key-' + purpose, purpose=core.ServicePurpose(purpose), site=site.f.local.site,
        secret=secrets.token_bytes(32), status='active') for purpose in ('library-admin', 'result-write')}
    monkeypatch.setattr(auth, 'settings', lambda purpose: core.ServiceAuthSettings(mode='signed', environment='production', authority='rag.invalid',
        keys=(keys[purpose],), replay_redis_url='redis://unused-response-ledger.invalid/0'))
    content = secrets.token_bytes(1_048_576)
    part = models.FilePart(site=site.f.local.site, upload_id='upload-1', part_no=0, catalog_version=1,
        generation=1, byte_length=len(content), digest=rules.sha256(content))
    def http(method, url, **kw):
        assert method == 'PUT' and kw['data'] == content and kw['headers']['Content-Type'] == 'application/octet-stream'
        assert url == 'https://rag.invalid/v2/bridge/files/upload-1/parts/0?catalog_version=1&generation=1'
        fields = core.http_sfv.Dictionary()
        fields.parse({key.lower(): value for key, value in kw['headers'].items()}['signature-input'].encode())
        nonce = next(iter(fields.values())).params['nonce']
        receipt = models.FileResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce=nonce, request_digest=rules.sha256(content),
            receipt=models.FilePartReceipt(part=part, outcome='accepted', received_parts=[0]))
        raw = receipt.model_dump_json().encode()
        headers = core.sign_http_request(core.ServiceAuthRequest(method='PUT', scheme='https', authority='rag.invalid',
            path='/v2/bridge/files/upload-1/parts/0', query='catalog_version=1&generation=1', body=raw, headers={}),
            key=keys['result-write'], owner_user_id=None, channel_id=None, nonce=secrets.token_urlsafe(24))
        class Response:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def iter_content(self, **kw): yield raw
        result = Response(); result.headers = headers
        return result
    monkeypatch.setattr(transport.requests, 'request', http)
    assert transport.put_part(part, content).outcome == 'accepted'
