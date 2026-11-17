"""One step per operation, walked in the rendered ``x-tagGroups`` order.

api-flow-marker: p15-journey-v1

``STEPS`` is the explicit coverage declaration: an operation the schema
renders with no step here fails ``test_00_coverage.py`` *and* the journey run.
Each step is runtime-aware -- the same operation is expected to succeed in a
runtime that composes its dependency and to fail closed (with the canonical
envelope, never a 500) in one that does not.  Every runtime is native: the
legacy (non-native) profiles and their local-development steps were retired
on 2026-10-06 with the persistence mode they exercised.

The background workers are the production entry points, running
continuously; ``ctx.api.settle()`` before every step plays the part of time
passing in a deployed system.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable
from uuid import UUID, uuid4

import httpx

from scr.shared.service_auth import ServicePurpose
from scr.DB.schemas.native_library import (
    CITED_SOURCES_HEADER,
    CITED_SOURCES_SEPARATOR,
    GENERAL_KNOWLEDGE_FOOTERS,
    OUTSIDE_SOURCES_FOOTERS,
    OUTSIDE_SOURCES_SEPARATOR,
    outside_sources_declared,
)

from . import _fakes
from . import _harness as h

Step = Callable[["JourneyContext"], None]
STEPS: dict[tuple[str, str], Step] = {}
# The runtimes each step was written for.  ``test_00_coverage`` checks that
# every runtime rendering an operation is one its step declares.
STEP_RUNTIMES: dict[tuple[str, str], frozenset[str]] = {}
ALL = frozenset(h.RUNTIME_LABELS)


def step(method: str, path: str, *, runtimes: frozenset[str] = ALL):
    def register(function: Step) -> Step:
        key = (method, path)
        assert key not in STEPS, f"duplicate journey step for {key}"
        STEPS[key] = function
        STEP_RUNTIMES[key] = runtimes
        return function

    return register


# ---------------------------------------------------------------------------
# Context and assertion helpers
# ---------------------------------------------------------------------------

LIB = ServicePurpose.LIBRARY
LIB_ADMIN = ServicePurpose.LIBRARY_ADMIN
JOBS = ServicePurpose.JOBS
META = ServicePurpose.CHAT_METADATA
ADMIN = ServicePurpose.ADMIN

CHANNEL_A = "dm-api-flow-a"
CHANNEL_B = "dm-api-flow-b"
QUESTION_A = "What relieves congestion in heart failure?"
QUESTION_B = "Explain diuretic resistance for my private revision."
PRIVATE_A_TEXT = (
    "Loop diuretics relieve congestion in heart failure by increasing sodium excretion. "
    "Daily weights guide the dose."
)
PRIVATE_B_TEXT = "Private note of student B: diuretic resistance; secret mnemonic BRAVO-SEVEN."
PUBLIC_TEXT = (
    "Heart failure guideline. ACE inhibitors reduce mortality. "
    "Diuretics relieve congestion and breathlessness in heart failure."
)
ARABIC_TITLE = ("مراجعة قصور القلب " * 12)[:200]  # 200 characters, ~370 UTF-8 bytes


@dataclass
class JourneyContext:
    api: h.ApiSession
    runtime: h.Runtime
    ids: dict[str, Any] = field(default_factory=dict)
    observations: list[str] = field(default_factory=list)
    #: M13 (2026-10-13): whether this app was started with manual uploads open
    #: (``RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED``; the code default is open).
    manual_uploads: bool = True
    channel_a: str = CHANNEL_A
    channel_b: str = CHANNEL_B
    course_ref: str = h.COURSE_REF
    chapter_ref: str = h.CHAPTER
    course_parent: str = "course:api-flow"
    rest_source: bool = False
    lesson_ref: str | None = None
    lms_course: str | None = None

    @property
    def library(self) -> bool:
        return self.runtime.library

    @property
    def bridge(self):
        return self.api.world.bridge

    @property
    def gateway(self):
        return self.api.world.gateway

    def sensitive(self) -> list[str]:
        """Values an error body must never echo back."""

        return [h.STUDENT_A, h.STUDENT_B, h.MODERATOR, QUESTION_A, QUESTION_B, PRIVATE_B_TEXT, "BRAVO-SEVEN"]


# Product defects this harness found.  A journey step that observes one of
# these exact conditions records it and carries on, so one run reports every
# step; ``test_90_known_defects.py`` pins each one with ``xfail(strict=True)``
# so it fails loudly the day it is fixed and the entry must be removed.
#
# Empty now.  The last entry, ``LEGACY_RETIRED_SCHEMA_500`` (defect 6: the
# legacy runtime answered 500 on chat routes against the retired projection),
# was resolved by retiring the legacy (non-native) persistence mode: no
# runtime can reach the retired ``chats``/``messages`` tables any more, and a
# runtime without the native reader answers 503 ``native_read_not_configured``.
KNOWN_DEFECTS: dict[str, str] = {}

# The one error body every refusal carries (scr/integrations/service_auth.py
# ``error_envelope``): pre-parse gate refusals, ``HTTPException``, domain,
# validation and unhandled errors alike.
ERROR_ENVELOPE_KEYS = frozenset({"error", "detail", "request_id"})


def known_defect(ctx: "JourneyContext", defect_id: str, manifested: bool) -> bool:
    assert defect_id in KNOWN_DEFECTS
    if manifested:
        ctx.observations.append(defect_id)
    return manifested


def body_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as error:
        raise AssertionError(f"{response.request.method} {response.request.url.path} returned non-JSON "
                             f"status={response.status_code}") from error


def ok(response: httpx.Response, status: int = 200) -> Any:
    assert response.status_code == status, (
        f"{response.request.method} {response.request.url.path}: expected {status}, got "
        f"{response.status_code} {response.text[:300]}"
    )
    return body_json(response) if response.content else None


def exact_keys(value: dict, expected: set[str], *, optional: set[str] = frozenset()) -> None:
    keys = set(value)
    assert expected <= keys <= expected | optional, f"keys {sorted(keys)} != {sorted(expected)} (+{sorted(optional)})"


def refused(ctx: JourneyContext, response: httpx.Response, *statuses: int, detail: str | None = None) -> dict:
    """A rejection: expected status, canonical envelope, no echo, never 500."""

    assert response.status_code != 500, (
        f"{response.request.method} {response.request.url.path} answered 500 for a refusal: {response.text[:300]}"
    )
    assert response.status_code in statuses, (
        f"{response.request.method} {response.request.url.path}: expected one of {statuses}, got "
        f"{response.status_code} {response.text[:300]}"
    )
    payload = body_json(response)
    assert isinstance(payload, dict) and set(payload) == ERROR_ENVELOPE_KEYS, f"non-canonical error keys {sorted(payload)}"
    assert isinstance(payload["error"], str) and payload["error"], payload
    assert payload["request_id"] == response.headers.get("x-request-id"), "the envelope must carry the server-minted id"
    if detail is not None:
        assert payload["detail"] == detail, payload
    text = response.text
    for value in ctx.sensitive():
        assert value not in text, f"error body echoed a sensitive value ({value[:12]}...)"
    return payload


def envelope_of(response: httpx.Response, *, error: str, detail: str) -> dict:
    """The exact canonical body a refusal must carry, request id included."""

    return {"error": error, "detail": detail, "request_id": response.headers["x-request-id"]}


def multipart(fields: dict[str, str], *, filename: str, content: bytes, media_type: str) -> tuple[bytes, str]:
    request = httpx.Request("POST", "http://multipart.invalid/", data=fields, files={"file": (filename, content, media_type)})
    return request.read(), request.headers["content-type"]


def upload(ctx: JourneyContext, *, path: str, purpose, owner: str, fields: dict[str, str], filename: str, content: bytes,
           media_type: str = "text/plain") -> httpx.Response:
    body, content_type = multipart(fields, filename=filename, content=content, media_type=media_type)
    return ctx.api.call("POST", path, purpose=purpose, owner=owner, body=body, content_type=content_type)


def key(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"[:64]


def chat_path(ctx: JourneyContext, channel: str, suffix: str = "") -> str:
    return f"/v1/chats/{ctx.api.chat_id(channel)}{suffix}"


def library_off(ctx: JourneyContext, response: httpx.Response) -> None:
    """Library routes on a runtime without the isolated library mounted.

    Every library route resolves a signed library actor first, and with no
    runtime mounted that is the one canonical 503 ``library_not_configured``
    (``library_api._runtime``).  The legacy parent-catalog branches that used
    to answer some of these paths were retired on 2026-10-06.  The private
    download, which used to answer 404 before resolving an actor, was removed
    on 2026-10-11 (no caller), so there is no exception left.
    """

    refused(ctx, response, 503, detail="library_not_configured")


def manual_upload_off(ctx: JourneyContext, response: httpx.Response) -> None:
    """A manual upload while the fallback is closed (M13, 2026-10-13).

    ``ManualUploadGateMiddleware`` answers after the signed gate verified the
    request and before FastAPI decodes its body or any identity is resolved,
    in every runtime: one canonical 503 ``manual_upload_disabled``.  The LMS
    sync is the primary source and never comes through these routes.
    """

    refused(ctx, response, 503, detail="manual_upload_disabled")


def bootstrap(ctx: JourneyContext) -> None:
    """Build the Raven side of the world: two students, two DM channels."""

    bridge = ctx.bridge
    bridge.add_channel(ctx.channel_a, owner=h.STUDENT_A)
    bridge.add_channel(ctx.channel_b, owner=h.STUDENT_B)
    ctx.ids["q_a"] = bridge.post(ctx.channel_a, QUESTION_A).message_id
    ctx.ids["q_b"] = bridge.post(ctx.channel_b, QUESTION_B).message_id


# ---------------------------------------------------------------------------
# 0 . Readiness
# ---------------------------------------------------------------------------


@step("GET", "/v1/health/chat/live")
def chat_live(ctx: JourneyContext) -> None:
    assert ok(ctx.api.call("GET", "/v1/health/chat/live")) == {"status": "ok"}


@step("GET", "/v1/health/chat/ready")
def chat_ready(ctx: JourneyContext) -> None:
    response = ctx.api.call("GET", "/v1/health/chat/ready")
    assert ok(response) == {"status": "ready"}


# ---------------------------------------------------------------------------
# 1a . data
# ---------------------------------------------------------------------------

_NODE_KEYS = {"id", "local_alias", "kind", "title", "display_title", "parent_id", "course_ref"}
_ACCEPTED_KEYS = {"job_id", "status", "file_id", "resource_id", "version_id"}


@step("GET", "/v1/data/library/tree")
def library_tree(ctx: JourneyContext) -> None:
    response = ctx.api.call("GET", "/v1/data/library/tree", purpose=LIB, owner=h.STUDENT_A)
    if not ctx.library:
        library_off(ctx, response)
        return
    items = ok(response)["items"]
    for item in items:
        exact_keys(item, _NODE_KEYS)
    aliases = {item["local_alias"] for item in items}
    assert {ctx.course_parent, ctx.chapter_ref} <= aliases
    assert {item["course_ref"] for item in items} == {ctx.course_ref}
    # A student without an enrolment sees no catalogue at all.
    refused(ctx, ctx.api.call("GET", "/v1/data/library/tree", purpose=LIB, owner=h.OUTSIDER), 403)


@step("POST", "/v1/data/documents")
def submit_document(ctx: JourneyContext, *, course_ref: str | None = None) -> None:
    if course_ref is None:
        course_ref = ctx.course_ref
    fields = {"course_ref": course_ref, "title": "My cardiology notes", "idempotency_key": key("upload-a")}
    # The same valid library request in every runtime: without the library
    # mounted the refusal is the missing runtime, never validation.
    response = upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_A, fields=fields,
                      filename="cardiology-notes.txt", content=PRIVATE_A_TEXT.encode())
    if not ctx.manual_uploads:
        manual_upload_off(ctx, response)
        return
    if not ctx.library:
        library_off(ctx, response)
        return
    accepted = ok(response, 202)
    exact_keys(accepted, _ACCEPTED_KEYS)
    assert accepted["status"] == "pending" and accepted["file_id"] is None
    UUID(accepted["job_id"]), UUID(accepted["resource_id"]), UUID(accepted["version_id"])
    ctx.ids.update(a_file=accepted["resource_id"], a_job=accepted["job_id"], a_version=accepted["version_id"])
    # Idempotent replay under the same key returns the same staged version.
    replay = upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_A, fields=fields,
                    filename="cardiology-notes.txt", content=PRIVATE_A_TEXT.encode())
    assert ok(replay, 202)["version_id"] == accepted["version_id"]
    # Student B's own private note: it must never surface for student A.
    b = ok(upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_B,
                  fields={"course_ref": course_ref, "title": "B secret notes", "idempotency_key": key("upload-b")},
                  filename="b-notes.txt", content=PRIVATE_B_TEXT.encode()), 202)
    ctx.ids.update(b_file=b["resource_id"], b_job=b["job_id"])
    # Negative paths: unsupported type, missing course, unenrolled student.
    refused(ctx, upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_A,
                        fields={"course_ref": course_ref, "idempotency_key": key("bad-type")},
                        filename="run.exe", content=b"MZ\x00", media_type="application/octet-stream"), 400)
    refused(ctx, upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_A,
                        fields={"idempotency_key": key("no-course")},
                        filename="n.txt", content=b"text"), 400)
    refused(ctx, upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.OUTSIDER,
                        fields={"course_ref": course_ref, "idempotency_key": key("outsider")},
                        filename="o.txt", content=b"outsider text"), 403)


def _library_row_counts(ctx: JourneyContext) -> tuple[int, ...]:
    from sqlalchemy import text

    with ctx.api.app.state.raven_chat_session_factory() as session:
        return tuple(
            session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in ("rag_library_resources", "rag_library_versions", "rag_library_jobs")
        )


_FILE_KEYS = {"file_id", "filename", "token_count", "storage_mode", "created_at", "status", "source_size_bytes",
              "content_type", "origin_chat_id"}


@step("GET", "/v1/data/my-files")
def list_my_files(ctx: JourneyContext) -> None:
    response = ctx.api.call("GET", "/v1/data/my-files", purpose=LIB, owner=h.STUDENT_A, params={"course_ref": ctx.course_ref})
    if not ctx.library:
        library_off(ctx, response)
        return
    page = ok(response)
    exact_keys(page, {"items", "next_cursor", "total"})
    ids = {item["file_id"] for item in page["items"]}
    for item in page["items"]:
        exact_keys(item, _FILE_KEYS)
        assert item["storage_mode"] == "library"
    assert ctx.ids["a_file"] in ids and ctx.ids["b_file"] not in ids
    mine = next(item for item in page["items"] if item["file_id"] == ctx.ids["a_file"])
    assert mine["filename"] == "cardiology-notes.txt" and mine["content_type"] == "text/plain"
    ctx.ids["my_files_size"] = mine["source_size_bytes"]
    assert mine["source_size_bytes"] == len(PRIVATE_A_TEXT.encode())
    b_ids = {item["file_id"] for item in ok(ctx.api.call(
        "GET", "/v1/data/my-files", purpose=LIB, owner=h.STUDENT_B, params={"course_ref": ctx.course_ref}))["items"]}
    assert ctx.ids["a_file"] not in b_ids and ctx.ids["b_file"] in b_ids
    refused(ctx, ctx.api.call("GET", "/v1/data/my-files", purpose=LIB, owner=h.STUDENT_A), 400)


@step("DELETE", "/v1/data/my-files/{file_id}")
def delete_my_file(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, ctx.api.call("DELETE", f"/v1/data/my-files/{uuid4()}", purpose=LIB, owner=h.STUDENT_A))
        return
    # A disposable upload, so the files the later steps search stay intact.
    doomed = ok(upload(ctx, path="/v1/data/documents", purpose=LIB, owner=h.STUDENT_A,
                       fields={"course_ref": ctx.course_ref, "idempotency_key": key("doomed")},
                       filename="doomed.txt", content=b"Temporary note about atrial fibrillation."), 202)
    ctx.api.settle()
    # Another student cannot delete it, and learns nothing about it.
    refused(ctx, ctx.api.call("DELETE", f"/v1/data/my-files/{doomed['resource_id']}", purpose=LIB, owner=h.STUDENT_B), 403, 404)
    deleted = ok(ctx.api.call("DELETE", f"/v1/data/my-files/{doomed['resource_id']}", purpose=LIB, owner=h.STUDENT_A), 202)
    exact_keys(deleted, {"status", "jobs"})
    assert deleted["status"] == "deletion_pending" and deleted["jobs"]
    assert {job["resource_id"] for job in deleted["jobs"]} == {doomed["resource_id"]}
    refused(ctx, ctx.api.call("DELETE", "/v1/data/my-files/not-a-uuid", purpose=LIB, owner=h.STUDENT_A), 400)


# ---------------------------------------------------------------------------
# 1b . admin-academic-resources (moderator authority)
# ---------------------------------------------------------------------------


def moderator(ctx: JourneyContext, method: str, path: str, **kwargs) -> httpx.Response:
    return ctx.api.call(method, path, purpose=LIB_ADMIN, owner=h.MODERATOR, **kwargs)


@step("GET", "/v1/admin/academic-resources/tree")
def admin_tree(ctx: JourneyContext) -> None:
    response = moderator(ctx, "GET", "/v1/admin/academic-resources/tree", params={"course_ref": ctx.course_ref})
    if not ctx.library:
        library_off(ctx, response)
        return
    items = ok(response)["items"]
    assert {item["local_alias"] for item in items} >= {ctx.course_parent, ctx.chapter_ref}
    # A service signature alone never proves moderator authority.
    refused(ctx, ctx.api.call("GET", "/v1/admin/academic-resources/tree", purpose=LIB_ADMIN, owner=h.STUDENT_A), 403)


@step("POST", "/v1/admin/academic-resources/chapters")
def admin_create_chapter(ctx: JourneyContext) -> None:
    payload = {"course_ref": ctx.course_ref, "parent_alias": ctx.course_parent, "title": "Arrhythmias"}
    response = moderator(ctx, "POST", "/v1/admin/academic-resources/chapters", json_body=payload)
    if not ctx.library:
        library_off(ctx, response)
        return
    node = ok(response, 201)
    exact_keys(node, _NODE_KEYS)
    assert node["kind"] == "chapter" and node["course_ref"] == ctx.course_ref and node["title"] == "Arrhythmias"
    ctx.ids["chapter_node"] = node["id"]
    refused(ctx, ctx.api.call("POST", "/v1/admin/academic-resources/chapters", purpose=LIB_ADMIN, owner=h.STUDENT_A,
                              json_body=payload), 403)


@step("POST", "/v1/admin/academic-resources")
def admin_submit_resource(ctx: JourneyContext) -> None:
    fields = {"course_ref": ctx.course_ref, "chapter_ref": ctx.chapter_ref, "title": "Heart failure guideline",
              "idempotency_key": key("public")}
    if ctx.lesson_ref:
        fields["lesson_ref"] = ctx.lesson_ref
    response = upload(ctx, path="/v1/admin/academic-resources", purpose=LIB_ADMIN, owner=h.MODERATOR, fields=fields,
                      filename="guideline.txt", content=PUBLIC_TEXT.encode())
    if not ctx.manual_uploads:
        manual_upload_off(ctx, response)
        return
    if not ctx.library:
        library_off(ctx, response)
        return
    accepted = ok(response, 202)
    exact_keys(accepted, _ACCEPTED_KEYS)
    ctx.ids.update(pub_resource=accepted["resource_id"], pub_version=accepted["version_id"], pub_job=accepted["job_id"])
    refused(ctx, upload(ctx, path="/v1/admin/academic-resources", purpose=LIB_ADMIN, owner=h.STUDENT_A,
                        fields={**fields, "idempotency_key": key("student-public")},
                        filename="g.txt", content=b"student tries to publish"), 403)


_RESOURCE_KEYS = {"id", "scope", "course_ref", "chapter_ref", "title", "publication_state", "active_version_id", "created_at"}


@step("GET", "/v1/admin/academic-resources")
def admin_list_resources(ctx: JourneyContext) -> None:
    response = moderator(ctx, "GET", "/v1/admin/academic-resources", params={"course_ref": ctx.course_ref})
    if not ctx.library:
        library_off(ctx, response)
        return
    items = ok(response)["items"]
    for item in items:
        exact_keys(item, _RESOURCE_KEYS)
        assert item["scope"] == "public"
    assert ctx.ids["pub_resource"] in {item["id"] for item in items}
    # Private resources never appear in the moderator's public list.
    assert ctx.ids["a_file"] not in {item["id"] for item in items}
    refused(ctx, moderator(ctx, "GET", "/v1/admin/academic-resources"), 422)


@step("GET", "/v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview")
def admin_preview(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "GET", f"/v1/admin/academic-resources/{uuid4()}/versions/{uuid4()}/preview"))
        return
    preview = ok(moderator(ctx, "GET", f"/v1/admin/academic-resources/{ctx.ids['pub_resource']}/versions/{ctx.ids['pub_version']}/preview"))
    assert preview["resource_id"] == ctx.ids["pub_resource"] and preview["indexed"] is True
    assert "ACE inhibitors reduce mortality" in preview["preview_text"]
    assert preview["chunks"] and all(chunk["text"] for chunk in preview["chunks"])
    refused(ctx, moderator(ctx, "GET", f"/v1/admin/academic-resources/{ctx.ids['pub_resource']}/versions/{ctx.ids['pub_version']}/preview",
                           params={"limit": 0}), 422)


@step("PATCH", "/v1/admin/academic-resources/{resource_id}/publication")
def admin_publication(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "PATCH", f"/v1/admin/academic-resources/{uuid4()}/publication", json_body={"published": True}))
        return
    path = f"/v1/admin/academic-resources/{ctx.ids['pub_resource']}/publication"
    refused(ctx, moderator(ctx, "PATCH", path, json_body={"published": True}), 400)
    published = ok(moderator(ctx, "PATCH", path, json_body={"published": True, "version_id": ctx.ids["pub_version"]}))
    exact_keys(published, {"resource_id", "resource_type", "title", "course_offering_id", "published", "status", "created_at"},
               optional={"exam_id"})
    assert published["published"] is True and published["status"] == "published"
    ctx.ids["pub_published"] = ctx.ids["pub_resource"]  # ask_question then requires it to be retrieved


@step("POST", "/v1/admin/academic-resources/{resource_id}/reindex")
def admin_reindex(ctx: JourneyContext) -> None:
    if not ctx.manual_uploads:
        manual_upload_off(ctx, moderator(ctx, "POST", f"/v1/admin/academic-resources/{uuid4()}/reindex"))
        return
    if not ctx.library:
        library_off(ctx, moderator(ctx, "POST", f"/v1/admin/academic-resources/{uuid4()}/reindex"))
        return
    accepted = ok(moderator(ctx, "POST", f"/v1/admin/academic-resources/{ctx.ids['pub_resource']}/reindex"), 202)
    assert accepted["resource_id"] == ctx.ids["pub_resource"]


@step("DELETE", "/v1/admin/academic-resources/{resource_id}")
def admin_delete_resource(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "DELETE", f"/v1/admin/academic-resources/{uuid4()}"))
        return
    fields = {"course_ref": ctx.course_ref, "chapter_ref": ctx.chapter_ref, "title": "Withdrawn handout",
              "idempotency_key": key("public-doomed")}
    if ctx.lesson_ref:
        fields["lesson_ref"] = ctx.lesson_ref
    doomed = ok(upload(ctx, path="/v1/admin/academic-resources", purpose=LIB_ADMIN, owner=h.MODERATOR,
                       fields=fields,
                       filename="withdrawn.txt", content=b"A handout that will be withdrawn."), 202)
    ctx.api.settle()
    deleted = ok(moderator(ctx, "DELETE", f"/v1/admin/academic-resources/{doomed['resource_id']}"), 202)
    assert deleted["status"] == "deletion_pending"


@step("PATCH", "/v1/admin/academic-resources/nodes/{node_id}")
def admin_rename_node(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "PATCH", f"/v1/admin/academic-resources/nodes/{uuid4()}", json_body={"title": "x"}))
        return
    node = ok(moderator(ctx, "PATCH", f"/v1/admin/academic-resources/nodes/{ctx.ids['chapter_node']}",
                        json_body={"title": "Arrhythmias (revised)"}))
    assert node["display_title"] == "Arrhythmias (revised)" and node["title"] == "Arrhythmias"


@step("DELETE", "/v1/admin/academic-resources/nodes/{node_id}")
def admin_delete_node(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "DELETE", f"/v1/admin/academic-resources/nodes/{uuid4()}"))
        return
    spare = ok(moderator(ctx, "POST", "/v1/admin/academic-resources/chapters",
                         json_body={"course_ref": ctx.course_ref, "parent_alias": ctx.course_parent, "title": "Spare"}), 201)
    response = moderator(ctx, "DELETE", f"/v1/admin/academic-resources/nodes/{spare['id']}")
    assert response.status_code == 204 and response.content == b""
    # An imported (non-local) chapter that holds resources cannot be deleted.
    tree = ok(moderator(ctx, "GET", "/v1/admin/academic-resources/tree", params={"course_ref": ctx.course_ref}))["items"]
    imported = next(item for item in tree if item["local_alias"] == ctx.chapter_ref)
    refused(ctx, moderator(ctx, "DELETE", f"/v1/admin/academic-resources/nodes/{imported['id']}"), 409, 400, 403)


@step("POST", "/v1/admin/academic-resources/web")
def admin_submit_web(ctx: JourneyContext) -> None:
    payload = {"course_ref": ctx.course_ref, "chapter_ref": ctx.chapter_ref, "title": "Society guideline (web)",
               "url": "https://guideline.api-flow.test/hf", "idempotency_key": key("public-web")}
    if ctx.lesson_ref:
        payload["lesson_ref"] = ctx.lesson_ref
    response = moderator(ctx, "POST", "/v1/admin/academic-resources/web", json_body=payload)
    if not ctx.manual_uploads:
        manual_upload_off(ctx, response)
        return
    if not ctx.library:
        library_off(ctx, response)
        return
    exact_keys(ok(response, 202), _ACCEPTED_KEYS)
    # Moved here from the student ``POST /v1/data/web`` step when that route
    # (no caller) was removed on 2026-10-11: this is now the only HTTP caller
    # of ``stage_web``.  A URL with credentials is refused before anything is
    # staged.
    refused(ctx, moderator(ctx, "POST", "/v1/admin/academic-resources/web", json_body={
        **payload, "url": "https://user:pw@guideline.api-flow.test/x", "idempotency_key": key("public-web-bad")}), 400, 422)
    # SSRF: a URL whose host is, or resolves to, a non-public address is
    # refused at submit time with the fixed 400 -- literal loopback, private
    # and link-local (cloud metadata) addresses, and DNS names that point at
    # them -- and nothing is staged for any of them.
    before = _library_row_counts(ctx)
    for index, url in enumerate((
        "http://127.0.0.1/admin",
        "http://10.20.30.40/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/admin",
        "https://loopback.api-flow.test/x",
        "https://intranet.api-flow.test/x",
        "https://metadata.api-flow.test/latest/meta-data/",
    )):
        response = moderator(ctx, "POST", "/v1/admin/academic-resources/web", json_body={
            **payload, "url": url, "title": "SSRF probe", "idempotency_key": key(f"public-web-ssrf-{index}")})
        refused(ctx, response, 400)
        assert url not in response.text and "SSRF probe" not in response.text
    assert _library_row_counts(ctx) == before, "a refused non-public URL staged library rows"


@step("GET", "/v1/admin/academic-resources/{resource_id}/versions")
def admin_versions(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, moderator(ctx, "GET", f"/v1/admin/academic-resources/{uuid4()}/versions"))
        return
    items = ok(moderator(ctx, "GET", f"/v1/admin/academic-resources/{ctx.ids['pub_resource']}/versions"))["items"]
    assert items, "a published resource lists its versions"
    for item in items:
        exact_keys(item, {"id", "version_number", "state", "source_name", "source_media_type", "source_kind", "indexed", "created_at"})
    assert any(item["id"] == ctx.ids["pub_version"] and item["indexed"] for item in items)


# ---------------------------------------------------------------------------
# 1c . processes
# ---------------------------------------------------------------------------


@step("GET", "/v1/processes/{job_id}")
def process_status(ctx: JourneyContext) -> None:
    if not ctx.library:
        library_off(ctx, ctx.api.call("GET", f"/v1/processes/{uuid4()}", purpose=LIB, owner=h.STUDENT_A))
        return
    status = ok(ctx.api.call("GET", f"/v1/processes/{ctx.ids['a_job']}", purpose=LIB, owner=h.STUDENT_A))
    exact_keys(status, {"job_id", "status", "subject_id", "subject_type", "error_code"})
    assert status == {"job_id": ctx.ids["a_job"], "status": "completed", "subject_id": ctx.ids["a_file"],
                      "subject_type": "library_resource", "error_code": None}
    refused(ctx, ctx.api.call("GET", f"/v1/processes/{ctx.ids['a_job']}", purpose=LIB, owner=h.STUDENT_B), 403, 404)


# ---------------------------------------------------------------------------
# 1d . admin-lms-sync (the bridge's LMS change notice, M13 T13)
# ---------------------------------------------------------------------------


class _RecordingLmsSyncRequester:
    """Stands in for T12's requester: records, and merges nothing itself."""

    def __init__(self) -> None:
        self.notices: list[Any] = []

    def request(self, notice: Any) -> None:
        self.notices.append(notice)


