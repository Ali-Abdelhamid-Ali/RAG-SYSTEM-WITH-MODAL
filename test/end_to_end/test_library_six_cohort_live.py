"""The retired live v1 cohort workflow cannot be re-enabled by an opt-in flag.

Current authorization and retrieval isolation are exercised by the signed A0
flow and v2 security/tuple tests. No callback-era live service is contacted.
"""

from test.scr.v2_support import World


def test_legacy_six_cohort_routes_are_refused_for_every_owner(monkeypatch):
    monkeypatch.setenv('RAVEN_LIBRARY_SIX_COHORT_LIVE', '1')
    routes = [
        ('GET', '/v1/data/library/tree'),
        ('GET', '/v1/data/my-files?course_ref=course-a'),
        ('GET', '/v1/processes/job-a'),
        ('POST', '/v1/data/documents'),
        ('POST', '/v1/admin/academic-resources'),
        ('PATCH', '/v1/admin/academic-resources/resource-a/publication'),
        ('DELETE', '/v1/data/my-files/resource-a'),
        ('DELETE', '/v1/admin/academic-resources/resource-a'),
    ]
    world = World()
    try:
        for owner in range(6):
            for method, path in routes:
                world.clear_rate()
                response = world.client.request(method, path, headers={'X-Owner-User-Id': f'synthetic-owner-{owner}'})
                assert response.status_code in (404, 410)
                assert response.json()['code'] == 'retired_route'
    finally:
        world.client.close()
        world.engine.dispose()
