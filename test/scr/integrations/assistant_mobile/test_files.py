"""The mobile files use case: enrolment first, one idempotency key per file, bounded pages."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import anyio
import pytest

from scr.integrations.assistant_mobile.files import MobileFile, MobileFiles, UploadedFile, upload_idempotency_key
from scr.integrations.assistant_mobile.service import MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings

OWNER = "student@example.invalid"
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


class _Enrollments:
    def __init__(self, enrolled: bool = True) -> None:
        self.enrolled, self.asked = enrolled, []

    def is_enrolled(self, *, owner_user_id, course):
        self.asked.append((owner_user_id, course))
        return self.enrolled


class _Gateway:
    def __init__(self, refused: frozenset[str] = frozenset()) -> None:
        self.staged, self.paged, self.deleted, self.validated = [], [], [], []
        self.refused = refused

    async def validate(self, **arguments):
        self.validated.append(arguments["filename"])
        if arguments["filename"] in self.refused:
            raise MobileRefusal(417, "The file was refused (type, size or name).")

    async def stage(self, **arguments):
        self.staged.append(arguments)
        return MobileFile(file_id=str(uuid4()), filename=arguments["filename"], content_type=arguments["content_type"],
                          size_bytes=len(arguments["content"]), status="processing", created_at=NOW)

    async def page(self, **arguments):
        self.paged.append(arguments)
        return [MobileFile(file_id="f1", filename="a.pdf", content_type="application/pdf", size_bytes=3,
                           status="ready", created_at=NOW)], "cursor-2"

    async def delete(self, **arguments):
        self.deleted.append(arguments)


def _files(enrolled: bool = True, refused: frozenset[str] = frozenset(), **settings
           ) -> tuple[MobileFiles, _Enrollments, _Gateway]:
    enrollments, gateway = _Enrollments(enrolled), _Gateway(refused)
    files = MobileFiles(settings=AssistantMobileSettings(**settings), enrollments=enrollments,
                        gateway_factory=lambda request: gateway, clock=lambda: NOW)
    return files, enrollments, gateway


def test_an_upload_checks_enrolment_then_stages_each_file_with_its_own_key() -> None:
    files, enrollments, gateway = _files()
    request_id = uuid4()
    course, checked = anyio.run(lambda: files.begin_upload(OWNER, course="C1", request_id=str(request_id), count=2))
    assert (course, checked) == ("C1", request_id) and enrollments.asked == [(OWNER, "C1")]
    received = [UploadedFile(f"n{index}.pdf", "application/pdf", b"%PDF-") for index in range(2)]
    staged = anyio.run(lambda: files.upload(OWNER, gateway=gateway, course=course, request_id=request_id,
                                            files=received))
    assert [item.filename for item in staged] == ["n0.pdf", "n1.pdf"]
    assert gateway.validated == ["n0.pdf", "n1.pdf"]
    assert [call["idempotency_key"] for call in gateway.staged] == [
        upload_idempotency_key(request_id, 0), upload_idempotency_key(request_id, 1)]
    assert len(upload_idempotency_key(request_id, 0)) <= 128


# Plan 1.3 (2026-11-10): one refused file stages none of the request's files.

@pytest.mark.parametrize("received", [
    [UploadedFile("good.pdf", "application/pdf", b"%PDF-"), UploadedFile("run.exe", "application/octet-stream", b"MZ")],
    [UploadedFile("good.pdf", "application/pdf", b"%PDF-"), UploadedFile(None, "application/pdf", b"%PDF-")],
])
def test_a_refused_file_in_a_batch_stages_nothing(received) -> None:
    files, _, gateway = _files(refused=frozenset({"run.exe"}))
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: files.upload(OWNER, gateway=gateway, course="C1", request_id=uuid4(), files=received))
    assert refused.value.status_code == 417 and gateway.staged == []


@pytest.mark.parametrize(("arguments", "status"), [
    ({"course": "C1", "request_id": str(uuid4()), "count": 0}, 417),
    ({"course": "C1", "request_id": str(uuid4()), "count": 6}, 417),
    ({"course": "", "request_id": str(uuid4()), "count": 1}, 417),
    ({"course": "C1", "request_id": "not-a-uuid", "count": 1}, 417),
    ({"course": "C1", "request_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8", "count": 1}, 417),
])
def test_a_bad_upload_request_is_refused_before_any_file(arguments, status) -> None:
    files, enrollments, _ = _files()
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: files.begin_upload(OWNER, **arguments))
    assert refused.value.status_code == status and enrollments.asked == []


def test_an_upload_to_a_course_the_student_is_not_in_is_403() -> None:
    files, _, gateway = _files(enrolled=False)
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: files.begin_upload(OWNER, course="C1", request_id=str(uuid4()), count=1))
    assert refused.value.status_code == 403 and gateway.staged == []


def test_files_switched_off_is_503() -> None:
    files, _, _ = _files(files_enabled=False)
    with pytest.raises(MobileUnavailable):
        files.gateway(object())


def test_the_list_is_bounded_and_carries_the_cursor() -> None:
    files, _, gateway = _files()
    data = anyio.run(lambda: files.page(OWNER, gateway=gateway, course="C1", limit="10", before=None))["message"]["data"]
    assert data["files"][0] == {"file_id": "f1", "filename": "a.pdf", "content_type": "application/pdf",
                                "size_bytes": 3, "status": "ready", "created_at": "2026-11-03T12:00:00+00:00"}
    assert (data["course"], data["limit"], data["next_before"]) == ("C1", 10, "cursor-2")
    for limit in ("0", "51", "x"):
        with pytest.raises(MobileRefusal):
            anyio.run(lambda: files.page(OWNER, gateway=gateway, course="C1", limit=limit, before=None))


def test_a_delete_of_a_malformed_id_is_404_without_a_library_call() -> None:
    files, _, gateway = _files()
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: files.delete(OWNER, gateway=gateway, file_id="nope"))
    assert refused.value.status_code == 404 and gateway.deleted == []
    file_id = str(uuid4())
    data = anyio.run(lambda: files.delete(OWNER, gateway=gateway, file_id=file_id))["message"]["data"]
    assert data == {"file_id": file_id, "status": "deleting"} and gateway.deleted == [{"owner_user_id": OWNER, "file_id": file_id}]
