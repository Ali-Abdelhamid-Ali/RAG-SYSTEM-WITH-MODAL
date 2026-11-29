"""Explicit moderator allowlist, .invalid only, still disabled by default."""
import pytest
from scr.integrations.load_test_identity import LoadTestIdentity, LoadTestIdentitySettings
from test.scr.integrations.test_load_test_identity import Real


def test_moderator_is_explicit_reserved_and_disabled_by_default():
    owner = 'moderator@load-test.invalid'
    env = {'RAVEN_LOAD_TEST_COURSES': 'anatomy', 'RAVEN_LOAD_TEST_MODERATORS': owner}
    real = Real()
    assert LoadTestIdentity(real, LoadTestIdentitySettings.from_environment(env)).fetch(owner) == 'real'
    env['RAVEN_LOAD_TEST_ACTORS_ENABLED'] = 'true'
    identity = LoadTestIdentity(real, LoadTestIdentitySettings.from_environment(env))
    assert identity.fetch_fresh(owner).roles == {'LMS Student','Student','Moderator'}
    assert 'Moderator' not in identity.fetch('s1@load-test.invalid').roles
    assert identity.fetch('moderator@real.example') == 'real'
    with pytest.raises(ValueError, match='load-test.invalid'):
        LoadTestIdentitySettings(enabled=True, courses=frozenset({'anatomy'}), moderators=frozenset({'admin@example.com'}))
