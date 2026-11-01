"""Every adapter family implements the named ports (review-fix-a, CLAUDE.md §11.2).

One test per port: the legacy bridge adapter and the REST (or mobile)
adapter both satisfy the consumer-owned ``Protocol``, checked with
``isinstance``/``issubclass`` on the ``runtime_checkable`` port, plus the
consumer refusing anything else.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scr.integrations.assistant_mobile.channel import MobileChannelDeliveryRouter, MobileTurnHistory
from scr.integrations.assistant_mobile.delivery import MobileStoredDelivery
from scr.integrations.frappe_native_reader import FrappeNativeRavenClient, FrappeNativeRavenHistory
from scr.integrations.frappe_rest.composition import RestLibraryIdentityClient
from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
from scr.integrations.frappe_rest.identity import FrappeRestStudentDirectory
from scr.integrations.frappe_rest.lms_reader import FrappeRestLmsReader
from scr.integrations.frappe_rest.raven_source import (
    FrappeRestRavenHistory,
    FrappeRestRavenReader,
    build_rest_native_raven_ports,
)
from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient
from scr.integrations.frappe_rest.settings import LmsRestReaderSettings
from scr.integrations.library_access import (
    RavenLibraryIdentityClient,
    RavenLibraryIdentityResolver,
    RavenLibraryIdentitySettings,
    StudentIdentityPort,
)
from scr.integrations.lms_reader import FrappeLmsReader
from scr.integrations.raven_job_contract import DeliveryPort, RavenBridgeDeliveryClient
from scr.integrations.raven_native_history import NativeRavenHistoryProvider
from scr.integrations.raven_native_source import MessageSourcePort, RavenNativeSourceResolver
from scr.stores.library.lms_ports import LmsContentReader
from test.scr.integrations.frappe_rest._fake_frappe import FakeFrappe


def test_student_identity_has_one_port_and_two_adapters() -> None:
    assert issubclass(RavenLibraryIdentityClient, StudentIdentityPort)
    assert issubclass(RestLibraryIdentityClient, StudentIdentityPort)
    legacy = RavenLibraryIdentityClient(RavenLibraryIdentitySettings(identity_url="https://bridge.invalid/x", site="s"))
    rest = RestLibraryIdentityClient(FrappeRestStudentDirectory(FakeFrappe().client()))
    assert isinstance(legacy, StudentIdentityPort) and isinstance(rest, StudentIdentityPort)
    legacy.close()


def test_the_resolver_takes_only_a_typed_identity_port() -> None:
    rest = RestLibraryIdentityClient(FrappeRestStudentDirectory(FakeFrappe().client()))
    assert RavenLibraryIdentityResolver(lambda: None, identity_client=rest, require_student_record=True)
    with pytest.raises(TypeError, match="StudentIdentityPort"):
        RavenLibraryIdentityResolver(
            lambda: None, identity_client=SimpleNamespace(fetch=lambda owner: None),  # type: ignore[arg-type]
            require_student_record=True,
        )


def test_the_message_source_port_is_the_existing_resolver() -> None:
    assert MessageSourcePort is RavenNativeSourceResolver
    for adapter in (FrappeNativeRavenClient, FrappeRestRavenReader, MobileTurnHistory):
        assert issubclass(adapter, RavenNativeSourceResolver), adapter
    for history in (FrappeNativeRavenHistory, FrappeRestRavenHistory, MobileTurnHistory):
        assert issubclass(history, NativeRavenHistoryProvider), history
    ports = build_rest_native_raven_ports(site="college.test", client=FakeFrappe().client())
    assert isinstance(ports.client, RavenNativeSourceResolver)
    assert isinstance(ports.history_provider, NativeRavenHistoryProvider)


def test_delivery_has_one_port_for_raven_and_mobile() -> None:
    client = FakeFrappe().client()
    ports = build_rest_native_raven_ports(site="college.test", client=client)
    raven_rest = RestRavenDeliveryClient(
        source_adapter=ports.source_adapter, publisher=FrappeRestReplyPublisher(client), superseded_text="x",
    )
    raven_legacy = RavenBridgeDeliveryClient(SimpleNamespace(callback_url="https://bridge.invalid/cb"))  # type: ignore[arg-type]
    mobile = MobileStoredDelivery()
    for adapter in (raven_rest, raven_legacy, mobile, MobileChannelDeliveryRouter(raven_rest)):
        assert isinstance(adapter, DeliveryPort), type(adapter).__name__
    assert raven_rest.assigns_reply_names is True and raven_legacy.assigns_reply_names is False
    assert not isinstance(SimpleNamespace(deliver=None), DeliveryPort)


def test_both_lms_readers_implement_the_library_port() -> None:
    for adapter in (FrappeLmsReader, FrappeRestLmsReader):
        assert issubclass(adapter, LmsContentReader), adapter
    reader = FrappeRestLmsReader(FakeFrappe().client(), settings=LmsRestReaderSettings(), max_file_bytes=1)
    assert isinstance(reader, LmsContentReader)
