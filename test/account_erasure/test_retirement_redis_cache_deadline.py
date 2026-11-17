"""Delayed Redis writes cannot extend a bearer verdict's original window."""
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scr.integrations.assistant_mobile.shared_auth_state import RedisPrincipalVerdicts
from scr.shared.student_principal import StudentPrincipal


class DelayedRedis:
    def __init__(self): self.data, self.pending = {}, None
    def get(self, key): return self.data.get(key)
    def set(self, key, value, **kwargs):
        self.pending = (key, value)
        raise TimeoutError('response lost before server executes SET')
    def deliver(self):
        key, value = self.pending
        self.data[key] = value


class RedisDeadlineTests(unittest.TestCase):
    def test_delayed_set_and_restart_do_not_extend_verdict(self):
        now = [1000.0]
        redis = DelayedRedis()
        cache = RedisPrincipalVerdicts(redis, channel='mobile', clock=lambda: now[0])
        principal = StudentPrincipal(sub='student@example.org', role='student', channel='mobile',
            client_id='client', expires_at=datetime.fromtimestamp(10000, timezone.utc))
        cache.put('hash', principal, ttl_seconds=60)
        now[0] = 1030
        redis.deliver()
        restarted = RedisPrincipalVerdicts(redis, channel='mobile', clock=lambda: now[0])
        self.assertEqual(restarted.get('hash'), principal)
        now[0] = 1060
        self.assertIsNone(restarted.get('hash'))
        now[0] = 1100
        redis.deliver()  # An even later retry of the same bytes is still expired.
        self.assertIsNone(restarted.get('hash'))

    def test_legacy_missing_or_invalid_deadline_is_a_miss(self):
        redis = DelayedRedis()
        cache = RedisPrincipalVerdicts(redis, channel='mobile', clock=lambda: 1000)
        key = cache._prefix + 'hash'
        for deadline in (None, 'future', True):
            redis.data[key] = json.dumps({'sub':'u', 'role':'student', 'channel':'mobile',
                                          'client_id':'c', 'cache_valid_until':deadline})
            self.assertIsNone(cache.get('hash'))
        redis.data[key] = json.dumps({'sub':'u', 'role':'student', 'channel':'mobile', 'client_id':'c'})
        self.assertIsNone(cache.get('hash'))


if __name__ == '__main__': unittest.main()
