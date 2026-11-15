"""Private mobile requests cannot fall back to unguarded account access."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scr.integrations.assistant_mobile.routes import router
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal
from scr.shared.student_principal import StudentPrincipal


def _client(*, configured):
    app = FastAPI()
    app.state.retirement_http_configured = configured
    service = object.__new__(AssistantMobileService)
    service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1)
    principal = StudentPrincipal(sub='synthetic@example.invalid', role='student', channel='mobile',
                                client_id='test', expires_at=None, identity_epoch='a' * 64)
    service.identify = AsyncMock(return_value=principal)
    service.ask = AsyncMock(return_value={'message': {'data': {}}})
    service.selection_factory = lambda request: None
    app.state.assistant_mobile_service = service
    app.include_router(router)
    return TestClient(app), service


@pytest.mark.parametrize('configured', [False, None])
def test_missing_admission_refuses_before_question_or_body_validation(configured):
    client, service = _client(configured=configured)
    response = client.post('/v1/assistant/ask', content=b'not-json',
                           headers={'authorization': 'Bearer synthetic', 'content-type': 'application/json'})
    assert response.status_code == 503
    service.identify.assert_awaited_once()
    service.ask.assert_not_awaited()


def test_invalid_bearer_remains_unauthorized_before_configuration_refusal():
    client, service = _client(configured=False)
    service.identify.side_effect = MobileRefusal(401, 'Not permitted', reason='token_invalid')
    response = client.post('/v1/assistant/ask', content=b'not-json',
                           headers={'authorization': 'Bearer synthetic'})
    assert response.status_code == 401
    service.ask.assert_not_awaited()


def test_public_status_remains_available_without_private_admission():
    client, service = _client(configured=False)
    service.status = Mock(return_value={'message': {'data': {'assistant_grounded': True}}})
    response = client.get('/v1/assistant/status', headers={'authorization': 'Bearer synthetic'})
    assert response.status_code == 200
    assert response.json()['message']['data']['assistant_grounded'] is True
    service.status.assert_called_once_with()
