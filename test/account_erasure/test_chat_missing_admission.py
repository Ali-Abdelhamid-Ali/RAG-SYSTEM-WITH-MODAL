"""Authenticated chat requests require identity admission before private access."""
import asyncio
from uuid import uuid4
import pytest
from fastapi import HTTPException
from scr.integrations.chat_access import ChatBearerGateMiddleware, resolve_chat_access
from scr.shared.service_auth import ServicePrincipal, ServicePurpose
from test.scr.integrations.test_chat_bearer_auth import _Authenticator, _app_state, _call
from test.scr.integrations.test_chat_access import _signed_request


@pytest.mark.parametrize('configured', [None, False])
def test_bearer_missing_admission_refuses_after_authentication(configured):
    auth = _Authenticator()
    state = _app_state(bearer=True, authenticator=auth)
    state.retirement_http_configured = configured
    state.retirement_http_barrier = None
    status, _, reached, _ = _call(ChatBearerGateMiddleware, state, headers={'authorization': 'Bearer valid'})
    assert auth.tokens == ['valid']
    assert status == 503 and reached == []


@pytest.mark.parametrize('configured', [None, False])
def test_signed_missing_admission_refuses_before_private_access(configured):
    ident = uuid4()
    principal = ServicePrincipal(key_id='metadata-a', purpose=ServicePurpose.CHAT_METADATA,
        site='raven.localhost', owner_user_id='student-a', channel_id='channel-a')
    request = _signed_request(principal=principal, chat_id=ident, mapped_chat_id=ident)
    request.app.state.retirement_http_configured = configured
    request.app.state.retirement_http_barrier = None
    with pytest.raises(HTTPException) as raised:
        asyncio.run(resolve_chat_access(request, ident, state_changing=False))
    assert raised.value.status_code == 503


def test_valid_configured_bearer_uses_actual_identity_barrier(tmp_path):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
    from scr.DB.models.retirement_completion import RetirementCompletion
    from scr.integrations.chat_access import CHAT_BEARER_AUTHENTICATOR_STATE
    from scr.integrations.service_auth import CHAT_BEARER_AUTH_STATE
    from scr.integrations.retirement_http_barrier import RetirementHttpAdmission, RetirementHttpBarrierMiddleware
    from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier

    engine = create_engine('sqlite:///' + str(tmp_path / 'db'))
    @event.listens_for(engine, 'connect')
    def collation(conn, _):
        conn.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
    for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion):
        model.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    class Auth(_Authenticator):
        async def principal_for_token(self, token, *, client_ip):
            owner = await self.owner_for_token(token, client_ip=client_ip)
            return SimpleNamespace(sub=owner, identity_epoch='a' * 64)
    app = FastAPI()
    app.state.retirement_http_configured = True
    app.state.retirement_http_barrier = RetirementWorkerBarrier(str(tmp_path), factory)
    app.state.retirement_http_admission = RetirementHttpAdmission()
    app.state.raven_chat_settings = SimpleNamespace(site='synthetic.test')
    app.state.raven_chat_session_factory = factory
    setattr(app.state, CHAT_BEARER_AUTH_STATE, True)
    setattr(app.state, CHAT_BEARER_AUTHENTICATOR_STATE, Auth())
    @app.get('/v1/chats')
    def endpoint():
        # This private query is reached only after the real barrier recorded the subject.
        with factory() as session:
            assert session.get(IdentityRetirementSubject, ('synthetic.test', 'student@example.invalid')) is not None
        return {'ok': True}
    app.add_middleware(ChatBearerGateMiddleware)
    app.add_middleware(RetirementHttpBarrierMiddleware)
    try:
        assert TestClient(app).get('/v1/chats', headers={'authorization': 'Bearer valid'}).status_code == 200
        with factory() as session:
            assert session.get(IdentityRetirementSubject, ('synthetic.test', 'student@example.invalid')) is not None
    finally:
        engine.dispose()
