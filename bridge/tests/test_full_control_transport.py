"""Real shipped SDK crypto over a fake HTTP transport; no native/runtime claim."""
import asyncio
import hashlib
import secrets
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from full_auth_double import auth_site, site  # noqa: F401
from test_full_control import response, unavailable


class Replay:
    def __init__(self):
        self.seen = set()

    async def consume(self, *, key, ttl_seconds):
        assert ttl_seconds > 0
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


@pytest.fixture
def wire(auth_site, monkeypatch):
    s = auth_site
    c = s.full_control
    core = c.service_auth._core()  # Actual SDK0.2.1 from the shipped wheel.
    keys = {purpose: core.ServiceKey(key_id='synthetic-full-' + purpose,
        secret=hashlib.sha256(('public-fixture-not-a-secret:' + purpose).encode()).digest(),
        site=s.f.local.site, purpose=core.ServicePurpose(purpose), status='active')
        for purpose in ('chat-metadata', 'result-write')}
    settings = {purpose: core.ServiceAuthSettings(mode='signed', environment='production',
        authority='rag.invalid', keys=(key,), replay_redis_url='redis://unused-fixture.invalid/0')
        for purpose, key in keys.items()}
    monkeypatch.setattr(c.service_auth, 'settings', lambda purpose: settings[purpose])
    s.full_browser.bootstrap(**s.args)
    name, fence, request = c.claim()
    return SimpleNamespace(s=s, c=c, core=core, keys=keys, settings=settings,
        request=request, name=name, fence=fence, replay=Replay(), sent=[], received=[], mutation=None)


def bind_http(w, monkeypatch):
    def http(method, url, **kwargs):
        assert method == 'POST' and url == 'https://rag.invalid/v2/bridge/control'
        assert kwargs['allow_redirects'] is False and kwargs['stream'] is True
        assert kwargs['timeout'] == (3, 8)
        parsed = urlsplit(url)
        facts = w.core.ServiceAuthRequest(method=method, scheme=parsed.scheme,
            authority=parsed.netloc, path=parsed.path, query=parsed.query,
            headers=kwargs['headers'], body=kwargs['data'])
        principal = asyncio.run(w.core.verify_http_request(facts,
            settings=w.settings['chat-metadata'], purpose=w.core.ServicePurpose.CHAT_METADATA,
            expected_site=w.s.f.local.site, replay_store=w.replay, require_owner_channel=True))
        parsed_request = w.c.rules.parse_control(kwargs['data'])
        w.c.rules.validate_control_principal(parsed_request,
            principal=w.c.models.SDKPrincipal(site=principal.site, purpose=principal.purpose.value,
                owner_pseudonym=principal.owner_user_id, channel_id=principal.channel_id),
            registered_owner=w.request.owner)
        signature = w.core.http_sfv.Dictionary()
        signature.parse({k.lower(): v for k,v in kwargs['headers'].items()}['signature-input'].encode())
        assert next(iter(signature.values())).params['nonce'] == parsed_request.poll_nonce
        w.sent.append(facts)
        result = response(w.s, parsed_request)
        if w.mutation == 'retry':
            result = unavailable(w.s, parsed_request, delay=500)
        elif w.mutation == 'ack':
            result = result.model_copy(update={'acks': []})
        elif w.mutation == 'poll-nonce':
            result = result.model_copy(update={'poll_nonce': 'different-nonce'})
        elif w.mutation == 'digest':
            result = result.model_copy(update={'request_digest': 'f' * 64})
        raw = w.c.rules.canonical_json(result.model_dump(mode='json'))
        if w.mutation == 'duplicate-json':
            raw = b'{"contract":"assistant-v2.1",' + raw[1:]
        signed = w.core.ServiceAuthRequest(method=method, scheme=parsed.scheme,
            authority=parsed.netloc, path=parsed.path, query='', headers={}, body=raw)
        headers = w.core.sign_http_request(signed, key=w.keys['result-write'],
            owner_user_id=parsed_request.owner.owner_pseudonym,
            channel_id=parsed_request.channel_id, nonce=secrets.token_urlsafe(24))
        if w.mutation == 'body':
            raw += b' '
        if w.mutation == 'duplicate-header':
            headers['SIGNATURE'] = headers['Signature'] if 'Signature' in headers else headers['signature']
        w.received.append((raw, headers))
        class Response:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def iter_content(self, **options):
                assert options['chunk_size'] == 65536
                yield raw
        result = Response()
        result.headers = headers
        return result
    monkeypatch.setattr(w.c.requests, 'request', http)


def test_real_signed_exchange_request_response_nonce_and_durable_replay(wire, monkeypatch):
    w = wire
    bind_http(w, monkeypatch)
    result = w.c.exchange(w.request)
    w.c.finish(w.name, w.fence, w.request, result)
    assert w.s.rows[w.s.full_sessions.EVENT][w.name]['state'] == 'acked'
    assert len(w.sent) == 1 and len(w.s.rows[w.s.storage.INBOX]) == 1
    raw, headers = w.received[0]
    with pytest.raises(w.c.service_auth.BridgeServiceAuthError):
        w.c.service_auth.verify_response(method='POST', url='https://rag.invalid/v2/bridge/control',
            body=raw, headers=headers, site=w.request.site,
            owner=w.request.owner.owner_pseudonym, channel=w.request.channel_id)
    with pytest.raises(w.core.ServiceAuthError):
        asyncio.run(w.core.verify_http_request(w.sent[0], settings=w.settings['chat-metadata'],
            purpose=w.core.ServicePurpose.CHAT_METADATA, expected_site=w.request.site,
            replay_store=w.replay, require_owner_channel=True))


