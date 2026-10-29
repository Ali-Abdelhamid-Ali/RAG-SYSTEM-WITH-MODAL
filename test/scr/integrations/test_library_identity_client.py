"""The signed HTTP identity contract, and its fail-closed failure policy.

Every client here is driven through ``httpx.MockTransport``, so this file must
not install the autouse ``httpx.Client.send`` -> ``pytest.fail`` guard that
``test_library_access.py`` uses: the guard would replace the very method
``MockTransport`` is reached through.  No socket is opened -- ``pytest.ini``
runs with ``--disable-socket`` and every transport here is in-process.
"""

from __future__ import annotations

import json

import httpx
import pytest

from scr.integrations.library_access import (
    LIBRARY_IDENTITY_METHOD_PATH,
    LibraryIdentityDenied,
    LibraryIdentityUnavailable,
    RavenLibraryIdentityClient,
    RavenLibraryIdentitySettings,
)
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose

_OWNER = "student@example.invalid"
_SITE = "raven.localhost"
_URL = f"https://raven.example.invalid{LIBRARY_IDENTITY_METHOD_PATH}"
_BODY = {
    "lms_access_contract": "lms-access-v1",
    "owner_user_id": _OWNER,
    "enabled": True,
    "has_student_record": True,
    "roles": ["Student"],
    "program": "طب الأسنان السريري المتقدم",
    "course_source_ids": ["anatomy-101"],
}


def _signed_settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-api.localhost",
        keys=(
            ServiceKey(
                key_id="native-read-a",
                purpose=ServicePurpose.NATIVE_READ,
                site=_SITE,
                secret=b"n" * 32,
            ),
        ),
        replay_redis_url="redis://localhost:6379/9",
        allow_insecure_same_host_http=True,
    )


def _settings(**overrides: object) -> RavenLibraryIdentitySettings:
    base: dict[str, object] = {
        "identity_url": _URL,
        "site": _SITE,
        "service_auth_settings": _signed_settings(),
        "cache_seconds": 0.0,
    }
    base.update(overrides)
    return RavenLibraryIdentitySettings(**base)  # type: ignore[arg-type]


def _client(handler, **overrides: object) -> RavenLibraryIdentityClient:
    return RavenLibraryIdentityClient(
        _settings(**overrides),
        client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
    )


def _ok(payload: dict[str, object] | None = None, *, wrap: bool = True):
    body = dict(_BODY) if payload is None else payload
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(200, json={"message": body} if wrap else body)

    handler.recorded = recorded  # type: ignore[attr-defined]
    return handler


def test_one_signed_post_resolves_identity_without_a_channel_claim() -> None:
    handler = _ok()

    evidence = _client(handler).fetch(_OWNER)

    assert evidence.owner_user_id == _OWNER
    assert evidence.enabled is True
    assert evidence.has_student_record is True
    assert evidence.roles == frozenset({"Student"})
    assert evidence.course_source_ids == frozenset({"anatomy-101"})

    request = handler.recorded[0]  # type: ignore[attr-defined]
    assert request.method == "POST"
    assert str(request.url) == _URL
    assert json.loads(request.content.decode("utf-8")) == {"owner_user_id": _OWNER, "lms_access_contract": "lms-access-v1"}
    # RFC 9421: the signature covers the request target and the body.
    assert "signature" in request.headers and "signature-input" in request.headers
    assert "content-digest" in request.headers
    # Identity resolution has no channel, so the channel routing claim is
    # absent.  The owner is still bound -- by the claim and by the digest.
    assert request.headers.get("x-raven-channel-id", "") in {"", "-"}