def _lms_notice(name: str = "api-flow-lesson-1", **overrides: Any) -> dict[str, Any]:
    return {"doctype": "Course Lesson", "name": name, "event": "update", "modified": "2026-10-12T09:30:00Z", **overrides}


@step("POST", "/v1/admin/lms-sync/notify")
def lms_sync_notify(ctx: JourneyContext) -> None:
    path = "/v1/admin/lms-sync/notify"

    def notify(body: Any, *, owner: str | None = h.LMS_SYNC_PRINCIPAL, purpose=LIB_ADMIN, channel: str | None = None):
        return ctx.api.call("POST", path, purpose=purpose, owner=owner, channel=channel, json_body=body)

    # Authority first, in every runtime: only the LMS sync principal, owner-only,
    # under the library-admin purpose.
    refused(ctx, ctx.api.call("POST", path, json_body=_lms_notice(), sign=False), 401)
    refused(ctx, notify(_lms_notice(), owner=h.STUDENT_A), 403, detail="forbidden")
    refused(ctx, notify(_lms_notice(), owner=h.MODERATOR), 403, detail="forbidden")
    refused(ctx, notify(_lms_notice(), channel=ctx.channel_a), 401)
    refused(ctx, notify(_lms_notice(), purpose=LIB), 401)
    refused(ctx, notify(_lms_notice(), purpose=ADMIN), 401)
    # A body that is not exactly a notice; the envelope echoes none of it.
    refused(ctx, notify(_lms_notice(extra=QUESTION_A)), 422, detail="Invalid request")
    refused(ctx, notify(_lms_notice(name=h.STUDENT_A, event="rename")), 422, detail="Invalid request")
    state = ctx.api.app.state
    installed = getattr(state, "lms_sync_requester", None)
    if not ctx.library:
        # A runtime without the library has no sync to request.
        assert installed is None, "a runtime without the library installed an LMS sync requester"
    if installed is None:
        # Fail closed: nothing recorded the notice, so it is not accepted.
        refused(ctx, notify(_lms_notice()), 503, detail="lms_sync_unavailable")
    recorder = _RecordingLmsSyncRequester()
    state.lms_sync_requester = recorder
    try:
        # A teacher saving a course in a hurry: every notice is accepted; the
        # requester, not the route, merges them into one sync.
        names = [f"api-flow-lesson-{index % 2}" for index in range(5)]
        for name in names:
            assert ok(notify(_lms_notice(name)), 202) == {"accepted": True}
        assert ok(notify(_lms_notice("api-flow-file", doctype="File", event="delete")), 202) == {"accepted": True}
    finally:
        state.lms_sync_requester = installed
    assert [notice.name for notice in recorder.notices] == [*names, "api-flow-file"]
    assert recorder.notices[-1].doctype == "File" and recorder.notices[-1].event == "delete"


