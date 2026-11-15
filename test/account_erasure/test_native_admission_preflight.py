"""Missing worker admission must not accept or prepare a native question."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from scr.integrations.frappe_rest.inbox_runtime import NativeJobInboxAcceptor, build_raven_inbox
from scr.integrations.raven_chat_service import accept_native_job


@pytest.mark.parametrize("configured,barrier,provider", [
    (False, None, None),
    (True, None, Mock(account_evidence=Mock())),
    (True, Mock(acquire_worker=Mock()), None),
])
def test_native_accept_refuses_missing_barrier_before_lifecycle(configured, barrier, provider):
    lifecycle = Mock()
    app = SimpleNamespace(state=SimpleNamespace(retirement_http_configured=configured,
        retirement_http_barrier=barrier, account_epoch_evidence=provider, raven_native_job_lifecycle=lifecycle))
    with patch("scr.integrations.raven_chat_service.RavenJobRequest.model_validate", return_value=Mock()):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(accept_native_job({}, SimpleNamespace(app=app)))
    assert (caught.value.status_code, caught.value.detail) == (503, "identity_unavailable")
    lifecycle.resolve_question.assert_not_called()


def test_inbox_refuses_unconfigured_before_thread_seed():
    app = SimpleNamespace(state=SimpleNamespace(retirement_http_configured=False))
    question = SimpleNamespace(parent_channel_id="parent")
    with patch("scr.integrations.frappe_rest.inbox_runtime._seed_thread_courses", new_callable=AsyncMock) as seed:
        result = asyncio.run(NativeJobInboxAcceptor(app).accept(question))
    assert (result.outcome, result.reason) == ("retry", "identity_unavailable")
    seed.assert_not_awaited()


def test_inbox_builder_refuses_unconfigured_before_client():
    app = SimpleNamespace(state=SimpleNamespace(retirement_http_configured=False,
        raven_chat_settings=object(), raven_chat_session_factory=Mock()))
    integration = SimpleNamespace(mode="rest", rest_client=Mock())
    with pytest.raises(RuntimeError, match="inbox identity admission unavailable"):
        build_raven_inbox(app, integration=integration, settings=object())
    integration.rest_client.assert_not_called()
