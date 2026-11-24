"""``tools.lms_content``: plan / apply / verify / remove over mocked HTTP (C3)."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import httpx
import pytest

from tools.lms_content.__main__ import main

PDF = b"%PDF-1.4\n%synthetic\n"


class Lms:
    """A tiny fake of the Frappe File API."""

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        assert request.headers["authorization"].startswith("token ")
        if request.method == "GET" and request.url.path == "/api/resource/File":
            filters = json.loads(request.url.params["filters"])
            lesson = filters[1][2]
            return httpx.Response(200, json={"data": [f for f in self.files.values() if f["attached_to_name"] == lesson]})
        if request.method == "POST" and request.url.path == "/api/method/upload_file":
            body = request.read()
            assert b'name="docname"' in body and b'name="fieldname"' in body and b"content" in body and b'name="is_private"' in body
            lesson = body.split(b'name="docname"\r\n\r\n')[1].split(b"\r\n")[0].decode()
            name = f"FILE-{len(self.files) + 1}"
            self.files[name] = {
                "name": name, "file_name": "a.pdf", "file_url": f"/files/a{len(self.files)}.pdf", "file_size": len(PDF),
                "is_folder": 0, "is_private": 0, "attached_to_doctype": "Course Lesson",
                "attached_to_name": lesson, "attached_to_field": "content",
            }
            return httpx.Response(200, json={"message": self.files[name]})
        name = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET":
            return httpx.Response(200, json={"data": self.files[name]}) if name in self.files else httpx.Response(404)
        if request.method == "DELETE":
            return httpx.Response(200, json={"message": "ok"}) if self.files.pop(name, None) else httpx.Response(404)
        return httpx.Response(405)


@pytest.fixture
def setup(tmp_path: Path):
    (tmp_path / "a.pdf").write_bytes(PDF)
    key = tmp_path / "writer.key"
    key.write_text("k:s\n")
    os.chmod(key, 0o600)
    items = [
        {"id": "c1", "course": "assistant-canary", "chapter": "ch1", "lesson": "l1", "path": "a.pdf",
         "sha256": hashlib.sha256(PDF).hexdigest(), "license": "CC-BY 4.0, owner approved"},
        {"id": "r1", "course": "real-course", "chapter": "ch2", "lesson": "l2", "path": "a.pdf",
         "sha256": hashlib.sha256(PDF).hexdigest(), "license": "CC-BY 4.0, owner approved"},
    ]
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"format": "lms-content-manifest-v1", "items": items}))
    return tmp_path, manifest, key


def run(args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = main(args, stdout=out, stderr=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def lms_args(command, manifest, key, *extra):
    return [command, "--manifest", str(manifest), "--target", "lms", "--key-file", str(key),
            "--base-url", "https://site.test", *extra]


def test_plan_writes_nothing_and_checks_everything(setup) -> None:
    root, manifest, key = setup
    before = manifest.read_text()
    code, out, _ = run(["plan", "--manifest", str(manifest)])
    assert code == 0 and "items=2 refused=0 canary_items=1" in out
    assert manifest.read_text() == before


def test_plan_refuses_a_wrong_hash_a_missing_licence_and_a_bad_type(setup) -> None:
    root, manifest, key = setup
    document = json.loads(manifest.read_text())
    document["items"][0]["sha256"] = "0" * 64
    document["items"][1]["path"] = "a.zip"
    (root / "a.zip").write_text("x")
    manifest.write_text(json.dumps(document))
    code, out, _ = run(["plan", "--manifest", str(manifest)])
    assert code == 2 and "sha256 does not match" in out and "extension" in out
    document["items"][0]["license"] = ""
    manifest.write_text(json.dumps(document))
    assert run(["plan", "--manifest", str(manifest)])[0] == 2


def test_apply_needs_yes_and_a_stage(setup) -> None:
    _, manifest, key = setup
    assert run(lms_args("apply", manifest, key, "--stage", "canary"))[0] == 2
    assert run(lms_args("apply", manifest, key))[0] == 2


def test_canary_then_all_is_idempotent_and_removable(setup) -> None:
    _, manifest, key = setup
    lms = Lms()
    transport = httpx.MockTransport(lms.handler)
    # --stage all is refused before the canary is applied and verified.
    assert run(lms_args("apply", manifest, key, "--stage", "all", "--yes"), transport=transport)[0] == 2
    assert lms.calls == []

    assert run(lms_args("apply", manifest, key, "--stage", "canary", "--yes"), transport=transport)[0] == 0
    assert len(lms.files) == 1
    assert run(lms_args("apply", manifest, key, "--stage", "all", "--yes"), transport=transport)[0] == 2, "not verified yet"
    assert run(lms_args("verify", manifest, key), transport=transport)[0] == 0
    saved = json.loads(manifest.read_text())["items"][0]["result"]
    assert saved["file_doc"] == "FILE-1" and saved["file_url"].startswith("/files/") and saved["verified"] is True

    assert run(lms_args("apply", manifest, key, "--stage", "all", "--yes"), transport=transport)[0] == 0
    assert len(lms.files) == 2
    uploads = len([c for c in lms.calls if c[1] == "/api/method/upload_file"])
    assert run(lms_args("apply", manifest, key, "--stage", "all", "--yes"), transport=transport)[0] == 0
    assert len([c for c in lms.calls if c[1] == "/api/method/upload_file"]) == uploads, "idempotent"

    assert run(lms_args("remove", manifest, key), transport=transport)[0] == 2
    assert run(lms_args("remove", manifest, key, "--yes"), transport=transport)[0] == 0
    assert lms.files == {} and all("result" not in i for i in json.loads(manifest.read_text())["items"])


def test_an_already_present_file_is_reused_not_uploaded_again(setup) -> None:
    _, manifest, key = setup
    lms = Lms()
    lms.files["OLD"] = {"name": "OLD", "file_name": "a.pdf", "file_url": "/files/a.pdf", "file_size": len(PDF),
                        "is_folder": 0, "is_private": 0, "attached_to_doctype": "Course Lesson",
                        "attached_to_name": "l1", "attached_to_field": "content"}
    transport = httpx.MockTransport(lms.handler)
    assert run(lms_args("apply", manifest, key, "--stage", "canary", "--yes"), transport=transport)[0] == 0
    assert not [c for c in lms.calls if c[1] == "/api/method/upload_file"]
    assert json.loads(manifest.read_text())["items"][0]["result"]["reused"] is True


def test_a_key_file_with_loose_permissions_is_refused(setup) -> None:
    _, manifest, key = setup
    os.chmod(key, 0o644)
    code, _, err = run(lms_args("apply", manifest, key, "--stage", "canary", "--yes"))
    assert code == 2 and "0600" in err and "k:s" not in err


def test_library_target_stages_with_lesson_refs_and_publishes_when_indexed(setup) -> None:
    _, manifest, _ = setup
    seen: list[tuple[str, str, bytes]] = []
    state = {"indexed": False}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen.append((request.method, request.url.path, body))
        assert request.headers["x-signed"] == "yes"
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": "j", "resource_id": "R1", "version_id": "V1", "status": "pending"})
        if request.method == "GET":
            return httpx.Response(200, json={"items": [{"id": "V1", "state": "ready", "indexed": state["indexed"]}]})
        return httpx.Response(200, json={"resource_id": "R1"})

    def signer_factory(site, owner):
        assert (site, owner) == ("motc.test", "admin@x.test")
        return lambda method, url, body: {"x-signed": "yes"}

    base = ["--manifest", str(manifest), "--target", "library", "--api-url", "https://api.test",
            "--owner", "admin@x.test", "--site", "motc.test"]
    kwargs = {"transport": httpx.MockTransport(handler), "signer_factory": signer_factory}
    assert run(["apply", *base, "--stage", "canary", "--yes"], **kwargs)[0] == 0
    post = next(s for s in seen if s[0] == "POST")
    from tools.lms_content.library_upload import library_refs

    for value in library_refs(course="assistant-canary", chapter="ch1", lesson="l1").values():
        assert value.encode() in post[2]
    assert b'name="idempotency_key"' in post[2]
    assert run(["publish", *base, "--yes"], **kwargs)[1].strip() == "published=0 waiting_for_index=1"
    state["indexed"] = True
    assert run(["publish", *base, "--yes"], **kwargs)[1].strip() == "published=1 waiting_for_index=0"
    assert any(s[0] == "PATCH" and json.loads(s[2]) == {"published": True, "version_id": "V1"} for s in seen)
    assert run(["remove", *base, "--yes"], **kwargs)[0] == 0
    assert any(s[0] == "DELETE" and s[1].endswith("/R1") for s in seen)


def test_library_target_needs_a_chapter(setup) -> None:
    _, manifest, _ = setup
    document = json.loads(manifest.read_text())
    del document["items"][0]["chapter"]
    manifest.write_text(json.dumps(document))
    code, out, _ = run(["plan", "--manifest", str(manifest), "--target", "library"])
    assert code == 2 and "chapter is required" in out


OLE_PPT = bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 64


def test_a_legacy_ppt_is_taken_by_the_library_target_only(setup) -> None:
    root, manifest, _ = setup
    (root / "lecture.ppt").write_bytes(OLE_PPT)
    document = json.loads(manifest.read_text())
    for item in document["items"]:
        item["path"], item["sha256"] = "lecture.ppt", hashlib.sha256(OLE_PPT).hexdigest()
    manifest.write_text(json.dumps(document))

    assert run(["plan", "--manifest", str(manifest), "--target", "library"])[0] == 0
    code, out, _ = run(["plan", "--manifest", str(manifest), "--target", "lms"])
    assert code == 2 and "pdf/pptx/docx/txt" in out


def test_remove_can_be_limited_to_named_items(setup) -> None:
    _, manifest, _ = setup
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            deleted.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"resource_id": "x"})

    document = json.loads(manifest.read_text())
    for number, item in enumerate(document["items"]):
        item["result"] = {"target": "library", "resource_id": f"R{number}"}
    manifest.write_text(json.dumps(document))
    base = ["--manifest", str(manifest), "--target", "library", "--api-url", "https://api.test",
            "--owner", "admin@x.test", "--site", "motc.test"]
    kwargs = {"transport": httpx.MockTransport(handler), "signer_factory": lambda site, owner: lambda *a: {}}

    assert run(["remove", *base, "--yes", "--only-id", "nope"], **kwargs)[0] == 2
    assert run(["remove", *base, "--yes", "--only-id", "r1"], **kwargs)[0] == 0
    assert deleted == ["R1"]
    remaining = json.loads(manifest.read_text())["items"]
    assert [item["id"] for item in remaining if item.get("result")] == ["c1"]


def test_restage_stages_a_new_version_of_each_published_item_once_per_revision(setup, monkeypatch) -> None:
    """Plan 2026-11-19 (4.3): our originals are not retained, so a re-chunk restages the local file."""
    import tools.lms_content.__main__ as cli

    _, manifest, _ = setup
    staged: list[dict] = []

    class LocalClient:
        def __init__(self, **_kwargs):
            pass

        def stage(self, path, *, refs, title, key, content_type, resource_id=None):
            staged.append({"key": key, "resource_id": resource_id})
            return {"resource_id": resource_id, "version_id": f"V{len(staged)}", "job_id": "J"}

        def close(self):
            pass

    monkeypatch.setattr(cli, "LocalLibraryClient", LocalClient)
    document = json.loads(manifest.read_text())
    document["items"][0]["result"] = {"target": "library", "resource_id": "R0", "version_id": "OLD", "published": True}
    document["items"][1]["result"] = {"target": "library", "resource_id": "R1", "version_id": "D1", "published": False}
    manifest.write_text(json.dumps(document))
    base = ["restage", "--manifest", str(manifest), "--target", "library-local", "--revision", "lists-1"]

    assert run(base)[0] == 2  # needs --yes
    assert run(["restage", "--manifest", str(manifest), "--target", "lms", "--revision", "x", "--yes"])[0] == 2
    code, out, _ = run([*base, "--yes"])
    assert code == 0 and "restaged=1" in out
    # Only the published item, as a new version of the same resource; the old one is remembered.
    assert [item["resource_id"] for item in staged] == ["R0"]
    first = json.loads(manifest.read_text())["items"][0]["result"]
    assert (first["version_id"], first["previous_version_id"], first["published"]) == ("V1", "OLD", False)
    # The same revision again stages nothing; a new key per revision.
    assert run([*base, "--yes"])[1].startswith("restaged=0")
    assert staged[0]["key"] != cli.idempotency_key("c1", document["items"][0]["sha256"])