# ---------------------------------------------------------------------------
# 3 . Ask a question
# ---------------------------------------------------------------------------


def job_body(ctx: JourneyContext, *, owner: str, channel: str, message_id: str, question: str, selection: bool) -> dict:
    payload = {"owner_user_id": owner, "channel_id": channel, "question_message_id": message_id,
               "source_revision": 0, "question": question}
    if selection and ctx.library:
        payload["library_selection"] = {
            "course_ref": ctx.course_ref,
            "chapter_refs": [ctx.chapter_ref],
            "private_resource_ids": [ctx.ids["a_file"]] if owner == h.STUDENT_A else [],
        }
    return payload


def jobs(ctx: JourneyContext, path: str, payload: dict, *, owner: str, channel: str) -> httpx.Response:
    return ctx.api.call("POST", path, purpose=JOBS, owner=owner, channel=channel, json_body=payload)


def status_body(owner: str, channel: str, message_id: str) -> dict:
    return {"owner_user_id": owner, "channel_id": channel, "question_message_id": message_id, "source_revision": 0}


def reply_body(owner: str, channel: str, reply: str) -> dict:
    return {"owner_user_id": owner, "channel_id": channel, "reply_message_id": reply}


def _posted(ctx: JourneyContext, channel: str, content: str):
    if not ctx.rest_source:
        return ctx.bridge.post(channel, content)
    from types import SimpleNamespace
    name = ctx.api.world.frappe.post(channel, h.STUDENT_A, content)
    return SimpleNamespace(message_id=name, content=content)


def _rest_reply(ctx: JourneyContext, message_id: str, job_id: str):
    from sqlalchemy import text
    from scr.shared.bidi import _strip_marks

    frappe = ctx.api.world.frappe
    [row] = frappe.replies(message_id)
    source = frappe.site.documents["Raven Message"][message_id]
    assert row["owner"] == frappe.assistant and row["channel_id"] == source["channel_id"]
    assert row["linked_message"] == message_id and row["text"]
    assert isinstance(row["content"], str) and row["content"]
    with ctx.api.app.state.raven_chat_session_factory() as session:
        job = session.execute(text("SELECT raven_reply_message_id, owner_user_id, channel_id, question_digest "
                                   "FROM rag_chat_jobs WHERE id = :id"), {"id": job_id}).one()
    assert row["name"] == job.raven_reply_message_id and job.channel_id == row["channel_id"]
    return row, _strip_marks(row["content"]), job


