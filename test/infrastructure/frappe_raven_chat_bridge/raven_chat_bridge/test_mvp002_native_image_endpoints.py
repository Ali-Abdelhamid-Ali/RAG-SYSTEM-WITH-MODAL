"""Signed image endpoint roundtrips through native ownership and bounded disk I/O."""
import base64
from hashlib import sha256
from types import SimpleNamespace

import pytest

from test.infrastructure.frappe_raven_chat_bridge.raven_chat_bridge.test_mvp002_native_history_page import history, OWNER


@pytest.fixture
def image_site(history, tmp_path):
    image = history.messages["image"]
    question = history.messages["a"]
    question.message_batch_id = image.message_batch_id = "same-batch"
    image.file = "/private/files/question.png"
    root = tmp_path / "private/files"
    root.mkdir(parents=True)
    path = root / "question.png"
    content = b"\x89PNG\r\n\x1a\nimage evidence"
    path.write_bytes(content)
    valid = SimpleNamespace(name="correct-file", owner=OWNER, is_private=1, file_url=image.file, is_folder=0,
        attached_to_doctype="Raven Message", attached_to_name="image", attached_to_field="file",
        get_full_path=lambda: str(path), get_content=lambda: pytest.fail("unbounded File.get_content called"))
    other = SimpleNamespace(**{**vars(valid), "name": "deduplicated-url-first", "owner": "someone-else", "attached_to_name": "other-image"})
    documents = {other.name: other, valid.name: valid}
    original = history.frappe.get_doc
    history.frappe.get_doc = lambda doctype, name: documents[name] if doctype == "File" else original(doctype, name)
    def get_all(doctype, **kwargs):
        assert doctype == "File" and kwargs["limit"] <= 3
        return [{"name": name} for name, row in documents.items()
                if all(getattr(row, field) == value for field, value in kwargs["filters"].items())]
    history.frappe.get_all = get_all
    history.frappe.get_site_path = lambda *parts: str(tmp_path.joinpath(*parts))
    history.image_path, history.image_content = path, content
    history.image_request = dict(question_message_id="a", question_source_revision=2, attachment_id="image")
    return history


def resolve(site):
    return site.call(method_name="resolve_native_image_reference", **site.image_request)["attachment"]


def read(site, attachment, **changes):
    metadata = {name: attachment[name] for name in ("server_handle", "media_type", "byte_size", "sha256")}
    return site.call(method_name="read_native_image", **site.image_request, **{**metadata, **changes})


def test_resolve_then_read_image_reproves_real_local_bytes_and_exact_deduplicated_file(image_site):
    attachment = resolve(image_site)
    assert attachment == dict(attachment_id="image", source_message_id="a", source_revision=2,
        server_handle="correct-file", media_type="image/png", byte_size=len(image_site.image_content),
        sha256=sha256(image_site.image_content).hexdigest())
    response = read(image_site, attachment)
    assert response["attachment"] == attachment
    assert base64.b64decode(response["content_base64"], validate=True) == image_site.image_content
    assert "file_url" not in response and "content_base64" not in attachment


@pytest.mark.parametrize("changed", [
    {"server_handle": "other-file"}, {"media_type": "image/jpeg"}, {"byte_size": 1}, {"sha256": "0" * 64},
])
def test_read_image_refuses_changed_accepted_metadata(image_site, changed):
    attachment = resolve(image_site)
    with pytest.raises(PermissionError, match="evidence changed"):
        read(image_site, attachment, **changed)


def test_read_image_refuses_same_size_file_rewrite_after_reference_acceptance(image_site):
    attachment = resolve(image_site)
    changed = image_site.image_content[:-1] + b"!"
    assert len(changed) == attachment["byte_size"]
    image_site.image_path.write_bytes(changed)
    with pytest.raises(PermissionError, match="evidence changed"):
        read(image_site, attachment)


def test_read_image_refuses_question_revision_change_after_reference_acceptance(image_site):
    attachment = resolve(image_site)
    image_site.messages["a"].rag_chat_source_revision += 1
    with pytest.raises(PermissionError, match="revision changed"):
        read(image_site, attachment)


@pytest.mark.parametrize("method_name", ["resolve_native_image_reference", "read_native_image"])
def test_image_endpoints_require_exact_signed_owner_and_method_before_native_reads(image_site, method_name):
    metadata = {} if method_name == "resolve_native_image_reference" else dict(server_handle="correct-file",
        media_type="image/png", byte_size=len(image_site.image_content), sha256=sha256(image_site.image_content).hexdigest())
    image_site.reads.clear()
    with pytest.raises(PermissionError):
        image_site.call(method_name=method_name, signed_owner="someone-else", **image_site.image_request, **metadata)
    assert image_site.reads == []
