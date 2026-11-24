"""The REST source/history/image adapter satisfies the bridge reader's ports.

It is driven through the real ``RavenNativeSourceAdapter`` and
``RavenNativeJobLifecycle``, so a candidate that the existing verification
rejects fails here too.  Every request goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest

from scr.integrations.frappe_native_reader import FrappeNativeRavenClient, FrappeNativeRavenHistory
from scr.integrations.frappe_rest.raven_source import (
    FrappeRestRavenHistory,
    FrappeRestRavenReader,
    build_rest_native_raven_ports,
)
from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.integrations.raven_native_history import NativeHistoryCursor
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceConflict,
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
)
from scr.stores.access import StudentAccessContext
from test.scr.integrations.frappe_rest._fake_frappe import (
    ASSISTANT,
    CHANNEL,
    OTHER,
    PNG,
    STUDENT,
    FakeFrappe,
    message,
    raven_conversation,
    raven_thread,
)

_SITE = "motc.example.invalid"
_ACCESS = StudentAccessContext(user_id=STUDENT, role="student", course_offering_ids=())


def _ports(fake: FakeFrappe, **overrides):
    return build_rest_native_raven_ports(site=_SITE, client=fake.client(**overrides))


@pytest.fixture
def fake() -> FakeFrappe:
    value = FakeFrappe()
    raven_conversation(value)
    return value


def test_every_port_method_has_the_bridge_adapters_signature() -> None:
    pairs = [
        (FrappeNativeRavenClient, FrappeRestRavenReader, ("resolve", "resolve_image_reference", "read_verified_image", "close")),
        (
            FrappeNativeRavenHistory,
            FrappeRestRavenHistory,
            ("history_through_source", "list_page", "resolve_verified_message", "get_conversation"),
        ),
    ]
    for legacy, rest, names in pairs:
        for name in names:
            old = list(inspect.signature(getattr(legacy, name)).parameters)
            new = list(inspect.signature(getattr(rest, name)).parameters)
            assert new == old, name


def test_a_student_question_resolves_through_the_existing_adapter(fake: FakeFrappe) -> None:
    source = _ports(fake).source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2", expected_role="user")
    assert (source.owner_user_id, source.assigned_bot_id, source.site) == (STUDENT, ASSISTANT, _SITE)
    assert (source.conversation_channel_id, source.message_channel_id) == (CHANNEL, CHANNEL)
    assert source.content == "وما وظيفته؟"
    assert source.role == "user" and source.source_revision == 0
    assert source.message_created_at == datetime(2026, 10, 29, 9, 3, tzinfo=UTC)
    # Raven moves the DM's last activity with every message, the image (09:03:30) included.
    assert source.channel_last_activity_at == datetime(2026, 10, 29, 9, 3, 30, tzinfo=UTC)
    assert source.source_title is None


def test_an_edit_changes_the_revision_and_the_lifecycle_sees_the_conflict(fake: FakeFrappe) -> None:
    ports = _ports(fake)
    lifecycle = RavenNativeJobLifecycle(source_adapter=ports.source_adapter, job_service=object())
    accepted = lifecycle.resolve_question(access=_ACCESS, channel_id=CHANNEL, message_id="q2")
    fake.documents["Raven Message"]["q2"].update(content="وما وظيفته بالتفصيل؟", is_edited=1)
    with pytest.raises(RavenNativeSourceConflict):
        lifecycle.revalidate_delivery_source(
            access=_ACCESS, channel_id=CHANNEL, message_id="q2",
            expected_digest=accepted.question_digest, expected_revision=accepted.source_revision,
        )
    edited = lifecycle.resolve_question(access=_ACCESS, channel_id=CHANNEL, message_id="q2")
    assert edited.source_revision > 0
    fake.documents["Raven Message"]["q2"]["modified"] = "2026-10-29 11:00:00.000000"  # e.g. a reaction
    again = lifecycle.resolve_question(access=_ACCESS, channel_id=CHANNEL, message_id="q2")
    assert again.source_revision == edited.source_revision


def test_an_assistant_message_is_not_a_question(fake: FakeFrappe) -> None:
    with pytest.raises(RavenNativeSourceDenied):
        _ports(fake).source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="a1", expected_role="user")


@pytest.mark.parametrize(
    "members", [(STUDENT, ASSISTANT, OTHER), (STUDENT,), (OTHER, ASSISTANT)]
)
def test_a_channel_whose_members_are_not_exactly_the_pair_is_denied(members: tuple[str, ...]) -> None:
    fake = FakeFrappe()
    raven_conversation(fake, members=members)
    with pytest.raises(RavenNativeSourceDenied):
        _ports(fake).source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2")


def test_a_non_dm_channel_a_foreign_message_and_a_non_text_message_are_denied(fake: FakeFrappe) -> None:
    ports = _ports(fake)
    # B1 (2026-11-10): the student's own image is a question as an image (no
    # text); a file that is no image, and another user's image, are not.
    image = ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="img1", expected_role="user")
    assert (image.content, image.role, image.message_id) == ("", "user", "img1")
    fake.put("Raven Message", {**fake.documents["Raven Message"]["img1"], "name": "pdf9", "message_type": "File",
                               "file": "/private/files/notes.pdf"})
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="pdf9")
    fake.put("Raven Message", {**fake.documents["Raven Message"]["img1"], "name": "img9", "owner": ASSISTANT})
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="img9")
    fake.put("Raven Message", {**fake.documents["Raven Message"]["q1"], "name": "elsewhere", "channel_id": "other-channel"})
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="elsewhere")
    message(fake, "intruder", OTHER, "2026-10-29 09:02:30.000000", "hi")
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="intruder")
    fake.documents["Raven Channel"][CHANNEL]["is_direct_message"] = 0
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2")


def test_another_student_cannot_read_this_conversation(fake: FakeFrappe) -> None:
    other = StudentAccessContext(user_id=OTHER, role="student", course_offering_ids=())
    with pytest.raises(RavenNativeSourceDenied):
        _ports(fake).source_adapter.resolve(access=other, channel_id=CHANNEL, message_id="q2")


def test_frappe_404_is_denied_and_an_outage_is_unavailable(fake: FakeFrappe) -> None:
    ports = _ports(fake, max_retries=0)
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="missing")
    fake.failures.extend([503])
    with pytest.raises(RavenNativeSourceUnavailable):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2")


def test_history_through_source_is_chronological_and_ends_at_the_question(fake: FakeFrappe) -> None:
    history = _ports(fake).history_provider
    window = history.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="q2", limit=10)
    assert [source.message_id for source in window] == ["q1", "a1", "q2"]
    assert [source.role for source in window] == ["user", "assistant", "user"]
    assert window.has_more_before is False
    short = history.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="q2", limit=2)
    assert [source.message_id for source in short] == ["a1", "q2"] and short.has_more_before is True
    earlier = history.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="q1", limit=10)
    assert [source.message_id for source in earlier] == ["q1"]


def test_history_refuses_a_terminal_of_the_wrong_role_and_a_bad_limit(fake: FakeFrappe) -> None:
    history = _ports(fake).history_provider
    with pytest.raises(RavenNativeSourceDenied):
        history.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="a1", limit=5)
    assert [s.message_id for s in history.history_through_source(
        access=_ACCESS, channel_id=CHANNEL, message_id="a1", limit=5, expected_final_role="assistant"
    )] == ["q1", "a1"]
    for limit in (0, 101, True):
        with pytest.raises(RavenNativeSourceDenied):
            history.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="q2", limit=limit)


def test_list_page_is_newest_first_and_the_cursor_excludes_itself(fake: FakeFrappe) -> None:
    history = _ports(fake).history_provider
    first = history.list_page(access=_ACCESS, channel_id=CHANNEL, before=None, limit=2)
    assert [m.message_id for m in first.messages] == ["q2", "a1"] and first.has_more is True
    last = first.messages[-1]
    cursor = NativeHistoryCursor(timestamp=last.message_created_at, message_id=last.message_id)
    second = history.list_page(access=_ACCESS, channel_id=CHANNEL, before=cursor, limit=2)
    assert [m.message_id for m in second.messages] == ["q1"] and second.has_more is False
    with pytest.raises(RavenNativeSourceDenied):
        history.list_page(access=_ACCESS, channel_id=CHANNEL, before="not-a-cursor", limit=2)


def test_resolve_verified_message_and_get_conversation(fake: FakeFrappe) -> None:
    history = _ports(fake).history_provider
    answer = history.resolve_verified_message(access=_ACCESS, channel_id=CHANNEL, message_id="a1", expected_role="assistant")
    assert answer.role == "assistant" and answer.content == "القلب عضو عضلي."
    metadata = history.get_conversation(access=_ACCESS, channel_id=CHANNEL)
    assert (metadata.owner_user_id, metadata.site, metadata.assigned_bot_id) == (STUDENT, _SITE, ASSISTANT)
    assert metadata.created_at == datetime(2026, 10, 29, 9, 0, tzinfo=UTC)
    assert metadata.last_activity_is_creation_fallback is False
    fake.documents["Raven Channel"][CHANNEL]["last_message_timestamp"] = None
    fallback = history.get_conversation(access=_ACCESS, channel_id=CHANNEL)
    assert fallback.last_activity_at == fallback.created_at and fallback.last_activity_is_creation_fallback


def test_an_image_reference_is_built_from_the_bytes_and_read_back_verified(fake: FakeFrappe) -> None:
    reader = _ports(fake).client
    reference = reader.resolve_image_reference(
        access=_ACCESS, channel_id=CHANNEL, question_message_id="q2", question_source_revision=0, attachment_id="img1"
    )
    assert isinstance(reference, NativeImageAttachmentReference)
    from scr.shared.image_input import prepare_question_image
    prepared = prepare_question_image(PNG)
    assert (reference.media_type, reference.byte_size, reference.server_handle) == (
        "image/png", len(prepared), "/private/files/heart.png"), "the reference is the model-ready lossless PNG"
    assert (reference.source_message_id, reference.source_revision) == ("q2", 0)
    image = reader.read_verified_image(access=_ACCESS, channel_id=CHANNEL, reference=reference)
    assert image.content == prepared
    from io import BytesIO
    from PIL import Image
    other = BytesIO()
    Image.new("RGB", (64, 64), (0, 0, 255)).save(other, format="PNG")
    fake.files["/private/files/heart.png"] = other.getvalue()
    with pytest.raises(RavenNativeSourceDenied):
        reader.read_verified_image(access=_ACCESS, channel_id=CHANNEL, reference=reference)


def test_an_image_from_another_owner_a_stale_revision_or_a_non_image_is_denied(fake: FakeFrappe) -> None:
    reader = _ports(fake).client
    with pytest.raises(RavenNativeSourceDenied):
        reader.resolve_image_reference(
            access=_ACCESS, channel_id=CHANNEL, question_message_id="q2", question_source_revision=5, attachment_id="img1"
        )
    fake.files["/private/files/heart.png"] = b"<svg/>"
    with pytest.raises(RavenNativeSourceDenied):
        reader.resolve_image_reference(
            access=_ACCESS, channel_id=CHANNEL, question_message_id="q2", question_source_revision=0, attachment_id="img1"
        )
    fake.documents["Raven Message"]["img1"]["owner"] = ASSISTANT
    with pytest.raises(RavenNativeSourceDenied):
        reader.resolve_image_reference(
            access=_ACCESS, channel_id=CHANNEL, question_message_id="q2", question_source_revision=0, attachment_id="img1"
        )


def test_every_read_uses_the_assistant_account_only(fake: FakeFrappe) -> None:
    from test.scr.integrations.frappe_rest._fake_frappe import ASSISTANT_KEY

    _ports(fake).history_provider.history_through_source(access=_ACCESS, channel_id=CHANNEL, message_id="q2", limit=3)
    assert fake.requests
    assert {request.headers["authorization"] for request in fake.requests} == {ASSISTANT_KEY.authorization()}


# -- W6 (2026-11-05): a thread of the DM is its own conversation ----------------


def _thread_messages(fake: FakeFrappe) -> str:
    thread = raven_thread(fake, "a1")
    message(fake, "t1", STUDENT, "2026-10-29 09:06:00.000000", "سؤال في الخيط", channel_id=thread)
    message(fake, "t2", ASSISTANT, "2026-10-29 09:07:00.000000", "جواب في الخيط", channel_id=thread)
    message(fake, "t3", STUDENT, "2026-10-29 09:08:00.000000", "سؤال ثانٍ", channel_id=thread)
    return thread


def test_a_thread_of_the_students_dm_is_proven_and_its_history_is_its_own(fake: FakeFrappe) -> None:
    thread = _thread_messages(fake)
    ports = _ports(fake)
    proven = ports.client.prove_channel(access=_ACCESS, channel_id=thread)
    assert (proven.channel_id, proven.parent_channel_id) == (thread, CHANNEL)
    assert ports.client.prove_channel(access=_ACCESS, channel_id=CHANNEL).parent_channel_id is None
    source = ports.source_adapter.resolve(access=_ACCESS, channel_id=thread, message_id="t3", expected_role="user")
    assert (source.conversation_channel_id, source.message_channel_id) == (thread, thread)
    window = ports.history_provider.history_through_source(access=_ACCESS, channel_id=thread, message_id="t3", limit=10)
    # The thread's messages after its root (2026-11-09: the root opens the
    # thread); the DM's q1/q2 are another conversation.
    assert [item.message_id for item in window] == ["a1", "t1", "t2", "t3"]
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=thread, message_id="q2", expected_role="user")


# -- 2026-11-09: the assistant opens a thread on each new DM question ------------


def test_the_root_question_of_a_thread_is_the_threads_first_message(fake: FakeFrappe) -> None:
    ports = _ports(fake)
    thread = fake.client().create_thread("q2")
    assert thread == "q2" and fake.documents["Raven Message"]["q2"]["is_thread"] == 1
    source = ports.source_adapter.resolve(access=_ACCESS, channel_id=thread, message_id="q2", expected_role="user")
    # The root lives in the DM but its conversation is the thread.
    assert (source.conversation_channel_id, source.message_channel_id) == (thread, CHANNEL)
    window = ports.history_provider.history_through_source(access=_ACCESS, channel_id=thread, message_id="q2", limit=10)
    assert [item.message_id for item in window] == ["q2"], "a new thread starts with no history"
    message(fake, "t1", ASSISTANT, "2026-10-29 09:06:00.000000", "الجواب", channel_id=thread)
    message(fake, "t2", STUDENT, "2026-10-29 09:07:00.000000", "متابعة", channel_id=thread)
    window = ports.history_provider.history_through_source(access=_ACCESS, channel_id=thread, message_id="t2", limit=10)
    assert [item.message_id for item in window] == ["q2", "t1", "t2"]
    page = ports.history_provider.list_page(access=_ACCESS, channel_id=thread, before=None, limit=10)
    assert [item.message_id for item in page.messages] == ["t2", "t1", "q2"]
    # Only the root may come from the DM: another DM message is still refused.
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=thread, message_id="q1", expected_role="user")


def test_the_root_questions_images_are_read_from_the_dm(fake: FakeFrappe) -> None:
    reader = _ports(fake).client
    fake.client().create_thread("q2")
    reference = reader.resolve_image_reference(
        access=_ACCESS, channel_id="q2", question_message_id="q2", question_source_revision=0, attachment_id="img1"
    )
    assert reference.server_handle == "/private/files/heart.png"
    assert reader.read_verified_image(access=_ACCESS, channel_id="q2", reference=reference).content
    # A follow-up inside the thread does not reach the DM's images.
    message(fake, "t2", STUDENT, "2026-10-29 09:07:00.000000", "متابعة", channel_id="q2")
    with pytest.raises(RavenNativeSourceDenied):
        reader.resolve_image_reference(
            access=_ACCESS, channel_id="q2", question_message_id="t2", question_source_revision=0, attachment_id="img1"
        )


@pytest.mark.parametrize("change", ["third_member", "ai_thread", "not_dm_thread", "foreign_root", "other_student"])
def test_a_thread_that_is_not_exactly_the_students_dm_thread_is_denied(change: str) -> None:
    fake = FakeFrappe()
    raven_conversation(fake)
    members = (STUDENT, ASSISTANT, OTHER) if change == "third_member" else (STUDENT, ASSISTANT)
    thread = raven_thread(fake, "a1", members=members, is_ai_thread=int(change == "ai_thread"),
                          is_dm_thread=int(change != "not_dm_thread"))
    if change == "foreign_root":
        fake.put("Raven Channel", {"name": "group", "is_direct_message": 0, "creation": "2026-10-29 09:00:00.000000"})
        fake.documents["Raven Message"]["a1"]["channel_id"] = "group"
    access = (StudentAccessContext(user_id=OTHER, role="student", course_offering_ids=())
              if change == "other_student" else _ACCESS)
    with pytest.raises(RavenNativeSourceDenied):
        _ports(fake).client.prove_channel(access=access, channel_id=thread)


# -- Plan 2026-11-23, Part 3 (ب)1: a proven channel is reused for FRAPPE_REST_CHANNEL_PROOF_SECONDS ----


def _channel_reads(fake: FakeFrappe) -> int:
    return sum(1 for request in fake.requests if request.method == "GET" and "/Raven Channel/" in request.url.path)


def test_a_proven_channel_is_read_once_within_the_window(fake: FakeFrappe) -> None:
    ports = _ports(fake, channel_proof_seconds=30.0)
    for _ in range(3):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2", expected_role="user")
    assert _channel_reads(fake) == 1
    # Every message is still read live: an edit or a deletion is still seen.
    assert sum(1 for r in fake.requests if r.method == "GET" and r.url.path.endswith("/Raven Message/q2")) == 3


def test_off_by_default_every_resolution_reads_the_channel(fake: FakeFrappe) -> None:
    ports = _ports(fake)
    for _ in range(2):
        ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2", expected_role="user")
    assert _channel_reads(fake) == 2


def test_a_refused_channel_is_never_remembered_and_never_shared_with_another_student(fake: FakeFrappe) -> None:
    ports = _ports(fake, channel_proof_seconds=30.0)
    other = StudentAccessContext(user_id=OTHER, role="student", course_offering_ids=())
    for _ in range(2):
        with pytest.raises(RavenNativeSourceDenied):
            ports.source_adapter.resolve(access=other, channel_id=CHANNEL, message_id="q2")
    assert _channel_reads(fake) == 2
    ports.source_adapter.resolve(access=_ACCESS, channel_id=CHANNEL, message_id="q2", expected_role="user")
    with pytest.raises(RavenNativeSourceDenied):
        ports.source_adapter.resolve(access=other, channel_id=CHANNEL, message_id="q2")
    assert _channel_reads(fake) == 4


def test_the_channel_proof_setting_is_bounded(monkeypatch) -> None:
    from scr.integrations.frappe_rest.settings import FrappeRestSettings, FrappeRestSettingsError

    assert FrappeRestSettings.__dataclass_fields__["channel_proof_seconds"].default == 0.0
    fake = FakeFrappe()
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_CHANNEL_PROOF_SECONDS"):
        fake.client(channel_proof_seconds=61.0)