@step("POST", "/v1/raven/jobs")
def ask_question(ctx: JourneyContext) -> None:
    payload = job_body(ctx, owner=h.STUDENT_A, channel=ctx.channel_a, message_id=ctx.ids["q_a"], question=QUESTION_A, selection=True)
    if ctx.library:
        # Someone else's private resource id is refused, not silently ignored,
        # and nothing durable is accepted for it.  Moved here from the
        # retrieval-only ``POST /v1/nlp/search`` step when that route (no
        # caller) was removed on 2026-10-11; the selection is authorized before
        # the job is accepted (``resolve_native_library_selection``).
        foreign = {**payload, "library_selection": {**payload["library_selection"],
                                                    "private_resource_ids": [ctx.ids["b_file"]]}}
        refused(ctx, jobs(ctx, "/v1/raven/jobs", foreign, owner=h.STUDENT_A, channel=ctx.channel_a), 403, 404)
        refused(ctx, jobs(ctx, "/v1/raven/jobs/status", status_body(h.STUDENT_A, ctx.channel_a, ctx.ids["q_a"]),
                          owner=h.STUDENT_A, channel=ctx.channel_a), 404)
    requests_before = len(ctx.gateway.chat_requests)
    rerank_before = len(ctx.gateway.rerank_requests)
    embed_before = len(ctx.gateway.embedding_inputs)
    response = jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=ctx.channel_a)
    accepted = ok(response, 202)
    exact_keys(accepted, {"job_id", "reply_message_id", "status", "source_revision"})
    assert accepted["status"] == "pending" and accepted["source_revision"] == 0
    ctx.ids.update(job_a=accepted["job_id"], reply_uuid_a=accepted["reply_message_id"])
    # A resubmission of the same verified source is the same durable job.
    again = ok(jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=ctx.channel_a), 202)
    assert again["job_id"] == accepted["job_id"]
    # A question text that differs from what Raven stored is a conflict.
    refused(ctx, jobs(ctx, "/v1/raven/jobs", {**payload, "question": "something else"}, owner=h.STUDENT_A, channel=ctx.channel_a), 409)
    # Student B asks too (plain chat, no library selection).
    b = ok(jobs(ctx, "/v1/raven/jobs", job_body(ctx, owner=h.STUDENT_B, channel=ctx.channel_b, message_id=ctx.ids["q_b"],
                                                question=QUESTION_B, selection=False), owner=h.STUDENT_B, channel=ctx.channel_b), 202)
    ctx.ids["job_b"] = b["job_id"]
    ctx.api.settle()
    if ctx.rest_source:
        row, reply, job = _rest_reply(ctx, ctx.ids["q_a"], accepted["job_id"])
        assert job.owner_user_id == h.STUDENT_A and job.channel_id == ctx.channel_a
        assert job.question_digest == hashlib.sha256(QUESTION_A.encode()).hexdigest()
        assert "BRAVO-SEVEN" not in row["text"]
        reply_id = row["name"]
    else:
        deliveries = {d["job_id"]: d for d in ctx.bridge.deliveries}
        assert accepted["job_id"] in deliveries, "the answer was never delivered to Raven"
        delivered = deliveries[accepted["job_id"]]
        assert delivered["owner_user_id"] == h.STUDENT_A and delivered["channel_id"] == ctx.channel_a
        assert delivered["question_digest"] == hashlib.sha256(QUESTION_A.encode()).hexdigest()
        reply, reply_id = delivered["reply"], delivered["reply_message_id"]
    assert reply.strip(), "an empty reply was delivered"
    assert "BRAVO-SEVEN" not in reply, "student B's private note leaked into A's answer"
    ctx.ids["reply_a"] = str(reply_id)
    ctx.ids["reply_text_a"] = reply
    if ctx.library:
        # The labels of the sources actually sent in A's answer prompt.  B's
        # plain-chat job and the title/summary completions carry none.
        labelled = [
            _fakes.source_labels(request.get("messages") or [])
            for request in ctx.gateway.chat_requests[requests_before:]
        ]
        labelled = [labels for labels in labelled if labels]
        assert len(labelled) == 1, f"expected exactly one labelled answer prompt, saw {len(labelled)}"
        ctx.ids["sent_labels_a"] = sorted(set(labelled[0]), key=lambda label: int(label[1:]))
        # The prompt actually sent to the model held only authorized evidence.
        prompt = json.dumps([r for r in ctx.gateway.chat_requests if r.get("request_id")], ensure_ascii=False)
        assert "BRAVO-SEVEN" not in prompt, "student B's private note reached A's model prompt"
        assert "Loop diuretics relieve congestion" in prompt, "A's selected private evidence never reached the prompt"
        # Retrieval drew only on authorized sources: A's selected private file
        # and, once the moderator has published it (``admin_publication``),
        # the public resource in the selected chapter -- which must then be
        # retrieved too.  This positive check was the ``POST /v1/nlp/search``
        # step's (``{a_file, pub_resource} <= resources``) until that route
        # (no caller) was removed on 2026-10-11; the citations checks below
        # only bound the titles from above.  Partial journeys (test_40,
        # test_90) ask before anything is published.
        published = ctx.ids.get("pub_published")
        expected = {(ctx.ids["a_file"], "private")} | ({(published, "public")} if published else set())
        retrieved = _retrieved_resources(ctx, ctx.ids["q_a"])
        assert {resource for resource, _scope in retrieved} <= {resource for resource, _scope in expected}, \
            f"a hit came from an unselected or unpublished source: {retrieved}"
        assert expected <= retrieved, f"an authorized source was not retrieved: {expected - retrieved}"
        if published:
            assert "Diuretics relieve congestion and breathlessness" in prompt, \
                "the published public guideline in the selected chapter never reached the prompt"
        # M9.7 (MVP-2.3), on the wire: the reranker scores the student's bare
        # question, while the search embedding keeps its ``user:`` label.
        # B's plain-chat job neither embeds nor reranks.
        reranked = ctx.gateway.rerank_requests[rerank_before:]
        assert reranked, "the selected-library answer was never reranked"
        assert {request["query"] for request in reranked} == {QUESTION_A.strip()}, \
            "the reranker read something other than the bare question"
        assert any(f"user: {QUESTION_A.strip()}" in texts for texts in ctx.gateway.embedding_inputs[embed_before:]), \
            "the search embedding no longer carries the labelled query"


def _retrieved_resources(ctx: JourneyContext, question_message_id: str) -> set[tuple[str, str]]:
    """``(resource id, scope)`` of every ``retrieval_results`` row recorded for one question."""

    from sqlalchemy import select

    from scr.DB.models.retrieval_result import RetrievalResult

    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(
            select(RetrievalResult.rag_library_resource_id, RetrievalResult.rag_library_scope)
            .where(RetrievalResult.raven_query_message_id == question_message_id)
        ).all()
    return {(str(UUID(str(resource))), scope) for resource, scope in rows if resource is not None}


_STATUS_KEYS = {"job_id", "status", "updated_at", "terminal"}


@step("POST", "/v1/raven/jobs/status")
def job_status(ctx: JourneyContext) -> None:
    payload = status_body(h.STUDENT_A, ctx.channel_a, ctx.ids["q_a"])
    response = jobs(ctx, "/v1/raven/jobs/status", payload, owner=h.STUDENT_A, channel=ctx.channel_a)
    status = ok(response)
    exact_keys(status, _STATUS_KEYS)
    assert status["job_id"] == ctx.ids["job_a"] and status["status"] == "delivered"
    assert status["updated_at"].endswith("Z")
    terminal = status["terminal"]
    assert terminal is not None and terminal["outcome"] in {"model", "outside_sources"}
    declared = _declared(ctx.ids["reply_text_a"])
    if ctx.library:
        # M5.3: in a library answer the declaration is in the delivered text
        # exactly when the outcome says it is not from the selected sources.
        assert declared == (terminal["outcome"] == "outside_sources"), (terminal, ctx.ids["reply_text_a"][-120:])
        # The default script cites the first source sent: a grounded answer.
        assert terminal["outcome"] == "model" and not declared
    else:
        # Plain chat has no selected sources, so M5.3's outcome does not apply
        # (it stays ``model``); since 3c2b076 every uncited reply still closes
        # with the no-sources footer.
        assert terminal["outcome"] == "model", terminal
        # Student-modes plan 2026-11-09 (owner): no footer at all.
        assert not ctx.ids["reply_text_a"].endswith(outside_sources_footer("en", "general")), ctx.ids["reply_text_a"][-120:]
    # Student B cannot read A's job, even naming A's channel under B's claims.
    other = jobs(ctx, "/v1/raven/jobs/status", status_body(h.STUDENT_B, ctx.channel_a, ctx.ids["q_a"]),
                 owner=h.STUDENT_B, channel=ctx.channel_a)
    refused(ctx, other, 404, detail="not_found")
    assert QUESTION_A not in other.text and ctx.ids["job_a"] not in other.text


@step("POST", "/v1/raven/jobs/cancel-uncertain")
def cancel_uncertain(ctx: JourneyContext) -> None:
    payload = status_body(h.STUDENT_A, ctx.channel_a, ctx.ids["q_a"])
    response = jobs(ctx, "/v1/raven/jobs/cancel-uncertain", payload, owner=h.STUDENT_A, channel=ctx.channel_a)
    # A delivered answer is not uncertain.
    refused(ctx, response, 409, detail="job_not_uncertain")
    # An upstream 5xx after dispatch leaves the outcome uncertain; the student
    # can then acknowledge it without regenerating.
    question = _posted(ctx, ctx.channel_a, "Is digoxin first line?")
    ctx.gateway.script.mode = "http_500"
    try:
        # A conversation that used a library selection must keep one.
        ok(jobs(ctx, "/v1/raven/jobs", job_body(ctx, owner=h.STUDENT_A, channel=ctx.channel_a, message_id=question.message_id,
                                                 question=question.content, selection=True),
                owner=h.STUDENT_A, channel=ctx.channel_a), 202)
        ctx.api.settle()
    finally:
        ctx.gateway.script.mode = "echo"
    status = ok(jobs(ctx, "/v1/raven/jobs/status", status_body(h.STUDENT_A, ctx.channel_a, question.message_id),
                     owner=h.STUDENT_A, channel=ctx.channel_a))
    ctx.ids["uncertain_state"] = status["status"]
    assert status["status"] == "uncertain", status
    cancelled = ok(jobs(ctx, "/v1/raven/jobs/cancel-uncertain", status_body(h.STUDENT_A, ctx.channel_a, question.message_id),
                        owner=h.STUDENT_A, channel=ctx.channel_a))
    assert cancelled == {"status": "cancelled"}
    after = ok(jobs(ctx, "/v1/raven/jobs/status", status_body(h.STUDENT_A, ctx.channel_a, question.message_id),
                    owner=h.STUDENT_A, channel=ctx.channel_a))
    assert after["status"] == "cancelled"


BRIDGE_CITATION_KEY_SETS = (
    {"label", "title", "page_number_zero_based", "rank", "scope"},
    {"label", "title", "page_number_zero_based", "page_numbers_zero_based", "rank", "scope"},
    {"label", "title", "page_numbers_zero_based", "rank", "scope"},
)


