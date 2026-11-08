"""``--target library-local`` serves the library client interface in process (release 2026-11-08)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

import tools.lms_content.local_library as local
from tools.lms_content.frappe_upload import ContentUploadError


@dataclass
class _Accepted:
    job_id: object
    resource_id: object
    version_id: object
    status: str = "pending"


class _FakeManagement:
    def __init__(self) -> None:
        self.calls = []

    def list_versions(self, *, actor, resource_id):
        self.calls.append(("versions", actor.owner_user_id, resource_id))
        return [SimpleNamespace(id=resource_id, state="active", index_verified_at=datetime.now(timezone.utc))]


class _FakeService:
    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self.management = _FakeManagement()
        self.staged = []
        self.approved = []
        self.deleted = []

    def stage_file(self, **kwargs):
        self.staged.append(kwargs)
        return _Accepted(uuid4(), uuid4(), uuid4())

    def approve_public_version(self, *, actor, resource_id, version_id):
        self.approved.append((actor.owner_user_id, resource_id, version_id))

    def request_resource_deletion(self, *, actor, resource_id):
        raise RuntimeError("refused with internal detail")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(local, "create_session_factory", lambda settings: object())
    monkeypatch.setattr(local.DatabaseSettings, "from_environment", classmethod(lambda cls: object()))
    monkeypatch.setattr(local, "LibraryApiService", _FakeService)
    return local.LocalLibraryClient(course_refs=frozenset({"lms-course/x"}),
                                    environ={"RAVEN_LIBRARY_ORIGINAL_ROOT": str(tmp_path)})


def test_stage_uses_the_system_actor_and_the_lesson_refs(client, tmp_path):
    path = tmp_path / "Ocular_tonometry.txt"
    path.write_text("Source: x\nLicense: CC BY-SA\n" + "text " * 200)
    refs = {"course_ref": "lms-course/x", "chapter_ref": "lms:chapter:a", "lesson_ref": "lms:lesson:b"}
    accepted = client.stage(path, refs=refs, title="Ocular tonometry", key="lms-content-k", content_type="text/plain")
    staged = client._service.staged[0]
    assert staged["actor"].owner_user_id == local.CONTENT_IMPORT_ACTOR == "content-import"
    assert staged["actor"].is_moderator() and staged["actor"].permits_course("lms-course/x")
    assert (staged["scope"], staged["course_ref"], staged["chapter_ref"], staged["lesson_ref"]) == (
        "public", "lms-course/x", "lms:chapter:a", "lms:lesson:b")
    assert staged["idempotency_key"] == "lms-content-k" and staged["filename"] == "Ocular_tonometry.txt"
    assert set(accepted) == {"resource_id", "version_id", "job_id"}


def test_versions_publish_and_a_refusal_without_detail(client):
    resource, version = str(uuid4()), str(uuid4())
    rows = client.versions(resource)
    assert rows[0]["indexed"] is True and rows[0]["state"] == "active"
    client.publish(resource, version)
    assert client._service.approved[0][0] == "content-import"
    with pytest.raises(ContentUploadError) as refused:
        client.delete(resource)
    assert "internal detail" not in str(refused.value)


def test_it_refuses_without_an_original_root():
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_ORIGINAL_ROOT"):
        local.LocalLibraryClient(course_refs=frozenset(), environ={})
