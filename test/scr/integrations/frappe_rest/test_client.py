"""``FrappeRestClient``: retry/backoff, circuit breaker, typed errors, parsing, secrecy.

Every request goes through ``httpx.MockTransport``; no socket is opened.  This
file installs no autouse ``httpx.Client.send`` guard, which would replace the
method the mock transport is reached through.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from scr.integrations.frappe_rest.client import CircuitBreaker, FrappeRestClient
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeProtocolError,
    FrappeRateLimited,
    FrappeRequestRejected,
    FrappeUnavailable,
)
from test.scr.integrations.frappe_rest._fake_frappe import (
    ASSISTANT_KEY,
    BEARER,
    SERVICE_KEY,
    STUDENT,
    FakeFrappe,
    settings,
)


def _client(handler, *, sleeps: list[float] | None = None, clock=None, **overrides) -> FrappeRestClient:
    extra = {"clock": clock} if clock is not None else {}
    return FrappeRestClient(
        settings(**overrides),
        assistant_credential=ASSISTANT_KEY,
        service_credential=SERVICE_KEY,
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
        sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
        **extra,
    )


def _counting(*responses: httpx.Response | Exception):
    calls: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


_OK_DOC = httpx.Response(200, json={"data": {"name": "c1"}})


def test_a_get_is_retried_on_5xx_with_exponential_backoff() -> None:
    sleeps: list[float] = []
    handler = _counting(httpx.Response(502), httpx.Response(503), _OK_DOC)
    client = _client(handler, sleeps=sleeps, max_retries=2, backoff_seconds=0.5, backoff_max_seconds=5.0)
    assert client.get_channel("c1") == {"name": "c1"}
    assert len(handler.calls) == 3
    assert sleeps == [0.5, 1.0]


def test_the_backoff_is_capped() -> None:
    sleeps: list[float] = []
    handler = _counting(httpx.Response(500), httpx.Response(500), httpx.Response(500), _OK_DOC)
    client = _client(handler, sleeps=sleeps, max_retries=3, backoff_seconds=2.0, backoff_max_seconds=3.0)
    client.get_channel("c1")
    assert sleeps == [2.0, 3.0, 3.0]


def test_a_get_is_retried_on_a_network_error_then_gives_up_as_unavailable() -> None:
    handler = _counting(httpx.ReadError("boom"))
    client = _client(handler, max_retries=2)
    with pytest.raises(FrappeUnavailable) as caught:
        client.get_channel("c1")
    assert len(handler.calls) == 3
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, FrappeRequestRejected),
        (401, FrappeAuthError),
        (403, FrappePermissionDenied),
        (404, FrappeNotFound),
        (409, FrappeRequestRejected),
        (417, FrappeRequestRejected),
        (429, FrappeRateLimited),
    ],
)
def test_a_4xx_is_typed_and_never_retried(status: int, kind: type[Exception]) -> None:
    handler = _counting(httpx.Response(status, json={"exc_type": "ValidationError", "_server_messages": "[\"x\"]"}))
    client = _client(handler, max_retries=3)
    with pytest.raises(kind) as caught:
        client.get_channel("c1")
    assert len(handler.calls) == 1
    assert caught.value.status == status
    assert caught.value.exc_type == "ValidationError"


def test_429_carries_its_retry_after_and_does_not_open_the_circuit() -> None:
    handler = _counting(httpx.Response(429, headers={"Retry-After": "7"}))
    client = _client(handler, circuit_failure_threshold=1)
    with pytest.raises(FrappeRateLimited) as caught:
        client.get_channel("c1")
    assert caught.value.retry_after_seconds == 7
    assert client.circuit_open is False


def test_a_post_is_not_retried_after_the_request_may_have_reached_frappe() -> None:
    for failure in (httpx.Response(502), httpx.ReadTimeout("slow")):
        handler = _counting(failure)
        with pytest.raises(FrappeUnavailable):
            _client(handler, max_retries=3).send_message("c1", "<p>x</p>")
        assert len(handler.calls) == 1


def test_a_post_is_retried_when_the_connection_was_never_made() -> None:
    handler = _counting(httpx.ConnectError("refused"), httpx.Response(200, json={"message": {"name": "m1"}}))
    assert _client(handler, max_retries=1).send_message("c1", "<p>x</p>")["name"] == "m1"
    assert len(handler.calls) == 2


def test_the_circuit_opens_fails_fast_then_closes_after_a_good_trial() -> None:
    now = [0.0]
    handler = _counting(httpx.Response(500), httpx.Response(500), _OK_DOC)
    client = _client(handler, clock=lambda: now[0], max_retries=0, circuit_failure_threshold=2, circuit_reset_seconds=30.0)
    for _ in range(2):
        with pytest.raises(FrappeUnavailable):
            client.get_channel("c1")
    assert client.circuit_open
    with pytest.raises(FrappeUnavailable, match="circuit is open") as caught:
        client.get_channel("c1")
    assert caught.value.retry_after_seconds >= 1
    assert len(handler.calls) == 2  # failed fast: no request reached Frappe
    now[0] = 31.0
    assert client.get_channel("c1") == {"name": "c1"}
    assert not client.circuit_open


def test_a_failed_half_open_trial_reopens_the_circuit() -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=1, reset_seconds=10.0, clock=lambda: now[0])
    breaker.record_failure()
    now[0] = 11.0
    breaker.before_call()  # the one trial
    with pytest.raises(FrappeUnavailable):
        breaker.before_call()  # a second caller while the trial runs
    breaker.record_failure()
    assert breaker.is_open
    with pytest.raises(FrappeUnavailable):
        breaker.before_call()


def test_list_documents_sends_frappe_json_filters_and_parses_rows() -> None:
    fake = FakeFrappe()
    fake.put("LMS Enrollment", {"name": "e1", "member": STUDENT, "course": "anatomy", "progress": 10})
    fake.put("LMS Enrollment", {"name": "e2", "member": "x@example.invalid", "course": "other", "progress": 0})
    rows = fake.client().list_enrollments(STUDENT)
    assert rows == [{"course": "anatomy", "progress": 10}]
    params = fake.requests[0].url.params
    assert json.loads(params["filters"]) == [["member", "=", STUDENT]]
    assert json.loads(params["fields"]) == ["course", "progress"]
    assert params["limit_page_length"] == "500"
    assert fake.requests[0].headers["authorization"] == SERVICE_KEY.authorization()


def test_the_doctype_and_name_are_path_encoded() -> None:
    handler = _counting(_OK_DOC)
    _client(handler).get_message("a/b c")
    assert handler.calls[0].url.raw_path.decode().startswith("/api/resource/Raven%20Message/a%2Fb%20c")


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", json.dumps({"data": [1]}).encode(), json.dumps({"message": "x"}).encode()],
)
def test_a_2xx_outside_the_documented_shape_is_a_protocol_error(body: bytes) -> None:
    handler = _counting(httpx.Response(200, content=body))
    client = _client(handler)
    with pytest.raises(FrappeProtocolError):
        client.get_channel("c1") if body != json.dumps({"data": [1]}).encode() else client.list_enrollments(STUDENT)


def test_a_body_over_its_limit_is_refused_while_it_is_read() -> None:
    handler = _counting(httpx.Response(200, content=b"\x89PNG" + b"0" * 70_000))
    client = _client(handler, max_file_bytes=1024)
    with pytest.raises(FrappeProtocolError, match="byte limit"):
        client.download_file("/private/files/big.png")


@pytest.mark.parametrize(
    "url", ["https://evil.invalid/private/files/a.png", "/private/files/../site_config.json", "/api/method/x", "/files/a.png?x=1"]
)
def test_download_file_accepts_only_site_file_paths(url: str) -> None:
    with pytest.raises(ValueError):
        _client(_counting(_OK_DOC)).download_file(url)


def test_get_logged_user_uses_the_callers_bearer_and_not_an_api_key() -> None:
    fake = FakeFrappe()
    client = fake.client()
    assert client.get_logged_user(BEARER) == STUDENT
    assert fake.requests[0].headers["authorization"] == f"Bearer {BEARER}"
    with pytest.raises(FrappeAuthError):
        client.get_logged_user("wrong-token")


def test_get_logged_user_refuses_guest() -> None:
    handler = _counting(httpx.Response(200, json={"message": "Guest"}))
    with pytest.raises(FrappeAuthError):
        _client(handler).get_logged_user(BEARER)


def test_no_secret_reaches_an_error_a_repr_or_a_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    secrets = (ASSISTANT_KEY.api_secret, SERVICE_KEY.api_secret, ASSISTANT_KEY.api_key, BEARER)
    client = _client(_counting(httpx.Response(401, json={"exc_type": "AuthenticationError"})))
    rendered = [repr(client)]
    for call in (lambda: client.get_channel("c1"), lambda: client.get_logged_user(BEARER)):
        with pytest.raises(FrappeAuthError) as caught:
            call()
        rendered += [str(caught.value), repr(caught.value), repr(vars(caught.value))]
    failing = _client(_counting(httpx.ConnectError(f"token {ASSISTANT_KEY.api_secret}")), max_retries=0)
    with pytest.raises(FrappeUnavailable) as unavailable:
        failing.get_channel("c1")
    rendered += [str(unavailable.value), repr(unavailable.value.__cause__), repr(unavailable.value.__context__)]
    rendered.append(caplog.text)
    for text in rendered:
        for secret in secrets:
            assert secret not in text


def test_an_injected_client_that_follows_redirects_is_refused() -> None:
    with pytest.raises(ValueError, match="redirect"):
        FrappeRestClient(
            settings(),
            assistant_credential=ASSISTANT_KEY,
            service_credential=SERVICE_KEY,
            http_client=httpx.Client(follow_redirects=True),
        )


def test_send_and_edit_use_the_assistant_account_and_the_documented_bodies() -> None:
    fake = FakeFrappe()
    fake.put("Raven Message", {"name": "m0", "channel_id": "c1", "text": "<p>old</p>"})
    client = fake.client()
    sent = client.send_message("c1", "<p>hi</p>", linked_message="m0", json_content={"k": "v"})
    assert sent["name"] == "reply-1"
    body = json.loads(fake.requests[0].content)
    assert body == {
        "channel_id": "c1",
        "text": "<p>hi</p>",
        "is_reply": 1,
        "linked_message": "m0",
        "json_content": {"k": "v"},
        "send_silently": 0,
    }
    edited = client.edit_message("m0", "<p>new</p>")
    assert edited["text"] == "<p>new</p>"
    assert fake.requests[1].method == "PUT"
    assert json.loads(fake.requests[1].content) == {"text": "<p>new</p>"}
    assert all(r.headers["authorization"] == ASSISTANT_KEY.authorization() for r in fake.requests)


# -- introspect_token (mobile auth hardening, 2026-11-02) ---------------------------

_INTROSPECTED = {
    "client_id": "eye_college_mobile", "trusted_client": 0, "active": True, "exp": 1_800_003_600,
    "scope": "all openid", "sub": "abc", "email": STUDENT, "name": "A Student", "roles": ["Student"],
}


def test_introspect_token_posts_the_form_without_any_credential() -> None:
    from urllib.parse import parse_qs

    handler = _counting(httpx.Response(200, json=_INTROSPECTED))
    result = _client(handler).introspect_token(BEARER)
    request = handler.calls[0]
    assert (request.method, request.url.path) == ("POST", "/api/method/frappe.integrations.oauth2.introspect_token")
    assert "authorization" not in request.headers
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(request.content.decode()) == {"token": [BEARER], "token_type_hint": ["access_token"]}
    assert BEARER not in str(request.url)
    assert (result.active, result.client_id, result.exp, result.email) == (True, "eye_college_mobile", 1_800_003_600, STUDENT)
    # Only the fields the check needs are kept (no name, roles or picture).
    assert set(type(result).model_fields) == {"active", "client_id", "exp", "scope", "email"}
    with pytest.raises(Exception):
        result.active = False  # frozen


def test_an_unknown_token_introspects_inactive() -> None:
    result = _client(_counting(httpx.Response(200, json={"active": False}))).introspect_token(BEARER)
    assert result.active is False and result.client_id is None and result.exp is None


def test_a_whole_float_exp_is_accepted_and_the_message_envelope_too() -> None:
    body = {"message": {**_INTROSPECTED, "exp": 1_800_003_600.0}}
    assert _client(_counting(httpx.Response(200, json=body))).introspect_token(BEARER).exp == 1_800_003_600


@pytest.mark.parametrize("body", [
    {"active": "true"}, {"active": 1}, {"active": True, "exp": "soon"}, {"active": True, "exp": True},
    {"active": True, "exp": 1.5}, {"active": True, "client_id": 7}, {"active": True, "email": ""}, {},
])
def test_a_malformed_introspection_is_a_protocol_error_without_its_values(body) -> None:
    with pytest.raises(FrappeProtocolError) as caught:
        _client(_counting(httpx.Response(200, json=body))).introspect_token(BEARER)
    assert str(caught.value) == "Frappe introspection response is invalid"


def test_introspection_is_retried_on_5xx_and_trips_the_breaker_like_a_read() -> None:
    sleeps: list[float] = []
    handler = _counting(httpx.Response(502), httpx.Response(200, json=_INTROSPECTED))
    assert _client(handler, sleeps=sleeps, max_retries=1).introspect_token(BEARER).active is True
    assert len(handler.calls) == 2
    with pytest.raises(FrappeUnavailable):
        _client(_counting(httpx.ReadTimeout("slow")), max_retries=0).introspect_token(BEARER)


@pytest.mark.parametrize("token", ["", "a b", "tab\tbed"])
def test_a_malformed_token_is_never_sent(token) -> None:
    handler = _counting(httpx.Response(200, json=_INTROSPECTED))
    with pytest.raises(FrappeAuthError):
        _client(handler).introspect_token(token)
    assert handler.calls == []


def test_a_token_check_client_reads_no_key_file_and_sends_no_api_key() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if request.url.path.endswith("introspect_token"):
            return httpx.Response(200, json={"active": False})
        return httpx.Response(200, json={"message": "student01@example.com"})

    client = FrappeRestClient.for_token_checks(
        "https://site.example", http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert client.introspect_token("t0k3n").active is False
    assert client.get_logged_user("t0k3n") == "student01@example.com"
    assert seen == [None, "Bearer t0k3n"]


# -- W6 (2026-11-05): the assistant's DM threads -------------------------------------


def test_dm_threads_are_listed_with_raven_get_all_threads_and_members_read_per_thread() -> None:
    handler = _counting(httpx.Response(200, json={"message": [{"name": "t1", "is_dm_thread": 1}]}))
    rows = _client(handler).list_dm_threads(limit=50, start_after=100)
    [request] = handler.calls  # type: ignore[attr-defined]
    assert rows == [{"name": "t1", "is_dm_thread": 1}] and request.method == "GET"
    assert request.url.path == "/api/method/raven.api.threads.get_all_threads"
    assert dict(request.url.params) == {"is_ai_thread": "0", "start_after": "100", "limit": "50",
                                        "fetch_members": "false"}
    assert request.headers["authorization"] == ASSISTANT_KEY.authorization()
    members = _counting(httpx.Response(200, json={"message": {"members": {STUDENT: {}, "bot@x": {}},
                                                              "message_count": 2}}))
    assert _client(members).thread_members("t1") == frozenset({STUDENT, "bot@x"})


@pytest.mark.parametrize("body", [{"message": {"not": "a list"}}, {"message": [{"name": "t"}] * 3},
                                  {"message": [1]}])
def test_a_thread_listing_outside_the_documented_shape_is_a_protocol_error(body) -> None:
    with pytest.raises(FrappeProtocolError):
        _client(_counting(httpx.Response(200, json=body))).list_dm_threads(limit=2)
    with pytest.raises(FrappeProtocolError):
        _client(_counting(httpx.Response(200, json={"message": {"members": ["a"]}}))).thread_members("t1")


def test_create_thread_posts_once_as_the_assistant_and_returns_the_thread() -> None:
    """2026-11-09: ``raven.api.threads.create_thread`` names the thread after its root message."""
    handler = _counting(httpx.Response(200, json={"message": {"channel_id": "dm", "thread_id": "m1"}}))
    assert _client(handler).create_thread("m1") == "m1"
    [request] = handler.calls  # type: ignore[attr-defined]
    assert (request.method, request.url.path) == ("POST", "/api/method/raven.api.threads.create_thread")
    assert json.loads(request.content) == {"message_id": "m1"}
    assert request.headers["authorization"] == ASSISTANT_KEY.authorization()
    # A server error is not retried: a second create of the same message is a duplicate.
    failing = _counting(httpx.Response(502, json={}))
    with pytest.raises(FrappeUnavailable):
        _client(failing).create_thread("m1")
    assert len(failing.calls) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize("body", [{"message": {"thread_id": "other"}}, {"message": "m1"}, {}])
def test_a_create_thread_answer_for_another_message_is_a_protocol_error(body) -> None:
    with pytest.raises(FrappeProtocolError):
        _client(_counting(httpx.Response(200, json=body))).create_thread("m1")
