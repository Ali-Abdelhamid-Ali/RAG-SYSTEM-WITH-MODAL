"""``RAVEN_INTEGRATION_MODE``: the composition root picks the adapters, legacy by default."""

from __future__ import annotations

import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scr.integrations.assistant_mobile.channel import MobileChannelDeliveryRouter, MobileChannelHistoryRouter

import scr.integrations.frappe_rest.composition as composition
from scr.shared.bidi import BidiSettings
from scr.integrations.frappe_rest.composition import (
    RavenIntegration,
    RestLibraryIdentityClient,
    raven_integration_for,
    raven_integration_from_environment,
)
from scr.integrations.frappe_rest.identity import FrappeRestStudentDirectory
from scr.integrations.frappe_rest.raven_source import RestNativeRavenRuntimePorts
from scr.integrations.frappe_rest.settings import FrappeRestSettingsError
from scr.integrations.library_access import (
    LibraryIdentityDenied,
    LibraryIdentityEvidence,
    LibraryIdentityUnavailable,
    RavenLibraryIdentityResolver,
    initialize_isolated_library_runtime,
)
from test.scr.integrations.frappe_rest._fake_frappe import STUDENT, FakeFrappe


def _rest_environment(tmp_path: Path) -> dict[str, str]:
    files = {}
    for name in ("assistant", "service"):
        path = tmp_path / f"{name}.key"
        path.write_text(f"{name}key:{name}secret\n", encoding="utf-8")
        os.chmod(path, 0o600)
        files[name] = str(path)
    return {
        "RAVEN_INTEGRATION_MODE": "rest",
        "FRAPPE_REST_BASE_URL": "https://motc.example.invalid",
        "FRAPPE_REST_ASSISTANT_KEY_FILE": files["assistant"],
        "FRAPPE_REST_SERVICE_KEY_FILE": files["service"],
        "FRAPPE_REST_ASSISTANT_USER": "assistant@example.invalid",
    }


def test_the_legacy_bridge_mode_builds_the_bridge_ports_exactly_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(composition, "build_native_raven_runtime_ports", lambda **kwargs: calls.append(kwargs) or "legacy")
    # WS4: ``rest`` is the default, so the bridge mode is named explicitly.
    integration = raven_integration_from_environment({"RAVEN_INTEGRATION_MODE": "legacy_bridge"})
    assert integration.mode == "legacy_bridge"
    assert integration.native_ports(site="raven.localhost", service_auth_settings="auth") == "legacy"
    assert calls == [{"site": "raven.localhost", "service_auth_settings": "auth"}]
    with pytest.raises(RuntimeError, match="rest mode"):
        integration.library_identity_client()


def test_rest_mode_reads_its_settings_once_and_shares_one_client(tmp_path: Path) -> None:
    integration = raven_integration_from_environment(_rest_environment(tmp_path))
    assert integration.mode == "rest"
    ports = integration.native_ports(site="raven.localhost")
    assert isinstance(ports, RestNativeRavenRuntimePorts)
    # WS3: the dispatcher's ports (with a session factory) route mobile history to the ledger.
    routed = integration.native_ports(site="raven.localhost", session_factory=lambda: None)
    assert isinstance(routed.history_provider, MobileChannelHistoryRouter)
    assert routed.history_provider._raven.__class__ is ports.history_provider.__class__
    assert integration.rest_client() is integration.rest_client()
    identity = integration.library_identity_client()
    assert isinstance(identity, RestLibraryIdentityClient)
    integration.close()


def test_rest_mode_with_a_missing_setting_refuses_at_startup(tmp_path: Path) -> None:
    env = _rest_environment(tmp_path)
    del env["FRAPPE_REST_BASE_URL"]
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_BASE_URL"):
        raven_integration_from_environment(env)


def test_a_rest_dispatcher_gets_the_rest_delivery_client_ws2() -> None:
    from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient

    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())
    delivery = integration.dispatcher_delivery_client(site="raven.localhost")
    # WS3: wrapped so a mobile job is stored, never posted; Raven jobs reach the REST client.
    assert isinstance(delivery, MobileChannelDeliveryRouter) and delivery.assigns_reply_names is True
    assert isinstance(delivery._raven, RestRavenDeliveryClient)
    # Plan P3: the Raven edge isolates an Arabic answer's LTR runs by default.
    from scr.shared.bidi import isolate_ltr_runs

    assert delivery._raven._present("القلب {{1}}") == isolate_ltr_runs("القلب {{1}}")
    off = RavenIntegration(mode="rest", rest_client=FakeFrappe().client(), bidi_settings=BidiSettings(enabled=False))
    assert off.dispatcher_delivery_client(site="raven.localhost")._raven._present("القلب {{1}}") == "القلب {{1}}"
    with pytest.raises(RuntimeError, match="rest mode"):
        RavenIntegration(mode="legacy_bridge").dispatcher_delivery_client(site="raven.localhost")