def test_a_redirect_is_never_followed_because_it_would_void_the_signature() -> None:
    """A 308 arrives with a signature over the *old* target and cannot verify."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(308, headers={"location": _URL + "/"})

    client = _client(handler)
    assert client._client.follow_redirects is False
    with pytest.raises(LibraryIdentityUnavailable):
        client.fetch(_OWNER)


@pytest.mark.parametrize("status", [401, 403])
def test_an_explicit_refusal_denies(status: int) -> None:
    with pytest.raises(LibraryIdentityDenied):
        _client(lambda _request: httpx.Response(status, json={})).fetch(_OWNER)


@pytest.mark.parametrize("status", [400, 404, 409, 429, 500, 503])
def test_every_other_status_fails_closed_as_unavailable(status: int) -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _client(lambda _request: httpx.Response(status, json={})).fetch(_OWNER)


def test_an_unreachable_bridge_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(LibraryIdentityUnavailable):
        _client(handler).fetch(_OWNER)


def test_a_bridge_that_times_out_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LibraryIdentityUnavailable):
        _client(handler).fetch(_OWNER)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {**_BODY, "enabled": "1"},
        {**_BODY, "enabled": 1},
        *[{**_BODY, "has_student_record": value} for value in (None, 0, 1, "true", "false", [], {})],
        {**_BODY, "roles": "Student"},
        {**_BODY, "roles": [1]},
        {**_BODY, "roles": ["ok" for _ in range(65)]},
        {**_BODY, "course_source_ids": "anatomy-101"},
        {**_BODY, "course_source_ids": [None]},
        {**_BODY, "course_source_ids": [f"c{index}" for index in range(513)]},
        {**_BODY, "program": 7},
        {k: v for k, v in _BODY.items() if k != "enabled"},
        {k: v for k, v in _BODY.items() if k != "roles"},
    ],
)
def test_an_unexpected_response_shape_fails_closed(payload: dict[str, object]) -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _client(_ok(payload)).fetch(_OWNER)


@pytest.mark.parametrize("body", ["not json", "[]", '"text"', "null"])
def test_a_non_object_response_fails_closed(body: str) -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _client(lambda _request: httpx.Response(200, content=body.encode("utf-8"))).fetch(_OWNER)


def test_an_unwrapped_frappe_body_is_accepted_like_a_wrapped_one() -> None:
    evidence = _client(_ok(wrap=False)).fetch(_OWNER)

    assert evidence.roles == frozenset({"Student"})


def test_old_bridge_missing_student_evidence_stays_unknown() -> None:
    payload = {key: value for key, value in _BODY.items() if key != "has_student_record"}
    assert _client(_ok(payload)).fetch(_OWNER).has_student_record is None


def test_negative_student_record_evidence_is_preserved() -> None:
    assert _client(_ok({**_BODY, "has_student_record": False})).fetch(_OWNER).has_student_record is False


def test_an_additive_unknown_key_does_not_blank_the_library() -> None:
    """Several response validators here discard a payload on any extra key.

    That freezes those bodies: a bridge release that adds a field makes the UI
    render nothing with no error.  Copying that rule onto an *authorization*
    input would turn an additive, backwards-compatible bridge release into a
    library-wide outage, so unknown keys are ignored while every key that is
    used stays strictly type-checked.
    """

    evidence = _client(_ok({**_BODY, "future_field": {"nested": [1, 2, 3]}})).fetch(_OWNER)

    assert evidence.roles == frozenset({"Student"})


@pytest.mark.parametrize(
    "owner",
    [
        "student@example.invalid ",
        " student@example.invalid",
        "other@example.invalid",
        "",
        None,
        42,
    ],
)
def test_a_response_owner_that_is_not_exactly_the_requested_identity_denies(owner: object) -> None:
    """The identity that comes back over HTTP passes the shape validator too.

    ``utf8mb4_unicode_ci`` ignores trailing spaces, so ``"student "`` and
    ``"student"`` are one identity to every index and ``WHERE`` clause on the
    stored column and two different strings to Python.  A response that
    differs from the request by a space is therefore not a near-match to
    accept; it is a different value that would index as the same row.
    """

    with pytest.raises(LibraryIdentityDenied):
        _client(_ok({**_BODY, "owner_user_id": owner})).fetch(_OWNER)


def test_a_positive_result_is_cached_for_its_ttl_and_then_refetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _ok()
    client = _client(handler, cache_seconds=30.0)
    now = [1_000.0]
    monkeypatch.setattr("scr.integrations.library_access.monotonic", lambda: now[0])

    assert client.fetch(_OWNER).roles == frozenset({"Student"})
    assert client.fetch(_OWNER).roles == frozenset({"Student"})
    assert len(handler.recorded) == 1  # type: ignore[attr-defined]

    now[0] += 31.0
    assert client.fetch(_OWNER).roles == frozenset({"Student"})
    assert len(handler.recorded) == 2  # type: ignore[attr-defined]


def test_a_zero_ttl_pays_a_round_trip_per_resolution() -> None:
    handler = _ok()
    client = _client(handler, cache_seconds=0.0)

    client.fetch(_OWNER)
    client.fetch(_OWNER)

    assert len(handler.recorded) == 2  # type: ignore[attr-defined]


def test_an_expired_entry_is_never_served_when_raven_becomes_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is deliberately no stale-while-error path: expiry denies."""

    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"message": _BODY})

    client = _client(handler, cache_seconds=5.0)
    now = [1_000.0]
    monkeypatch.setattr("scr.integrations.library_access.monotonic", lambda: now[0])

    assert client.fetch(_OWNER).enabled is True
    now[0] += 6.0
    state["fail"] = True
    with pytest.raises(LibraryIdentityUnavailable):
        client.fetch(_OWNER)