def assert_fixture_human_references(reply: str, citations: list[dict]) -> None:
    """Exact text-file fixture metadata, independently of DTO title presentation.

    core._index_context deliberately omits private resource_title from Qdrant;
    the renderer uses its uploaded filename. Public metadata keeps its title.
    Both fixtures belong to Cardiology; only the public one has a chapter.
    Neither text file has a page, so no page number may be fabricated.
    """
    names = {
        "My cardiology notes": "cardiology-notes.txt",
        "Heart failure guideline": "Heart failure guideline",
    }
    # The owner's display (2026-11-01): the answer carries ``{{n}}``, numbered
    # in order of first citation, and the block maps ``• {{n}}<book>`` (book
    # and page only; a text file has no page).
    opening = CITED_SOURCES_SEPARATOR + CITED_SOURCES_HEADER + "\n"
    body, separator, block = reply.partition(opening)
    assert not _cited_markers(reply), "internal citation label leaked to the student"
    assert bool(separator) is bool(citations)
    lines = block.splitlines() if separator else []
    assert len(lines) == len(citations)
    assert lines == [f"• {{{{{number}}}}}{line[len(f'• {{{{{number}}}}}'):]}" for number, line in enumerate(lines, 1)]
    assert sorted(line.split("}}", 1)[1] for line in lines) == sorted(names[c["title"]] for c in citations)
    for number in range(1, len(lines) + 1):
        assert "{{%d}}" % number in body, "inline numbered reference is missing"
    for citation in citations:
        assert citation.get("page_number_zero_based") is None
        assert not citation.get("page_numbers_zero_based")


def _authorized_titles(ctx: JourneyContext) -> set[str]:
    return {"My cardiology notes", "Heart failure guideline"}


@step("POST", "/v1/raven/jobs/citations")
def job_citations(ctx: JourneyContext) -> None:
    payload = status_body(h.STUDENT_A, ctx.channel_a, ctx.ids["q_a"])
    response = jobs(ctx, "/v1/raven/jobs/citations", payload, owner=h.STUDENT_A, channel=ctx.channel_a)
    if not ctx.library:
        # Documented: 404 when no delivered library citations exist.
        refused(ctx, response, 404, detail="not_found")
        return
    result = ok(response)
    exact_keys(result, {"state", "citations"})
    _check_citations(ctx, result)
    other = jobs(ctx, "/v1/raven/jobs/citations", status_body(h.STUDENT_B, ctx.channel_a, ctx.ids["q_a"]),
                 owner=h.STUDENT_B, channel=ctx.channel_a)
    refused(ctx, other, 404, detail="not_found")
    assert "Heart failure guideline" not in other.text


_CITED_MARKER = re.compile(r"\[(S[1-9][0-9]*)\]")


def _cited_markers(reply_text: str) -> set[str]:
    """The ``[S#]`` labels the delivered reply text actually cites."""

    return set(_CITED_MARKER.findall(reply_text))


def _check_citations(ctx: JourneyContext, result: dict) -> None:
    citations = result["citations"]
    if not ctx.library:
        assert citations == [], "a chat with no library selection cannot cite library sources"
        return
    assert result["state"] == "available" and citations, result
    labels = [item["label"] for item in citations]
    assert len(set(labels)) == len(labels) and all(label[:1] == "S" and label[1:].isdigit() for label in labels), labels
    # The displayed sources are exactly the ones the delivered answer cites
    # (M5.8): equality with the reply's markers, never merely a subset, and
    # never a label that was not sent.  Retrieved-but-uncited sources stay in
    # ``retrieval_results`` for audit (``_retrieved_resources``) and are not
    # shown.  The equality is the worker's, not the fake's: free text records
    # the markers left after grouped lists whose labels were all sent are
    # normalized and unknown labels stripped (a range such as ``[S2-S4]`` is
    # medical notation and is never a citation); structured records the
    # declared labels the text also marks inline, and its parser refuses any
    # inline marker, canonical or grouped, naming an undeclared label.
    # The fake here always marks every declared label, so the edge cases --
    # repeated, grouped, ranges, declared-but-unmarked -- are pinned in
    # ``test_50_answer_quality.py``, not by this step.
    sent = set(ctx.ids["sent_labels_a"])
    assert not _cited_markers(ctx.ids["reply_text_a"]), "internal labels leaked to final answer"
    assert all(item["title"] in ctx.ids["reply_text_a"] for item in citations)
    assert set(labels) <= sent, (labels, sent)
    if len(sent) >= 2:
        assert len(citations) < len(sent), "a retrieved source the answer did not cite was displayed"
    assert all(item["rank"] == int(item["label"][1:]) for item in citations), "a citation was renumbered"
    for item in citations:
        # The Raven bridge accepts exactly these key sets and drops the whole
        # citation response on any other (events.py ``library_citations``).
        assert set(item) in BRIDGE_CITATION_KEY_SETS, sorted(item)
        assert item["title"] in _authorized_titles(ctx), f"citation names a source A was never authorized for: {item['title']!r}"
        assert item["scope"] in {"public", "private"}
    assert [item["rank"] for item in citations] == sorted(item["rank"] for item in citations)


@step("POST", "/v1/raven/jobs/citations/reply")
def reply_citations(ctx: JourneyContext) -> None:
    result = ok(jobs(ctx, "/v1/raven/jobs/citations/reply", reply_body(h.STUDENT_A, ctx.channel_a, ctx.ids["reply_a"]),
                     owner=h.STUDENT_A, channel=ctx.channel_a))
    exact_keys(result, {"state", "citations"})
    if ctx.library:
        _check_citations(ctx, result)
    else:
        assert result["citations"] == []
    # Another student's claim over A's reply yields nothing.
    other = jobs(ctx, "/v1/raven/jobs/citations/reply", reply_body(h.STUDENT_B, ctx.channel_a, ctx.ids["reply_a"]),
                 owner=h.STUDENT_B, channel=ctx.channel_a)
    if other.status_code == 200:
        assert other.json()["citations"] == [] and other.json()["state"] != "available", other.text
    else:
        refused(ctx, other, 404)


@step("POST", "/v1/raven/jobs/relevance/reply")
def reply_relevance(ctx: JourneyContext) -> None:
    result = ok(jobs(ctx, "/v1/raven/jobs/relevance/reply", reply_body(h.STUDENT_A, ctx.channel_a, ctx.ids["reply_a"]),
                     owner=h.STUDENT_A, channel=ctx.channel_a))
    exact_keys(result, {"state", "sources"})
    if not ctx.library:
        assert result["sources"] == []
        return
    assert result["state"] == "available" and result["sources"]
    # Relevance follows the displayed citations: only the cited sources.
    displayed = ok(jobs(ctx, "/v1/raven/jobs/citations/reply",
                        reply_body(h.STUDENT_A, ctx.channel_a, ctx.ids["reply_a"]),
                        owner=h.STUDENT_A, channel=ctx.channel_a))
    _check_citations(ctx, displayed)
    assert {source["label"] for source in result["sources"]} == {
        item["label"] for item in displayed["citations"]
    }
    for source in result["sources"]:
        exact_keys(source, {"label"}, optional={"reranker_score", "reranker_relevance", "reranker_relevance_transform"})
        if "reranker_relevance" in source:
            assert 0.0 <= source["reranker_relevance"] <= 1.0
            assert source["reranker_relevance_transform"] == "sigmoid-v1"
        assert set(source) & {"title", "text"} == set(), "relevance must stay label-only"


def outside_sources_footer(language: str, kind: str = "no_match") -> str:
    """The closing line of an uncited reply (2026-11-05): ``general`` with no material, ``no_match`` with one."""

    return OUTSIDE_SOURCES_SEPARATOR + GENERAL_KNOWLEDGE_FOOTERS[kind][language]


def _declared(reply_text: str) -> bool:
    """Whether a delivered reply is declared outside the sources (M5.3, by the product's own check)."""

    return outside_sources_declared(reply_text)


@step("POST", "/v1/raven/jobs/terminal/reply")
def reply_terminal(ctx: JourneyContext) -> None:
    result = ok(jobs(ctx, "/v1/raven/jobs/terminal/reply", reply_body(h.STUDENT_A, ctx.channel_a, ctx.ids["reply_a"]),
                     owner=h.STUDENT_A, channel=ctx.channel_a))
    exact_keys(result, {"state", "terminal"})
    assert result["state"] == "available"
    exact_keys(result["terminal"], {"outcome", "finish_reason", "fallback_status"}, optional={"observation_kind"})
    if ctx.library:
        assert result["terminal"]["outcome"] == "model"
        # M5.3 leg: a question the selected sources do not answer (the model
        # cites none of what it was sent) is delivered under the declaration,
        # its terminal says so, and it displays no source.
        question = _posted(ctx, ctx.channel_a, "Which symptoms does congestion in heart failure cause?")
        ctx.gateway.script.cite = "none"
        try:
            accepted = ok(jobs(ctx, "/v1/raven/jobs", job_body(ctx, owner=h.STUDENT_A, channel=ctx.channel_a,
                                                     message_id=question.message_id, question=question.content,
                                                     selection=True),
                    owner=h.STUDENT_A, channel=ctx.channel_a), 202)
            ctx.api.settle()
        finally:
            ctx.gateway.script.cite = "first"
        if ctx.rest_source:
            row, reply, _ = _rest_reply(ctx, question.message_id, accepted["job_id"])
            delivered = {"reply": reply, "reply_message_id": row["name"]}
        else:
            delivered = next(d for d in ctx.bridge.deliveries if d["question_message_id"] == question.message_id)
        # Student-modes plan 2026-11-09 (owner): no fixed footer or declaration;
        # the terminal still records the answer as outside the sources.
        assert not delivered["reply"].endswith(outside_sources_footer("en")), delivered["reply"][-120:]
        assert not _declared(delivered["reply"]), delivered["reply"][-120:]
        outside = reply_body(h.STUDENT_A, ctx.channel_a, str(delivered["reply_message_id"]))
        terminal = ok(jobs(ctx, "/v1/raven/jobs/terminal/reply", outside, owner=h.STUDENT_A, channel=ctx.channel_a))
        assert terminal["state"] == "available" and terminal["terminal"]["outcome"] == "outside_sources", terminal
        cited = ok(jobs(ctx, "/v1/raven/jobs/citations/reply", outside, owner=h.STUDENT_A, channel=ctx.channel_a))
        assert cited == {"state": "available", "citations": []}, cited
    unknown = jobs(ctx, "/v1/raven/jobs/terminal/reply", reply_body(h.STUDENT_A, ctx.channel_a, "reply-does-not-exist"),
                   owner=h.STUDENT_A, channel=ctx.channel_a)
    if unknown.status_code == 200:
        assert unknown.json() == {"state": "none", "terminal": None}, unknown.text
    else:
        refused(ctx, unknown, 404)


# ---------------------------------------------------------------------------
# 4 . Conversation readback
# ---------------------------------------------------------------------------


def meta(ctx: JourneyContext, method: str, path: str, *, owner: str = h.STUDENT_A, channel: str | None = None, **kwargs):
    return ctx.api.call(method, path, purpose=META, owner=owner, channel=channel or ctx.channel_a, **kwargs)


@step("GET", "/v1/chats/{chat_id}")
def chat_header(ctx: JourneyContext) -> None:
    response = meta(ctx, "GET", chat_path(ctx, ctx.channel_a))
    header = ok(response)
    exact_keys(header, {"source", "chat_id", "native_conversation", "title", "title_source", "created_at",
                        "last_activity_at", "last_activity_is_creation_fallback"})
    assert header["source"] == "native" and header["chat_id"] is None
    assert header["native_conversation"] == {"site": h.SITE, "conversation_channel_id": ctx.channel_a}
    assert header["created_at"].endswith("Z") and header["last_activity_at"] >= header["created_at"]
    # The path's chat id must match the signed channel; B's channel under A's path is 404.
    refused(ctx, meta(ctx, "GET", chat_path(ctx, ctx.channel_a), owner=h.STUDENT_B, channel=ctx.channel_b), 404)
    refused(ctx, meta(ctx, "GET", chat_path(ctx, ctx.channel_a), owner=h.STUDENT_B, channel=ctx.channel_a), 404)
    refused(ctx, meta(ctx, "GET", "/v1/chats/not-a-uuid"), 422)