@pytest.mark.parametrize(("required", "rows", "expected"), [
    (False, [], None),
    (True, [{"name": "S-1", "user": STUDENT, "enabled": 1}], True),
    (True, [{"name": "S-1", "user": STUDENT, "enabled": 0}], False),
    (True, [], False),
])
def test_rest_identity_carries_the_student_record_only_when_it_is_required(
    monkeypatch: pytest.MonkeyPatch, required: bool, rows: list[dict], expected: bool | None
) -> None:
    monkeypatch.setenv("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", "true" if required else "false")
    fake = FakeFrappe()
    fake.put("User", {"name": STUDENT, "enabled": 1, "roles": [{"role": "Student"}]})
    for row in rows:
        fake.put("Student", row)
    integration = RavenIntegration(mode="rest", rest_client=fake.client())
    assert integration.library_identity_client().fetch_fresh(STUDENT).has_student_record is expected
    asked = [request for request in fake.requests if "/api/resource/Student" in str(request.url)]
    assert bool(asked) is required


def test_the_integration_is_built_once_per_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_INTEGRATION_MODE", "legacy_bridge")
    app = SimpleNamespace(state=SimpleNamespace())
    first = raven_integration_for(app)
    assert raven_integration_for(app) is first and app.state.raven_integration is first


def test_rest_identity_maps_onto_library_evidence_and_library_errors() -> None:
    fake = FakeFrappe()
    fake.put("User", {"name": STUDENT, "enabled": 1, "roles": [{"role": "LMS Student"}]})
    fake.put("LMS Enrollment", {"name": "e1", "member": STUDENT, "course": "anatomy", "progress": 0})
    # The fresh window is off here: this test checks that an outage reaches the caller.
    client = RestLibraryIdentityClient(FrappeRestStudentDirectory(fake.client(fresh_identity_seconds=0.0)))
    evidence = client.fetch_fresh(STUDENT)
    assert evidence == LibraryIdentityEvidence(
        owner_user_id=STUDENT,
        enabled=True,
        roles=frozenset({"LMS Student"}),
        program=None,
        course_source_ids=frozenset(),
        lms_course_ids=frozenset({"anatomy"}),
        has_student_record=None,
    )
    assert client.fetch(STUDENT) == evidence
    with pytest.raises(LibraryIdentityDenied):
        client.fetch_fresh("nobody@example.invalid")
    fake.failures.extend([503, 503, 503])
    with pytest.raises(LibraryIdentityUnavailable):
        client.fetch_fresh(STUDENT)
    with pytest.raises(LibraryIdentityUnavailable):
        client.authorize_lms_lessons(owner_user_id=STUDENT, course="anatomy", lessons=())


def test_the_library_runtime_takes_the_rest_identity_client_from_the_composition_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    rest_identity = RestLibraryIdentityClient(FrappeRestStudentDirectory(FakeFrappe().client()))
    app = SimpleNamespace(
        state=SimpleNamespace(
            raven_chat_session_factory=lambda: nullcontext(object()),
            raven_chat_settings=SimpleNamespace(site="raven.localhost"),
            raven_service_auth_settings=None,
        )
    )
    runtime = initialize_isolated_library_runtime(app, identity_client_factory=lambda: rest_identity)
    assert isinstance(runtime.identity_resolver, RavenLibraryIdentityResolver)
    assert app.state.rag_library_identity_client is rest_identity


def test_the_dispatcher_entry_point_adds_no_keyword_in_the_legacy_bridge_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from scr.integrations import raven_job_dispatcher

    monkeypatch.setenv("RAVEN_INTEGRATION_MODE", "legacy_bridge")
    assert raven_job_dispatcher.raven_integration_ports() == {}
    # WS4: the default is ``rest``, which needs its settings.
    monkeypatch.delenv("RAVEN_INTEGRATION_MODE", raising=False)
    for key in [name for name in os.environ if name.startswith("FRAPPE_REST_")]:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_BASE_URL is required in rest mode"):
        raven_job_dispatcher.raven_integration_ports()
    for key, value in _rest_environment(tmp_path).items():
        monkeypatch.setenv(key, value)
    ports = raven_job_dispatcher.raven_integration_ports()
    assert set(ports) == {"raven_integration"} and ports["raven_integration"].mode == "rest"


def test_dispatcher_and_inbox_publishers_use_the_same_durable_reservation_adapter():
    from scr.DB.crud.raven_inbox_cursor import SqlAlchemyReplyReservationStore
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())
    factory = lambda: None
    inbox = integration.reply_publisher(session_factory=factory)
    dispatcher = integration.dispatcher_delivery_client(site="raven.localhost", session_factory=factory)
    for publisher in (inbox, dispatcher._raven._publisher):
        assert isinstance(publisher._reservations, SqlAlchemyReplyReservationStore)
        assert publisher._reservations._session_factory is factory