def test_a_failure_is_not_cached_so_recovery_is_immediate() -> None:
    state = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"message": _BODY})

    client = _client(handler, cache_seconds=30.0)
    with pytest.raises(LibraryIdentityUnavailable):
        client.fetch(_OWNER)
    state["fail"] = False
    assert client.fetch(_OWNER).enabled is True


def test_a_denial_is_not_cached_so_a_new_enrollment_is_not_locked_out() -> None:
    state = {"deny": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["deny"]:
            return httpx.Response(403, json={})
        return httpx.Response(200, json={"message": _BODY})

    client = _client(handler, cache_seconds=30.0)
    with pytest.raises(LibraryIdentityDenied):
        client.fetch(_OWNER)
    state["deny"] = False
    assert client.fetch(_OWNER).enabled is True


def test_the_cache_is_bounded_so_one_process_cannot_grow_it_without_limit() -> None:
    handler = _ok()
    client = _client(handler, cache_seconds=300.0)

    def respond(request: httpx.Request) -> httpx.Response:
        owner = json.loads(request.content.decode("utf-8"))["owner_user_id"]
        return httpx.Response(200, json={"message": {**_BODY, "owner_user_id": owner}})

    client._client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False)
    for index in range(600):
        client.fetch(f"student-{index}@example.invalid")

    assert len(client._cache._entries) <= 512


def test_signing_failure_fails_closed_rather_than_sending_an_unsigned_request() -> None:
    settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-api.localhost",
        keys=(),
        replay_redis_url="redis://localhost:6379/9",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("an unsigned identity request must never be sent")

    with pytest.raises(LibraryIdentityUnavailable):
        _client(handler, service_auth_settings=settings).fetch(_OWNER)