@step("PATCH", "/v1/chats/{chat_id}")
def chat_rename(ctx: JourneyContext) -> None:
    assert len(ARABIC_TITLE) == 200 and len(ARABIC_TITLE.encode("utf-8")) > 255
    response = meta(ctx, "PATCH", chat_path(ctx, ctx.channel_a), json_body={"title": ARABIC_TITLE})
    renamed = ok(response)
    assert renamed["title"] == ARABIC_TITLE and renamed["title_source"] == "manual"
    assert ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_a)))["title"] == ARABIC_TITLE
    # 256 characters is over the repository's 255-character limit.
    refused(ctx, meta(ctx, "PATCH", chat_path(ctx, ctx.channel_a), json_body={"title": "ق" * 256}), 422)
    refused(ctx, meta(ctx, "PATCH", chat_path(ctx, ctx.channel_a), json_body={"title": ARABIC_TITLE, "pinned": True}), 422)


@step("GET", "/v1/chats/{chat_id}/messages")
def chat_messages(ctx: JourneyContext) -> None:
    response = meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/messages"), params={"limit": 2})
    page = ok(response)
    exact_keys(page, {"messages", "next_cursor", "has_more"})
    assert len(page["messages"]) == 2 and page["has_more"] is True and page["next_cursor"]
    seen = list(page["messages"])
    while page["has_more"]:
        page = ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/messages"), params={"limit": 2, "before": page["next_cursor"]}))
        seen.extend(page["messages"])
    for item in seen:
        assert item["source"] == "native" and item["message_id"] is None
        assert item["native_message"]["conversation_channel_id"] == ctx.channel_a
    timestamps = [item["timestamp"] for item in seen]
    assert timestamps == sorted(timestamps, reverse=True), "history is not newest-first"
    contents = [item["content"] for item in seen]
    assert QUESTION_A in contents and ctx.ids["reply_text_a"] in contents
    assert QUESTION_B not in contents, "another student's message appeared in A's history"
    roles = {item["native_message"]["message_id"]: item["role"] for item in seen}
    assert roles[ctx.ids["q_a"]] == "user" and roles[ctx.ids["reply_a"]] == "assistant"
    # A cursor minted for A's channel is refused for B's.
    first = ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/messages"), params={"limit": 1}))
    refused(ctx, meta(ctx, "GET", chat_path(ctx, ctx.channel_b, "/messages"), owner=h.STUDENT_B, channel=ctx.channel_b,
                      params={"limit": 1, "before": first["next_cursor"]}), 422)
    refused(ctx, meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/messages"), params={"limit": 101}), 422)


# ---------------------------------------------------------------------------
# 5 . Memory, feedback, activity
# ---------------------------------------------------------------------------


_FACT_KEYS = {"source", "fact_id", "source_chat_id", "source_message_id", "native_source", "kind", "content",
              "approved_at", "last_used_at", "expires_at"}


@step("GET", "/v1/chats/{chat_id}/memory/facts")
def memory_list(ctx: JourneyContext) -> None:
    response = meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/memory/facts"))
    assert ok(response) == {"facts": []}


@step("POST", "/v1/chats/{chat_id}/memory/facts")
def memory_approve(ctx: JourneyContext) -> None:
    # A ``legacy`` locator names a retired projection row; the native runtime
    # refuses it as an invalid fact rather than reading anything.
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/memory/facts"),
                      json_body={"source": "legacy", "source_message_id": str(uuid4())}), 422)
    # The expiry is set at approval, the only live way to give a fact one
    # since ``PATCH .../memory/facts/{fact_id}`` (no caller) was removed on
    # 2026-10-11.  A past expiry is refused.
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/memory/facts"),
                      json_body={"source": "native", "native_source_message_id": ctx.ids["q_a"], "kind": "preference",
                                 "expires_at": "2001-01-01T00:00:00Z"}), 422)
    expires = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)
    fact = ok(meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/memory/facts"),
                   json_body={"source": "native", "native_source_message_id": ctx.ids["q_a"], "kind": "preference",
                              "expires_at": expires.isoformat()}))
    exact_keys(fact, _FACT_KEYS)
    assert fact["source"] == "native" and fact["content"] == QUESTION_A
    assert datetime.fromisoformat(fact["expires_at"].replace("Z", "+00:00")) == expires
    assert fact["native_source"] == {"site": h.SITE, "conversation_channel_id": ctx.channel_a, "message_id": ctx.ids["q_a"]}
    ctx.ids["fact"] = fact["fact_id"]
    listed = ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/memory/facts")))["facts"]
    assert [item["fact_id"] for item in listed] == [fact["fact_id"]]
    # An assistant message is not the student's own statement.
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/memory/facts"),
                      json_body={"source": "native", "native_source_message_id": ctx.ids["reply_a"]}), 404, 422)
    # Another student's message cannot become A's memory.
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/memory/facts"),
                      json_body={"source": "native", "native_source_message_id": ctx.ids["q_b"]}), 404, 422)
    # B never sees A's fact.
    b_facts = ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_b, "/memory/facts"), owner=h.STUDENT_B, channel=ctx.channel_b))["facts"]
    assert ctx.ids["fact"] not in {item["fact_id"] for item in b_facts}


@step("DELETE", "/v1/chats/{chat_id}/memory/facts/{fact_id}")
def memory_delete(ctx: JourneyContext) -> None:
    refused(ctx, meta(ctx, "DELETE", chat_path(ctx, ctx.channel_b, f"/memory/facts/{ctx.ids['fact']}"), owner=h.STUDENT_B,
                      channel=ctx.channel_b), 404)
    assert ok(meta(ctx, "DELETE", chat_path(ctx, ctx.channel_a, f"/memory/facts/{ctx.ids['fact']}"))) == {"status": "deleted"}
    assert ok(meta(ctx, "GET", chat_path(ctx, ctx.channel_a, "/memory/facts"))) == {"facts": []}
    refused(ctx, meta(ctx, "DELETE", chat_path(ctx, ctx.channel_a, f"/memory/facts/{ctx.ids['fact']}")), 404)


@step("PATCH", "/v1/chats/{chat_id}/messages/{message_id}/feedback")
def message_feedback(ctx: JourneyContext) -> None:
    path = chat_path(ctx, ctx.channel_a, f"/messages/{ctx.ids['reply_a']}/feedback")
    assert ok(meta(ctx, "PATCH", path, json_body={"feedback": "like", "reason_code": "helpful"})) == {"status": "updated"}
    assert ok(meta(ctx, "PATCH", path, json_body={"feedback": None})) == {"status": "updated"}
    # A user message is not rateable; another student cannot rate A's reply.
    refused(ctx, meta(ctx, "PATCH", chat_path(ctx, ctx.channel_a, f"/messages/{ctx.ids['q_a']}/feedback"),
                      json_body={"feedback": "like"}), 404, 409, 422)
    refused(ctx, meta(ctx, "PATCH", chat_path(ctx, ctx.channel_b, f"/messages/{ctx.ids['reply_a']}/feedback"), owner=h.STUDENT_B,
                      channel=ctx.channel_b, json_body={"feedback": "dislike"}), 404)
    refused(ctx, meta(ctx, "PATCH", path, json_body={"feedback": "love"}), 422)


@step("POST", "/v1/chats/{chat_id}/events")
def chat_events(ctx: JourneyContext) -> None:
    event = {"ui_session_id": str(uuid4()), "event_id": str(uuid4()), "event_type": "open"}
    response = meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/events"), json_body=event)
    assert ok(response) == {"status": "recorded"}
    assert ok(meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/events"), json_body=event)) == {"status": "deduplicated"}
    # The same event id with other immutable data is a conflict, as before.
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/events"),
                      json_body={**event, "event_type": "close"}), 409)
    refused(ctx, meta(ctx, "POST", chat_path(ctx, ctx.channel_a, "/events"), json_body={**event, "event_type": "scroll"}), 422)
    # M8.2: the event is not stored (``chat_events`` was dropped).
    from sqlalchemy import inspect

    with ctx.api.app.state.raven_chat_session_factory() as session:
        assert "chat_events" not in set(inspect(session.connection()).get_table_names())


LMS_COURSE_A = "api-flow-lms-cardiology"
DM_A_LMS = "dm-api-flow-a-lms"
THREAD_A_LMS = "thread-api-flow-a-lms"
QUESTION_A_LMS = "Which drug class reduces mortality in heart failure?"


@step("PUT", "/v1/chats/{chat_id}/library-selection")
def chat_library_selection(ctx: JourneyContext) -> None:
    """M13 T16: the LMS course button chooses that course for the assistant DM.

    The bridge (``lms_entry.open_assistant``) signs this for the student
    and the DM it just opened.  The next question the student sends there
    opens a Raven AI thread, and the thread starts from the chosen course.
    """

    from sqlalchemy import text

    from scr.stores.library.contracts import canonical_lms_course_ref

    dm = ctx.channel_a if ctx.rest_source else DM_A_LMS
    course = ctx.lms_course if ctx.rest_source else LMS_COURSE_A
    if not ctx.rest_source and dm not in ctx.bridge.channels:
        ctx.bridge.add_channel(dm, owner=h.STUDENT_A)
    path = chat_path(ctx, dm, "/library-selection")
    body = {"lms_course": course}
    # No bridge credential: the gate refuses before the body is read.
    refused(ctx, ctx.api.call("PUT", path, json_body=body), 401)
    # A body no LMS Course name can be, or with anything else in it.
    for bad in ({"lms_course": " padded"}, {"lms_course": "x" * 141}, {**body, "owner_user_id": h.STUDENT_B}):
        refused(ctx, meta(ctx, "PUT", path, channel=dm, json_body=bad), 422)
    if not ctx.library:
        refused(ctx, meta(ctx, "PUT", path, channel=dm, json_body=body), 503, detail="library_not_configured")
        return
    # An LMS course the student holds no grant for.
    refused(ctx, meta(ctx, "PUT", path, channel=dm, json_body={"lms_course": "api-flow-lms-not-enrolled"}),
            403, detail="course_not_allowed")
    # The programme course A is enrolled in is linked to the LMS course (what
    # the LMS importer's ``link_lms_course`` records), so the course menu
    # offers it under the LMS key.
    lms_ref = canonical_lms_course_ref(course)
    with ctx.api.app.state.raven_chat_session_factory() as session, session.begin():
        session.execute(text(
            "UPDATE rag_library_nodes SET lms_course_ref = :lms WHERE kind = 'course' AND course_ref = :course"
        ), {"lms": lms_ref, "course": ctx.course_ref})
    assert ok(meta(ctx, "PUT", path, channel=dm, json_body=body)) == {"status": "selected"}
    # Idempotent; a signed channel claim that is not this chat's is not found.
    assert ok(meta(ctx, "PUT", path, channel=dm, json_body=body)) == {"status": "selected"}
    refused(ctx, meta(ctx, "PUT", path, channel=ctx.channel_b if ctx.rest_source else ctx.channel_a, json_body=body), 404)
    # The student's next message in the DM opens an AI thread; it is answered
    # from the chosen course although the no-patch bridge sends no selection.
    if ctx.rest_source:
        frappe = ctx.api.world.frappe
        root = frappe.post(dm, h.STUDENT_A, "Thread root")
        thread = frappe.thread(root)
        message = frappe.post(thread, h.STUDENT_A, QUESTION_A_LMS)
        ctx.api.poll_inbox()
        ctx.api.settle()
        with ctx.api.app.state.raven_chat_session_factory() as session:
            accepted_id = session.execute(text("SELECT id FROM rag_chat_jobs WHERE question_message_id = :message AND kind = 'answer'"),
                                          {"message": message}).scalar_one()
        _rest_reply(ctx, message, str(accepted_id))
    else:
        thread = THREAD_A_LMS
        if thread not in ctx.bridge.channels:
            ctx.bridge.add_thread(thread, owner=h.STUDENT_A, parent=dm)
        question = ctx.bridge.post(thread, QUESTION_A_LMS)
        payload = job_body(ctx, owner=h.STUDENT_A, channel=thread, message_id=question.message_id,
                           question=QUESTION_A_LMS, selection=False)
        accepted = ok(jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=thread), 202)
        ctx.api.settle()
        assert accepted["job_id"] in {item["job_id"] for item in ctx.bridge.deliveries}, "never delivered"
        accepted_id = accepted["job_id"]
    with ctx.api.app.state.raven_chat_session_factory() as session:
        selection = session.execute(text("SELECT rag_library_selection_json FROM rag_chat_jobs WHERE id = :id"),
                                    {"id": accepted_id}).scalar_one()
        state = session.execute(text(
            "SELECT rag_library_course_selection FROM user_memory_facts WHERE record_type = 'conversation_state' "
            "AND raven_channel_id = :channel AND user_id = :owner"
        ), {"channel": thread, "owner": h.STUDENT_A}).scalar_one()
    assert selection is not None, "the thread question was not scoped to the chosen course"
    assert {entry["course_ref"] for entry in json.loads(selection)["courses"]} == {ctx.course_ref}
    assert json.loads(state)["selected"] == [lms_ref] and json.loads(state)["menu"] == []


