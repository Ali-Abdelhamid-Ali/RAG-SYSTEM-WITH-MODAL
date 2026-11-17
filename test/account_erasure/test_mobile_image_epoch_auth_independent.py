"""OAuth/cache binding tests with synthetic principals and no network."""
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy, MobileAuthDenied, MobileAuthUnavailable
from scr.integrations.assistant_mobile.shared_auth_state import RedisPrincipalVerdicts
from scr.integrations.assistant_mobile.composition import BearerTokenIdentity
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
import asyncio
from scr.shared.student_principal import StudentPrincipal


class Limiter:
    def throttled(self, _): return False
    def record_failure(self, _): pass


class Authority:
    def __init__(self, states): self.states, self.calls = list(states), []
    def introspect_token(self, token):
        self.calls.append(('introspect', token))
        return SimpleNamespace(active=self.states.pop(0), client_id='client', exp=2000, email='user@example.invalid')
    def get_logged_user(self, token):
        self.calls.append(('user', token)); return 'user@example.invalid'


class Cache:
    def __init__(self, value=None): self.value = value; self.last_ttl = None
    def get(self, _): return self.value
    def put(self, _, value, *, ttl_seconds): self.value = value; self.last_ttl = ttl_seconds


class Redis:
    def __init__(self): self.data = {}
    def get(self, key): return self.data.get(key)
    def set(self, key, value, **_): self.data[key] = value


class AuthBindingTest(unittest.TestCase):
    def verifier(self, authority, resolver, cache=None):
        return BearerIdentityVerifier(authority, policy=BearerVerificationPolicy(frozenset({'client'}), 60, 1),
                                      limiter=Limiter(), wall_clock=lambda: 1000,
                                      positive_cache=cache, identity_epoch_resolver=resolver)

    def test_recreated_user_then_revoked_token_is_denied_before_cache(self):
        authority, cache, order = Authority([True, False]), Cache(), []
        def resolve(_): order.append('new-account'); return 'b' * 64
        verifier = self.verifier(authority, resolve, cache)
        with self.assertRaises(MobileAuthDenied): verifier.verify('opaque', client_ip='x', require_epoch=True)
        self.assertEqual(order, ['new-account'])
        self.assertEqual([call[0] for call in authority.calls], ['introspect', 'user', 'introspect'])
        self.assertIsNone(cache.value)

    def test_old_cache_miss_rechecks_but_text_only_uses_existing(self):
        old = StudentPrincipal(sub='user@example.invalid', role='student', channel='mobile', client_id='client',
                               expires_at=datetime.fromtimestamp(2000, timezone.utc))
        cache, authority = Cache(old), Authority([True, True])
        verifier = self.verifier(authority, lambda _: 'a' * 64, cache)
        self.assertIs(verifier.verify('opaque', client_ip='x'), old)
        self.assertEqual(authority.calls, [])
        result = verifier.verify('opaque', client_ip='x', require_epoch=True)
        self.assertEqual(result.identity_epoch, 'a' * 64)
        self.assertEqual(len(authority.calls), 3)

    def test_resolver_outage_does_not_cache(self):
        cache = Cache(); authority = Authority([True])
        def fail(_): raise RuntimeError('unavailable')
        with self.assertRaises(MobileAuthUnavailable): self.verifier(authority, fail, cache).verify('opaque', client_ip='x', require_epoch=True)
        self.assertIsNone(cache.value)

    def test_identity_adapter_maps_denial_and_outage_to_401_and_503(self):
        denied = BearerTokenIdentity(self.verifier(Authority([True, False]), lambda _: 'a' * 64))
        with self.assertRaises(MobileRefusal) as error:
            denied.verify('opaque', client_ip='x', require_epoch=True)
        self.assertEqual(error.exception.status_code, 401)
        def fail(_): raise RuntimeError('unavailable')
        unavailable = BearerTokenIdentity(self.verifier(Authority([True]), fail))
        with self.assertRaises(MobileUnavailable):
            unavailable.verify('opaque', client_ip='x', require_epoch=True)

    def test_text_identity_path_does_not_request_epoch(self):
        old = StudentPrincipal(sub='user@example.invalid', role='student', channel='mobile', client_id='client',
                               expires_at=datetime.fromtimestamp(2000, timezone.utc))
        class TextVerifier:
            def verify(self, token, *, client_ip): return old
        service = object.__new__(AssistantMobileService)
        service.verifier = TextVerifier()
        self.assertIs(asyncio.run(service.identify('opaque', client_ip='x')), old)

    def test_redis_preserves_epoch_and_accepts_old_entry_without_inventing_one(self):
        client = Redis(); cache = RedisPrincipalVerdicts(client, channel='mobile')
        principal = StudentPrincipal(sub='user@example.invalid', role='student', channel='mobile', client_id='client',
            expires_at=datetime.fromtimestamp(2000, timezone.utc), identity_epoch='a' * 64)
        cache.put('key', principal, ttl_seconds=60)
        self.assertEqual(cache.get('key'), principal)
        key = next(iter(client.data)); payload = json.loads(client.data[key]); del payload['identity_epoch']
        client.data[key] = json.dumps(payload)
        self.assertIsNone(cache.get('key').identity_epoch)


if __name__ == '__main__': unittest.main()

class StudentUploadBindingTest(unittest.TestCase):
    def test_stale_cached_principal_cannot_reach_library_stage(self):
        from unittest.mock import AsyncMock, Mock, patch
        from scr.integrations.assistant_mobile.composition import RequestStudentFiles
        principal = StudentPrincipal(sub='user@example.invalid', role='student', channel='mobile', client_id='client',
            expires_at=datetime.fromtimestamp(2000, timezone.utc), identity_epoch='a' * 64)
        request = SimpleNamespace(state=SimpleNamespace(mobile_upload_principal=principal))
        gateway = RequestStudentFiles(request)
        resolved = SimpleNamespace(actor=SimpleNamespace(owner_user_id=principal.sub, identity_epoch='b' * 64), runtime=object())
        resolver = AsyncMock(return_value=resolved)
        stage = Mock()
        with patch('scr.integrations.assistant_mobile.composition.resolve_library_actor_for_owner', resolver), \
             patch('scr.integrations.assistant_mobile.composition.StudentFiles', stage):
            with self.assertRaises(MobileUnavailable):
                asyncio.run(gateway.stage(owner_user_id=principal.sub, course='course', filename='x.pdf',
                                          content_type='application/pdf', content=b'fake', idempotency_key='key'))
        resolver.assert_awaited_once_with(request, owner_user_id=principal.sub, fresh_identity=True)
        stage.assert_not_called()