@pytest.mark.parametrize('mutation', ['ack', 'poll-nonce', 'digest', 'duplicate-json', 'body', 'duplicate-header'])
def test_signed_response_cannot_replace_ack_binding_or_raw_json(wire, monkeypatch, mutation):
    w = wire
    w.mutation = mutation
    bind_http(w, monkeypatch)
    with pytest.raises((ValueError, w.c.service_auth.BridgeServiceAuthError)):
        w.c.exchange(w.request)
    assert w.s.rows[w.s.full_sessions.EVENT][w.name]['state'] == 'sending'
    assert next(iter(w.s.rows[w.s.full_sessions.GRANT].values()))['state'] == 'pending'


@pytest.mark.parametrize('mutation', ['authority', 'path', 'site', 'purpose', 'owner', 'channel', 'body', 'nonce'])
def test_actual_sdk_rejects_signed_request_retarget_or_digest_change(wire, mutation):
    w = wire
    raw = w.c.rules.canonical_json(w.request.model_dump(mode='json'))
    values = dict(method='POST', scheme='https', authority='rag.invalid', path='/v2/bridge/control',
        query='', headers={}, body=raw)
    headers = w.core.sign_http_request(w.core.ServiceAuthRequest(**values),
        key=w.keys['chat-metadata'], owner_user_id=w.request.owner.owner_pseudonym,
        channel_id=w.request.channel_id, nonce=w.request.poll_nonce)
    values['headers'] = dict(headers)
    purpose, site = w.core.ServicePurpose.CHAT_METADATA, w.request.site
    if mutation == 'authority': values['authority'] = 'foreign.invalid'
    elif mutation == 'path': values['path'] = '/v2/full/control'
    elif mutation == 'site': site = 'foreign.invalid'
    elif mutation == 'purpose': purpose = w.core.ServicePurpose.JOBS
    elif mutation == 'owner': values['headers'][w.core.OWNER_HEADER] = 'changed'
    elif mutation == 'channel': values['headers'][w.core.CHANNEL_HEADER] = 'changed'
    elif mutation == 'body': values['body'] += b' '
    elif mutation == 'nonce':
        key = next(key for key in values['headers'] if key.lower() == 'signature-input')
        assert values['headers'][key].count(w.request.poll_nonce) == 1
        values['headers'][key] = values['headers'][key].replace(w.request.poll_nonce, '0' * len(w.request.poll_nonce))
    with pytest.raises(w.core.ServiceAuthError):
        asyncio.run(w.core.verify_http_request(w.core.ServiceAuthRequest(**values),
            settings=w.settings['chat-metadata'], purpose=purpose, expected_site=site,
            replay_store=Replay(), require_owner_channel=True))


@pytest.mark.parametrize('path,cap', [('/v2/full/control', 98304), ('/v2/bridge/control', 1048576)])
def test_sdk_caps_are_path_bound_without_application_override(wire, path, cap):
    w = wire
    assert w.core.signed_body_limit(w.core.ServicePurpose.CHAT_METADATA, method='POST', path=path) == cap
    values = dict(method='POST', scheme='https', authority='rag.invalid', path=path, query='', headers={})
    w.core.sign_http_request(w.core.ServiceAuthRequest(**values, body=b'x' * cap),
        key=w.keys['chat-metadata'], owner_user_id=w.request.owner.owner_pseudonym,
        channel_id=w.request.channel_id, nonce=secrets.token_urlsafe(24))
    with pytest.raises(w.core.ServiceAuthConfigurationError):
        w.core.sign_http_request(w.core.ServiceAuthRequest(**values, body=b'x' * (cap + 1)),
            key=w.keys['chat-metadata'], owner_user_id=w.request.owner.owner_pseudonym,
            channel_id=w.request.channel_id, nonce=secrets.token_urlsafe(24))


def test_saved_event_epoch_change_prevents_transport_claim(auth_site):
    s = auth_site
    s.full_browser.bootstrap(**s.args)
    family = next(iter(s.rows[s.full_sessions.SESSION].values()))
    family['session_epoch'] += 1
    assert s.full_control.claim() is None
    assert next(iter(s.rows[s.full_sessions.EVENT].values()))['state'] == 'cancelled'


def test_transport_retry_changes_nonce_but_preserves_native_event_bytes(wire, monkeypatch):
    w = wire
    bind_http(w, monkeypatch)
    w.c.exchange(w.request)
    original = w.request.events[0].model_dump_json()
    monkeypatch.setattr(w.c.storage, 'now_ms', lambda: 25001)
    name, fence, request = w.c.claim()
    assert name == w.name and fence == w.fence + 1
    assert request.poll_nonce != w.request.poll_nonce
    assert request.events[0].model_dump_json() == original
    w.c.exchange(request)
    assert len(w.sent) == 2
    assert len(w.s.rows[w.s.storage.INBOX]) == 2


def test_real_signed_unavailable_ack_retries_only_same_event_after_delay(wire,monkeypatch):
    w=wire;bind_http(w,monkeypatch);w.mutation='retry'
    first=w.c.exchange(w.request)
    w.c.finish(w.name,w.fence,w.request,first)
    assert w.c.claim() is None
    monkeypatch.setattr(w.c.storage,'now_ms',lambda:10500)
    name,fence,request=w.c.claim();w.mutation=None
    assert request.poll_nonce!=w.request.poll_nonce
    assert request.events[0].model_dump_json()==w.request.events[0].model_dump_json()
    w.c.finish(name,fence,request,w.c.exchange(request))
    assert w.s.rows[w.s.full_sessions.EVENT][name]['state']=='acked'
    assert len(w.s.rows[w.s.storage.INBOX])==2