def _dm_selection(ctx: JourneyContext, channel: str) -> list[str]:
    from sqlalchemy import text

    with ctx.api.app.state.raven_chat_session_factory() as session:
        stored = session.execute(text(
            "SELECT rag_library_course_selection FROM user_memory_facts WHERE record_type = 'conversation_state' "
            "AND raven_channel_id = :channel AND user_id = :owner"
        ), {"channel": channel, "owner": h.STUDENT_A}).scalar_one_or_none()
    return [] if stored is None else json.loads(stored)["selected"]


def _thread_question(ctx: JourneyContext, *, dm: str, thread: str, content: str) -> tuple[str, str | None]:
    """Send ``content`` in ``dm``: it opens ``thread``.  Returns the job and its selection."""

    from sqlalchemy import text

    if ctx.rest_source:
        frappe = ctx.api.world.frappe
        if content == "/الغاء":
            thread = dm
        else:
            root = frappe.post(dm, h.STUDENT_A, "Thread root")
            thread = frappe.thread(root)
        message = frappe.post(thread, h.STUDENT_A, content)
        report = ctx.api.poll_inbox()
        ctx.api.settle()
        with ctx.api.app.state.raven_chat_session_factory() as session:
            job_id = session.execute(text("SELECT id FROM rag_chat_jobs WHERE question_message_id = :message AND kind = 'answer'"),
                                     {"message": message}).scalar_one_or_none()
        if job_id is None:
            print(f"journey synthetic inbox: read={report.read} accepted={report.accepted} skipped={report.skipped} reasons={report.reasons}")
        assert job_id is not None, "thread message not accepted"
        job_id = str(job_id)
        _rest_reply(ctx, message, job_id)
    else:
        ctx.bridge.add_thread(thread, owner=h.STUDENT_A, parent=dm)
        message = ctx.bridge.post(thread, content)
        payload = job_body(ctx, owner=h.STUDENT_A, channel=thread, message_id=message.message_id,
                           question=content, selection=False)
        accepted = ok(jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=thread), 202)
        ctx.api.settle()
        assert accepted["job_id"] in {item["job_id"] for item in ctx.bridge.deliveries}, "never delivered"
        job_id = accepted["job_id"]
    with ctx.api.app.state.raven_chat_session_factory() as session:
        selection = session.execute(text("SELECT rag_library_selection_json FROM rag_chat_jobs WHERE id = :id"),
                                    {"id": job_id}).scalar_one()
    return job_id, selection


DM_A_LMS_CLEAR = "dm-api-flow-a-lms-clear"


@step("DELETE", "/v1/chats/{chat_id}/library-selection")
def chat_library_selection_clear(ctx: JourneyContext) -> None:
    """M13 T16 review: the DM's LMS-button course can be forgotten.

    The bridge sends this when the assistant is opened from a page that is
    not a course the student may pick.  ``/الغاء`` typed in the DM (the root
    of a new AI thread) also clears the DM's choice.  Either way the next
    thread the student opens is not scoped to the course they left.
    """

    from sqlalchemy import text

    from scr.stores.library.contracts import canonical_lms_course_ref

    dm = ctx.channel_a if ctx.rest_source else DM_A_LMS_CLEAR
    course = ctx.lms_course if ctx.rest_source else LMS_COURSE_A
    if not ctx.rest_source and dm not in ctx.bridge.channels:
        ctx.bridge.add_channel(dm, owner=h.STUDENT_A)
    path = chat_path(ctx, dm, "/library-selection")
    refused(ctx, ctx.api.call("DELETE", path), 401)
    refused(ctx, meta(ctx, "DELETE", path, channel=ctx.channel_b if ctx.rest_source else ctx.channel_a), 404)
    # Nothing chosen yet: idempotent, and no library is needed to clear.
    for _ in range(2):
        assert ok(meta(ctx, "DELETE", path, channel=dm)) == {"status": "cleared"}
    assert _dm_selection(ctx, dm) == []
    if not ctx.library:
        return
    lms_ref = canonical_lms_course_ref(course)
    with ctx.api.app.state.raven_chat_session_factory() as session, session.begin():
        session.execute(text(
            "UPDATE rag_library_nodes SET lms_course_ref = :lms WHERE kind = 'course' AND course_ref = :course"
        ), {"lms": lms_ref, "course": ctx.course_ref})
    put = {"lms_course": course}

    # 1. The button chose the course; ``/الغاء`` typed in the DM clears it there too.
    assert ok(meta(ctx, "PUT", path, channel=dm, json_body=put)) == {"status": "selected"}
    _, inherited = _thread_question(ctx, dm=dm, thread="thread-api-flow-clear-1", content=QUESTION_A_LMS)
    assert inherited is not None, "the first thread did not start from the chosen course"
    _thread_question(ctx, dm=dm, thread="thread-api-flow-clear-2", content="/الغاء")
    assert _dm_selection(ctx, dm) == []
    _, after_cancel = _thread_question(ctx, dm=dm, thread="thread-api-flow-clear-3",
                                       content=QUESTION_A_LMS)
    assert after_cancel is None, "a thread after /الغاء in the DM still inherited the cancelled course"

    # 2. Chosen again, then the assistant opened from a page that is no course.
    assert ok(meta(ctx, "PUT", path, channel=dm, json_body=put)) == {"status": "selected"}
    assert _dm_selection(ctx, dm) == [lms_ref]
    assert ok(meta(ctx, "DELETE", path, channel=dm)) == {"status": "cleared"}
    assert _dm_selection(ctx, dm) == []
    _, after_clear = _thread_question(ctx, dm=dm, thread="thread-api-flow-clear-4",
                                      content=QUESTION_A_LMS)
    assert after_clear is None, "a thread after the DM was cleared still inherited the course"


# ---------------------------------------------------------------------------
# 6 . Administrator authorities -- removed in M8.2 (2026-10-12)
# ---------------------------------------------------------------------------
# The analytics report and the five training-draft operations were removed
# with ``model_runs``, ``chat_events`` and ``training_examples``: the owner's
# decision keeps only product data in the database and traces the rest to
# LangSmith.  The only administrator operation left is identity retirement
# (step 9 below).


def admin(ctx: JourneyContext, method: str, path: str, **kwargs):
    return ctx.api.call(method, path, purpose=ADMIN, **kwargs)


# ---------------------------------------------------------------------------
# 7 . API health
# ---------------------------------------------------------------------------


@step("GET", "/v1/health/live")
def rag_live(ctx: JourneyContext) -> None:
    assert ok(ctx.api.call("GET", "/v1/health/live")) == {"status": "ok"}


@step("GET", "/v1/health/ready")
def rag_ready(ctx: JourneyContext) -> None:
    # The orchestrator's readiness probe: chat wiring, the database and, when
    # mounted, the library -- and never a model.  Every outbound request is
    # recorded by the fake router, so "no model, no GPU" is measured, not
    # assumed: the probe must leave the gateway's call count where it was.
    before = len(ctx.api.world.router.calls_to(h.GATEWAY_HOST))
    response = ctx.api.call("GET", "/v1/health/ready")
    assert ok(response) == {"status": "ready"}
    assert len(ctx.api.world.router.calls_to(h.GATEWAY_HOST)) == before, "the readiness probe reached the model gateway"


# ---------------------------------------------------------------------------
# 6 . Mobile assistant (WS3; rendered only with ASSISTANT_MOBILE_API_ENABLED)
# ---------------------------------------------------------------------------
#
# The ``eye_college`` contract, driven with the student's OAuth bearer token
# (``FakeFrappeRest.issue_token``).  These steps need the mobile context
# ``test_81_assistant_mobile.py`` builds (rest mode, an enrolled LMS course
# with a published, indexed source): ``ctx.ids["mobile_token"]`` and
# ``ctx.ids["mobile_course"]``.  The default profiles do not render the three
# operations, so ``test_10_journey`` never walks them.

MOBILE_QUESTION = "What relieves congestion in heart failure?"
FRAPPE_ERROR_KEYS = frozenset({"exc_type", "_server_messages"})


def frappe_refused(ctx: JourneyContext, response: httpx.Response, status: int, exc_type: str) -> dict:
    """A mobile refusal: Frappe's own body, no envelope, no echo, never 500 or 422."""

    assert response.status_code == status, (
        f"{response.request.method} {response.request.url.path}: expected {status}, got "
        f"{response.status_code} {response.text[:300]}"
    )
    payload = body_json(response)
    assert set(payload) == FRAPPE_ERROR_KEYS and payload["exc_type"] == exc_type, payload
    [message] = json.loads(payload["_server_messages"])
    assert set(json.loads(message)) == {"message"}
    for value in (*ctx.sensitive(), ctx.ids.get("mobile_token", "-"), MOBILE_QUESTION):
        assert value not in response.text, f"mobile error body echoed a sensitive value ({value[:12]}...)"
    return payload


def mobile_call(ctx: JourneyContext, method: str, path: str, *, token: str | None = None, json_body: Any = None,
                body: bytes | None = None, params: dict[str, Any] | None = None,
                content_type: str | None = "application/json") -> httpx.Response:
    headers = {"authorization": f"Bearer {token}"} if token is not None else {}
    return ctx.api.call(method, path, json_body=json_body, body=body, params=params, headers=headers, sign=False,
                        content_type=content_type)


def mobile_upload(ctx: JourneyContext, *, token: str | None, course: str, request_id: str,
                  files: list[tuple[str, bytes, str]]) -> httpx.Response:
    request = httpx.Request("POST", "http://multipart.invalid/", data={"course": course, "request_id": request_id},
                            files=[("file", item) for item in files])
    return mobile_call(ctx, "POST", "/v1/assistant/files", token=token, body=request.read(),
                       content_type=request.headers["content-type"])


def mobile_body(ctx: JourneyContext, **overrides: Any) -> dict:
    # Student-modes plan 2026-11-09: no ``material`` is the model alone, so the
    # journeys that search the course name it.
    body = {"course": ctx.ids["mobile_course"], "question": MOBILE_QUESTION, "lesson": None, "mode": "answer",
            "request_id": str(uuid4()), **overrides}
    if "material" not in overrides and not (body.get("lesson") or body.get("lessons") or body.get("files")):
        body["material"] = "course"
    return body


