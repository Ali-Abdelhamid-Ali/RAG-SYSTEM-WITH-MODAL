"""Signed retirement controls fail closed without committed College evidence."""
import pytest
from scr.shared.service_auth import ServicePurpose
from . import _harness as h
from . import _journey as j


PATHS = (
    '/v1/admin/oauth-revocations', '/v1/admin/raven-manifest',
    '/v1/admin/raven-removal-receipts', '/v1/admin/retirement-status',
    '/v1/admin/retirement-completions',
)


@pytest.mark.parametrize('path', PATHS)
def test_new_retirement_routes_refuse_wrong_authority_and_unproven_input(start_api, path):
    api = start_api('native')
    payload = {'owner_user_id': h.STUDENT_A}
    for purpose in (None, ServicePurpose.JOBS, ServicePurpose.LIBRARY):
        response = api.call('POST', path, purpose=purpose, owner=h.STUDENT_A if purpose else None,
                            channel=j.CHANNEL_A if purpose is ServicePurpose.JOBS else None,
                            json_body=payload, sign=purpose is not None)
        assert response.status_code == 401
        assert h.STUDENT_A not in response.text
    response = api.call('POST', path, purpose=ServicePurpose.ADMIN, json_body=payload)
    assert response.status_code in (400, 503)
    assert h.STUDENT_A not in response.text


@pytest.mark.parametrize('path', PATHS)
def test_journey_step_exercises_actual_authenticated_route(start_api, path):
    api = start_api('native')
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.STEPS[('POST', path)](ctx)


def test_active_retirement_blocks_signed_job_before_body_validation(start_api, monkeypatch, tmp_path):
    from ._retirement_admission import install_admission
    from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
    from scr.stores.access.retirement_operation import start_retirement
    from ._retirement_admission import SyntheticIdentityClient
    api = start_api('native+library')
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    barrier = api.app.state.retirement_http_barrier
    epoch = job_identity_epoch(SyntheticIdentityClient(), h.STUDENT_A)
    with barrier._factory.begin() as session:
        start_retirement(session, reference='synthetic-event-123', site=h.SITE,
                         owner_user_id=h.STUDENT_A, identity_epoch=epoch)
    response = api.call('POST', '/v1/raven/jobs', purpose=ServicePurpose.JOBS,
        owner=h.STUDENT_A, channel=j.CHANNEL_A, json_body={'owner_user_id': h.STUDENT_A})
    assert response.status_code == 503
    assert response.json()['detail'] == 'identity_unavailable'
    assert h.STUDENT_A not in response.text