def test_an_unconfigured_signer_outside_development_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RAVEN_LEGACY_SERVICE_AUTH_ENABLED", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("an unauthenticated identity request must never be sent")

    with pytest.raises(LibraryIdentityUnavailable):
        _client(handler, service_auth_settings=None).fetch(_OWNER)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH,
        "https://raven.example.invalid/api/method/raven_chat_bridge.native_reader.library_identit",
        "https://raven.example.invalid/api/method/raven_chat_bridge.events.deliver_job_result",
        "https://user:pass@raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH,
        "https://raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH + "?x=1",
        "https://raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH + "#f",
    ],
)
def test_the_identity_url_must_name_the_whitelisted_method_over_tls(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", _SITE)
    monkeypatch.setenv("RAVEN_LIBRARY_IDENTITY_URL", url)

    with pytest.raises(RuntimeError):
        RavenLibraryIdentitySettings.from_environment(service_auth_settings=_signed_settings())


def test_the_private_compose_service_may_use_plain_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", _SITE)
    monkeypatch.setenv(
        "RAVEN_LIBRARY_IDENTITY_URL", "http://raven-bridge" + LIBRARY_IDENTITY_METHOD_PATH
    )
    monkeypatch.setenv("RAVEN_BRIDGE_CALLBACK_HOST", "raven.localhost")
    monkeypatch.setenv("RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS", "15")

    settings = RavenLibraryIdentitySettings.from_environment(
        service_auth_settings=_signed_settings()
    )

    assert settings.bridge_host == "raven.localhost"
    assert settings.cache_seconds == 15.0


@pytest.mark.parametrize("value", ["-1", "301", "abc"])
def test_an_out_of_range_cache_ttl_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", _SITE)
    monkeypatch.setenv("RAVEN_LIBRARY_IDENTITY_URL", _URL)
    monkeypatch.setenv("RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS", value)

    with pytest.raises(RuntimeError, match="CACHE_SECONDS"):
        RavenLibraryIdentitySettings.from_environment(service_auth_settings=_signed_settings())


# --- M13, T5: ``lms_course_ids`` (the bridge's LMS Enrollment courses) -------


def test_a_bridge_older_than_t5_omits_lms_course_ids_and_reads_as_no_lms_enrolment() -> None:
    assert "lms_course_ids" not in _BODY

    evidence = _client(_ok()).fetch(_OWNER)

    assert evidence.lms_course_ids == frozenset()
    assert evidence.course_source_ids == frozenset({"anatomy-101"})


def test_lms_course_ids_are_parsed_when_the_bridge_sends_them() -> None:
    body = {**_BODY, "course_source_ids": [], "program": None, "lms_course_ids": ["OPH-101", "طب العيون"]}

    evidence = _client(_ok(body)).fetch(_OWNER)

    assert evidence.lms_course_ids == frozenset({"OPH-101", "طب العيون"})
    assert evidence.course_source_ids == frozenset()


def test_an_explicit_null_lms_course_ids_is_a_broken_contract_not_an_old_bridge() -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _client(_ok({**_BODY, "lms_course_ids": None})).fetch(_OWNER)


# Invisible and control characters are built with ``chr`` so the corpus is
# exactly what it says whatever an editor does to escapes.
_NBSP, _ZWSP, _SHY, _RLO, _BOM, _LRI, _NEL = (chr(code) for code in (0xA0, 0x200B, 0xAD, 0x202E, 0xFEFF, 0x2066, 0x85))
_LMS_ID_CORPUS: list[object] = [
    [],
    ["OPH-101"],
    ["a"],
    ["x" * 140],
    ["x" * 141],
    ["طب الأسنان السريري"],
    ["inner space ok"],
    ["OPH-101", "OPH-101"],
    ["OPH-101", "OPH-102"],
    [f"c{index}" for index in range(512)],
    [f"c{index}" for index in range(513)],
    [""],
    [" OPH"],
    ["OPH "],
    ["OPH" + _NBSP],
    ["\tOPH"],
    ["OP\nH"],
    ["OPH\n"],
    ["OP" + _ZWSP + "H"],
    ["OP" + _SHY + "H"],
    ["OP" + _RLO + "H"],
    [_BOM + "OPH"],
    ["OP" + _LRI + "H"],
    ["OP" + chr(0x7F) + "H"],
    ["OP" + _NEL + "H"],
    [None],
    [7],
    [["OPH"]],
    "OPH-101",
    None,
    7,
    {"OPH-101": True},
]


@pytest.mark.parametrize("value", _LMS_ID_CORPUS, ids=[str(index) for index in range(len(_LMS_ID_CORPUS))])
def test_lms_course_ids_accept_exactly_what_the_lms_identity_extension_accepts(value: object) -> None:
    """The parser mirrors ``LmsIdentityExtension`` (``library`` may not import ``raven``).

    Every value the contract model refuses is refused here as an unavailable
    identity source -- the bridge broke its contract -- and every value it
    accepts is accepted with the same names.
    """

    from pydantic import ValidationError

    from scr.integrations.lms_contract import LmsIdentityExtension

    try:
        expected = frozenset(LmsIdentityExtension.model_validate({"lms_course_ids": value}).lms_course_ids)
    except ValidationError:
        expected = None
    if isinstance(value, dict):
        # Pydantic would iterate a mapping into its keys; JSON never carries
        # a mapping where a list belongs, and the parser refuses it.
        expected = None

    body = {**_BODY, "lms_course_ids": value}
    if expected is None:
        with pytest.raises(LibraryIdentityUnavailable):
            _client(_ok(body)).fetch(_OWNER)
    else:
        assert _client(_ok(body)).fetch(_OWNER).lms_course_ids == expected


def test_the_lms_course_id_mirror_has_the_contract_pattern_and_bounds() -> None:
    import scr.integrations.library_access as access
    from scr.integrations import lms_contract

    assert access._LMS_NAME_PATTERN == lms_contract._TEXT_PATTERN
    assert access._MAX_LMS_NAME_LENGTH == lms_contract.MAX_LMS_NAME_LENGTH
    assert access._MAX_LMS_COURSE_IDS == lms_contract.MAX_LMS_COURSE_IDS