def mobile_data(response: httpx.Response, status: int = 200) -> dict:
    payload = ok(response, status)
    exact_keys(payload, {"message"})
    exact_keys(payload["message"], {"data", "meta"})
    server_time = payload["message"]["meta"]["server_time"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", server_time), server_time
    return payload["message"]["data"]


@step("POST", "/v1/assistant/ask")
def mobile_ask(ctx: JourneyContext) -> None:
    token = ctx.ids["mobile_token"]
    # No token, a revoked token, a bad body (417, never 422), a course the student is not in.
    frappe_refused(ctx, mobile_call(ctx, "POST", "/v1/assistant/ask", json_body=mobile_body(ctx)), 401, "AuthenticationError")
    frappe_refused(ctx, mobile_call(ctx, "POST", "/v1/assistant/ask", token="oauth-revoked", json_body=mobile_body(ctx)),
                   401, "AuthenticationError")
    frappe_refused(ctx, mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, body=b"{\"course\": [unterminated"),
                   417, "ValidationError")
    frappe_refused(ctx, mobile_call(ctx, "POST", "/v1/assistant/ask", token=token,
                                    json_body={**mobile_body(ctx), "owner_user_id": h.STUDENT_B}), 417, "ValidationError")
    frappe_refused(ctx, mobile_call(ctx, "POST", "/v1/assistant/ask", token=token,
                                    json_body=mobile_body(ctx, course="api-flow-not-enrolled")), 403, "PermissionError")
    request = mobile_body(ctx)
    data = mobile_data(mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body=request))
    exact_keys(data, {"status", "question", "answer", "citations", "course", "lesson", "search_truncated", "message",
                      "turn_id", "request_id", "created_at", "expires_on"})
    assert data["request_id"] == request["request_id"] and data["course"] == request["course"]
    assert data["question"] == request["question"], "the turn carries the question as asked"
    assert data["status"] in {"request_in_progress", "answered"}, data["status"]
    ctx.ids["mobile_request"] = request
    ctx.ids["mobile_turn_id"] = data["turn_id"]


@step("GET", "/v1/assistant/turns/{request_id}")
def mobile_turn(ctx: JourneyContext) -> None:
    token = ctx.ids["mobile_token"]
    request_id = ctx.ids["mobile_request"]["request_id"]
    frappe_refused(ctx, mobile_call(ctx, "GET", f"/v1/assistant/turns/{request_id}"), 401, "AuthenticationError")
    frappe_refused(ctx, mobile_call(ctx, "GET", f"/v1/assistant/turns/{uuid4()}", token=token), 404, "DoesNotExistError")
    ctx.api.settle()
    data = mobile_data(mobile_call(ctx, "GET", f"/v1/assistant/turns/{request_id}", token=token))
    assert data["status"] == "answered" and data["turn_id"] == ctx.ids["mobile_turn_id"], data["status"]
    assert data["answer"] and data["citations"], "an answered turn carries its answer and cited sources"
    ctx.ids["mobile_answered"] = data


@step("GET", "/v1/assistant/turns")
def mobile_turns(ctx: JourneyContext) -> None:
    token = ctx.ids["mobile_token"]
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/turns"), 401, "AuthenticationError")
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params={"limit": "0"}),
                   417, "ValidationError")
    data = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params={"limit": "10"}))
    exact_keys(data, {"turns", "course", "conversation_id", "limit", "before", "next_before"})
    assert ctx.ids["mobile_request"]["request_id"] in [turn["request_id"] for turn in data["turns"]]
    course = ctx.ids["mobile_request"]["course"]
    mine = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params={"course": course}))
    assert mine["course"] == course and all(turn["course"] == course for turn in mine["turns"]) and mine["turns"]
    other = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params={"course": "NO-SUCH-COURSE"}))
    assert other["turns"] == [], "the course filter keeps another course's turns out"


@step("GET", "/v1/assistant/conversations")
def mobile_conversations(ctx: JourneyContext) -> None:
    """M1 (2026-11-05): the student's conversations of one course, newest activity first."""

    token = ctx.ids["mobile_token"]
    course = ctx.ids["mobile_request"]["course"]
    path = "/v1/assistant/conversations"
    frappe_refused(ctx, mobile_call(ctx, "GET", path, params={"course": course}), 401, "AuthenticationError")
    frappe_refused(ctx, mobile_call(ctx, "GET", path, token=token), 417, "ValidationError")
    frappe_refused(ctx, mobile_call(ctx, "GET", path, token=token, params={"course": course, "limit": "0"}),
                   417, "ValidationError")
    data = mobile_data(mobile_call(ctx, "GET", path, token=token, params={"course": course}))
    exact_keys(data, {"conversations", "course", "limit", "before", "next_before"})
    [default] = [item for item in data["conversations"] if item["conversation_id"] is None]
    exact_keys(default, {"conversation_id", "first_question", "last_activity_at", "turn_count"})
    assert default["turn_count"] >= 1 and default["first_question"], default
    other = mobile_data(mobile_call(ctx, "GET", path, token=token, params={"course": "NO-SUCH-COURSE"}))
    assert other["conversations"] == [], "another course's conversations stay out"


@step("GET", "/v1/assistant/status")
def mobile_status(ctx: JourneyContext) -> None:
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/status"), 401, "AuthenticationError")
    data = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/status", token=ctx.ids["mobile_token"]))
    assert data == {"assistant_grounded": True}



@step("GET", "/v1/assistant/courses")
def mobile_courses(ctx: JourneyContext) -> None:
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/courses"), 401, "AuthenticationError")
    data = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/courses", token=ctx.ids["mobile_token"]))
    exact_keys(data, {"courses"})
    # ``course`` is exactly the LMS Course name ``ask`` takes; the title is the menu's.
    line = next(item for item in data["courses"] if item["course"] == ctx.ids["mobile_course"])
    exact_keys(line, {"course", "title", "chapter_count"})
    assert line["title"] and line["chapter_count"] >= 1, line


@step("GET", "/v1/assistant/courses/{course}/lessons")
def mobile_course_lessons(ctx: JourneyContext) -> None:
    token, course = ctx.ids["mobile_token"], ctx.ids["mobile_course"]
    path = f"/v1/assistant/courses/{course}/lessons"
    frappe_refused(ctx, mobile_call(ctx, "GET", path), 401, "AuthenticationError")
    data = mobile_data(mobile_call(ctx, "GET", path, token=token))
    exact_keys(data, {"course", "chapters"})
    assert data["course"] == course and data["chapters"], data
    chapter = data["chapters"][0]
    exact_keys(chapter, {"chapter", "title", "chapter_number", "lessons"})
    lessons = [lesson for chapter in data["chapters"] for lesson in chapter["lessons"]]
    for lesson in lessons:
        exact_keys(lesson, {"lesson", "title", "lesson_number", "has_material"})
    # The names are what ask's ``lessons`` takes: one with material is a valid selection.
    ctx.ids["mobile_lesson_names"] = [lesson["lesson"] for lesson in lessons if lesson["has_material"]]
    assert ctx.ids["mobile_lesson_names"], lessons
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/courses/NO-SUCH-COURSE/lessons", token=token),
                   404, "DoesNotExistError")


@step("POST", "/v1/assistant/files")
def mobile_upload_files(ctx: JourneyContext) -> None:
    token, course = ctx.ids["mobile_token"], ctx.ids["mobile_course"]
    note = ("mobile-notes.txt", PRIVATE_A_TEXT.encode(), "text/plain")
    frappe_refused(ctx, mobile_upload(ctx, token=None, course=course, request_id=str(uuid4()), files=[note]),
                   401, "AuthenticationError")
    frappe_refused(ctx, mobile_upload(ctx, token=token, course="api-flow-not-enrolled", request_id=str(uuid4()),
                                      files=[note]), 403, "PermissionError")
    frappe_refused(ctx, mobile_upload(ctx, token=token, course=course, request_id=str(uuid4()),
                                      files=[("run.exe", b"MZ\x00", "application/octet-stream")]), 417, "ValidationError")
    request_id = str(uuid4())
    response = mobile_upload(ctx, token=token, course=course, request_id=request_id, files=[note])
    data = mobile_data(response, 202)
    exact_keys(data, {"course", "request_id", "files"})
    [uploaded] = data["files"]
    exact_keys(uploaded, {"file_id", "filename", "content_type", "size_bytes", "status", "created_at"})
    assert uploaded["status"] == "processing" and uploaded["filename"] == "mobile-notes.txt"
    # A retried upload (same request_id) is the same file: no second index job.
    replay = mobile_data(mobile_upload(ctx, token=token, course=course, request_id=request_id, files=[note]), 202)
    assert replay["files"][0]["file_id"] == uploaded["file_id"]
    ctx.ids["mobile_file"] = uploaded["file_id"]


@step("GET", "/v1/assistant/files")
def mobile_list_files(ctx: JourneyContext) -> None:
    token, course = ctx.ids["mobile_token"], ctx.ids["mobile_course"]
    frappe_refused(ctx, mobile_call(ctx, "GET", "/v1/assistant/files", params={"course": course}), 401,
                   "AuthenticationError")
    ctx.api.settle()
    data = mobile_data(mobile_call(ctx, "GET", "/v1/assistant/files", token=token, params={"course": course}))
    exact_keys(data, {"files", "course", "limit", "before", "next_before"})
    mine = next(item for item in data["files"] if item["file_id"] == ctx.ids["mobile_file"])
    assert mine["status"] == "ready", mine


@step("DELETE", "/v1/assistant/files/{file_id}")
def mobile_delete_file(ctx: JourneyContext) -> None:
    token = ctx.ids["mobile_token"]
    frappe_refused(ctx, mobile_call(ctx, "DELETE", f"/v1/assistant/files/{uuid4()}", token=token), 404,
                   "DoesNotExistError")
    response = mobile_call(ctx, "DELETE", f"/v1/assistant/files/{ctx.ids['mobile_file']}", token=token)
    assert mobile_data(response, 202) == {"file_id": ctx.ids["mobile_file"], "status": "deleting"}


# ---------------------------------------------------------------------------
# 9 . Identity retirement (last -- it deletes a student's data)
# ---------------------------------------------------------------------------


@step("POST", "/v1/admin/identity-retirements")
def identity_retirement(ctx: JourneyContext) -> None:
    response = admin(ctx, "POST", "/v1/admin/identity-retirements",
                     json_body={"user_id": h.STUDENT_B, "confirmation_reference": "ticket-api-flow-1", "state": "retired"})
    refused(ctx, response, 410, detail="retirement_endpoint_disabled")
    assert h.STUDENT_B not in response.text


def _retirement_refusal(ctx: JourneyContext, path: str) -> None:
    # The journey has no College receipt: authenticated malformed input must
    # fail closed, or report missing retirement runtime without touching data.
    response = admin(ctx, "POST", path, json_body={"owner_user_id": h.STUDENT_B})
    assert response.status_code in (400, 503), (path, response.status_code, response.text[:200])
    assert h.STUDENT_B not in response.text


@step("POST", "/v1/admin/oauth-revocations")
def revocation_receipt(ctx: JourneyContext) -> None:
    _retirement_refusal(ctx, "/v1/admin/oauth-revocations")


@step("POST", "/v1/admin/raven-manifest")
def raven_manifest(ctx: JourneyContext) -> None:
    _retirement_refusal(ctx, "/v1/admin/raven-manifest")


@step("POST", "/v1/admin/raven-removal-receipts")
def raven_removal(ctx: JourneyContext) -> None:
    _retirement_refusal(ctx, "/v1/admin/raven-removal-receipts")


@step("POST", "/v1/admin/retirement-status")
def retirement_status(ctx: JourneyContext) -> None:
    _retirement_refusal(ctx, "/v1/admin/retirement-status")


@step("POST", "/v1/admin/retirement-completions")
def retirement_completion(ctx: JourneyContext) -> None:
    _retirement_refusal(ctx, "/v1/admin/retirement-completions")
