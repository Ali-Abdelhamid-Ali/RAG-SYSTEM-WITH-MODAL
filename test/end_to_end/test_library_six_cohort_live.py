"""Opt-in six-student isolated-library lifecycle proof.

This test drives the running isolated API through its real RFC 9421 service
boundary.  It is deliberately excluded from the normal suite because it uses
the configured BGE Gateway and Qdrant collections.  It creates only
``cohort-live-20261001`` resources and removes those same resources through
the public API in ``finally``.  It does not invoke MedMo.
"""
from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time
from uuid import UUID, uuid4

import httpx
import pytest

from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose, sign_service_request


_OPT_IN = "RAVEN_LIBRARY_SIX_COHORT_LIVE"
_SITE = "raven.localhost"
_AUTHORITY = "rag-chat-api:8080"
_API = "http://127.0.0.1:18081"
_KEYRING = Path("infrastructure/raven_isolated/.service-auth/api-library.json")
_PREFIX = "rag-library-cohort-20261001-student"
_MODERATOR = "rag-library-cohort-20261001-moderator@example.invalid"
_MARKER = "cohort-live-20261001"
_RESULT_DIRECTORY = Path(".cache")
_API_TIMEOUT = httpx.Timeout(130, connect=10)
_CLEANUP_WAIT_SECONDS = 780


def _require_live_opt_in() -> None:
    if os.getenv(_OPT_IN) != "1":
        pytest.skip(f"set {_OPT_IN}=1 for the isolated BGE/Qdrant cohort proof")
    if not _KEYRING.is_file() or _KEYRING.stat().st_mode & 0o077:
        pytest.fail("isolated library keyring is unavailable or not private")


def _settings() -> ServiceAuthSettings:
    return ServiceAuthSettings.from_keyring_file(
        environment="isolated",
        authority=_AUTHORITY,
        keyring_file=_KEYRING,
        replay_redis_url="redis://raven-service-auth-replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def _actor(number: int) -> str:
    return f"{_PREFIX}-{number}@example.invalid"


def _request(
    client: httpx.Client,
    settings: ServiceAuthSettings,
    *,
    purpose: ServicePurpose,
    owner: str,
    method: str,
    path: str,
    body: bytes = b"",
    content_type: str = "application/json",
) -> httpx.Response:
    url = f"{_API}{path}"
    headers = sign_service_request(
        settings=settings,
        purpose=purpose,
        site=_SITE,
        method=method,
        transport_url=url,
        effective_authority=_AUTHORITY,
        body=body,
        owner_user_id=owner,
        channel_id=None,
    )
    headers["content-type"] = content_type
    return client.request(method, url, content=body, headers=headers)


def _json_request(client: httpx.Client, settings: ServiceAuthSettings, *, purpose: ServicePurpose, owner: str, method: str, path: str, payload: dict) -> httpx.Response:
    return _request(
        client,
        settings,
        purpose=purpose,
        owner=owner,
        method=method,
        path=path,
        body=json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )


def _multipart(*, fields: dict[str, str], filename: str, media_type: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----raven-six-cohort-20261001"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.extend((
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value.encode("utf-8"),
            b"\r\n",
        ))
    parts.extend((
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {media_type}\r\n\r\n".encode(),
        content,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _one_page_pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(item)
        content.extend(b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


def _tree_course(client: httpx.Client, settings: ServiceAuthSettings, *, owner: str) -> tuple[str, str]:
    response = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=owner, method="GET", path="/v1/data/library/tree")
    assert response.status_code == 200, response.status_code
    items = response.json()["items"]
    courses = [item for item in items if item.get("kind") == "course" and isinstance(item.get("course_ref"), str)]
    chapters = [item for item in items if item.get("kind") == "chapter" and isinstance(item.get("local_alias"), str)]
    assert len(courses) == 1 and len(chapters) == 1
    return courses[0]["course_ref"], chapters[0]["local_alias"]


def _wait_jobs(client: httpx.Client, settings: ServiceAuthSettings, jobs: list[tuple[ServicePurpose, str, UUID]], *, timeout_seconds: float = 720) -> None:
    """Poll the shared process route with its LIBRARY, not admin, scope."""

    deadline = monotonic() + timeout_seconds
    pending = {job_id for _, _, job_id in jobs}
    while pending and monotonic() < deadline:
        for _purpose, owner, job_id in jobs:
            if job_id not in pending:
                continue
            response = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=owner, method="GET", path=f"/v1/processes/{job_id}")
            assert response.status_code == 200, response.status_code
            status = response.json().get("status")
            if status == "completed":
                pending.remove(job_id)
            elif status in {"failed", "cancelled"}:
                pytest.fail(f"isolated library job ended as {status}")
        if pending:
            sleep(2)
    assert not pending, "isolated library jobs exceeded their bounded wait"


def _accepted_cleanup_jobs(response: httpx.Response, *, purpose: ServicePurpose, owner: str) -> list[tuple[ServicePurpose, str, UUID]]:
    """Return only durable cleanup jobs from an accepted deletion response."""

    if response.status_code != 202:
        return []
    payload = response.json()
    rows = payload.get("jobs") if isinstance(payload, dict) else None
    assert isinstance(rows, list)
    result: list[tuple[ServicePurpose, str, UUID]] = []
    for row in rows:
        assert isinstance(row, dict) and isinstance(row.get("job_id"), str)
        result.append((purpose, owner, UUID(row["job_id"])))
    return result


def _write_result(
    *,
    started_at: float,
    run_id: str,
    status: str,
    outcome: str,
    durations_ms: dict[str, int],
    resource_ids: dict[str, str],
    job_counts: dict[str, int],
    primary_error_class: str | None = None,
    cleanup_error_class: str | None = None,
) -> None:
    """Persist a run-specific, content-free lifecycle receipt for local review."""

    _RESULT_DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    result = _RESULT_DIRECTORY / f"isolated-library-six-cohort-{run_id}.json"
    receipt = json.dumps(
        {
            "schema": "isolated-library-six-cohort-v1",
            "marker": _MARKER,
            "run_id": run_id,
            "status": status,
            "outcome": outcome,
            "started_at_unix": round(started_at, 3),
            "durations_ms": durations_ms,
            "counts": job_counts,
            "resource_ids": resource_ids,
            "collections": ["student_materials", "university_materials"],
            "medmo_invoked": False,
            "primary_error_class": primary_error_class,
            "cleanup_error_class": cleanup_error_class,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    temporary = result.with_name(f".{result.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(receipt)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.chmod(0o600)
    temporary.replace(result)


@pytest.mark.skipif(os.getenv(_OPT_IN) != "1", reason="explicit live six-cohort BGE/Qdrant proof only")
def test_six_marker_students_public_private_crud_and_isolation() -> None:
    _require_live_opt_in()
    settings = _settings()
    started_at = time()
    started = monotonic()
    run_id = uuid4().hex[:12]
    durations_ms: dict[str, int] = {}
    resource_ids: dict[str, str] = {}
    job_counts = {"private_staged": 0, "public_staged": 0, "indexed": 0, "cleanup_completed": 0}
    outcome = "failed"
    primary_error_class: str | None = None
    cleanup_error_class: str | None = None
    created: list[tuple[ServicePurpose, str, UUID]] = []
    cleanup_jobs: list[tuple[ServicePurpose, str, UUID]] = []
    _write_result(
        started_at=started_at,
        run_id=run_id,
        status="started",
        outcome="in_progress",
        durations_ms=durations_ms,
        resource_ids=resource_ids,
        job_counts=job_counts,
    )
    try:
        with httpx.Client(timeout=_API_TIMEOUT) as client:
            target_course, target_chapter = _tree_course(client, settings, owner=_actor(1))
            course_two, _ = _tree_course(client, settings, owner=_actor(2))
            course_three, _ = _tree_course(client, settings, owner=_actor(3))
            course_four, _ = _tree_course(client, settings, owner=_actor(4))
            course_five, _ = _tree_course(client, settings, owner=_actor(5))
            course_six, _ = _tree_course(client, settings, owner=_actor(6))
            assert target_course == course_two == course_six
            assert len({target_course, course_three, course_four, course_five}) == 4

            # Warm the signed BGE/Qdrant path before creating marker
            # resources. This has no MedMo dispatch and prevents a provider
            # cold start from leaving cleanup work after an early failure.
            warmed_search = _json_request(
                client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1),
                method="POST", path="/v1/nlp/search",
                payload={"course_ref": target_course, "query": "myopia", "chapter_refs": [target_chapter], "limit": 8},
            )
            assert warmed_search.status_code == 200

            # Identical name/content in two owner-scoped resources must never deduplicate or disclose ownership.
            duplicate = b"cohort-private-duplicate-token"
            inputs = [
                (1, target_course, "cohort-live-duplicate.txt", duplicate),
                (2, target_course, "cohort-live-duplicate.txt", duplicate),
                (3, course_three, "cohort-live-three.txt", b"cohort-private-three-token"),
                (4, course_four, "cohort-live-four.txt", b"cohort-private-four-token"),
                (5, course_five, "cohort-live-five.txt", b"cohort-private-five-token"),
            ]
            private_ids: dict[int, UUID] = {}
            for number, course_ref, filename, content in inputs:
                body, content_type = _multipart(
                    fields={
                        "course_ref": course_ref,
                            "title": f"{_MARKER}-{run_id}-private-{number}",
                            "idempotency_key": f"{_MARKER}-{run_id}-private-{number}",
                    },
                    filename=filename,
                    media_type="text/plain",
                    content=content,
                )
                response = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(number), method="POST", path="/v1/data/documents", body=body, content_type=content_type)
                assert response.status_code == 202, response.text
                payload = response.json()
                private_ids[number] = UUID(payload["resource_id"])
                resource_ids[f"private_student_{number}"] = str(private_ids[number])
                created.append((ServicePurpose.LIBRARY, _actor(number), private_ids[number]))
                cleanup_jobs.append((ServicePurpose.LIBRARY, _actor(number), UUID(payload["job_id"])))
                job_counts["private_staged"] += 1

            public_bytes = _one_page_pdf("cohort-public-unique-token")
            public_body, public_type = _multipart(
                fields={
                    "course_ref": target_course,
                    "chapter_ref": target_chapter,
                    "title": f"{_MARKER}-{run_id}-public",
                    "idempotency_key": f"{_MARKER}-{run_id}-public",
                },
                filename="cohort-live-public.pdf",
                media_type="application/pdf",
                content=public_bytes,
            )
            public = _request(client, settings, purpose=ServicePurpose.LIBRARY_ADMIN, owner=_MODERATOR, method="POST", path="/v1/admin/academic-resources", body=public_body, content_type=public_type)
            assert public.status_code == 202, public.text
            public_payload = public.json()
            public_id, public_version = UUID(public_payload["resource_id"]), UUID(public_payload["version_id"])
            resource_ids["public_moderator"] = str(public_id)
            created.append((ServicePurpose.LIBRARY_ADMIN, _MODERATOR, public_id))
            cleanup_jobs.append((ServicePurpose.LIBRARY_ADMIN, _MODERATOR, UUID(public_payload["job_id"])))
            job_counts["public_staged"] += 1

            index_started = monotonic()
            _wait_jobs(client, settings, cleanup_jobs)
            durations_ms["index_wait"] = round((monotonic() - index_started) * 1000)
            job_counts["indexed"] = len(cleanup_jobs)

            # The moderator list is allowed to show its own draft.  Once this
            # version has actually indexed, the student search boundary must
            # still exclude it until publication; unrelated published NEI
            # resources may be present.
            pre_publish = _json_request(
                client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1),
                method="POST", path="/v1/nlp/search",
                payload={"course_ref": target_course, "query": "cohort-public-unique-token", "chapter_refs": [target_chapter], "limit": 8},
            )
            assert pre_publish.status_code == 200
            assert str(public_id) not in {item["resource_id"] for item in pre_publish.json()["items"]}

            published = _json_request(client, settings, purpose=ServicePurpose.LIBRARY_ADMIN, owner=_MODERATOR, method="PATCH", path=f"/v1/admin/academic-resources/{public_id}/publication", payload={"published": True, "version_id": str(public_version)})
            assert published.status_code == 200 and published.json().get("published") is True

            search_started = monotonic()
            for number in (1, 2, 6):
                response = _json_request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(number), method="POST", path="/v1/nlp/search", payload={"course_ref": target_course, "query": "cohort-public-unique-token", "chapter_refs": [target_chapter], "limit": 8})
                assert response.status_code == 200
                assert str(public_id) in {item["resource_id"] for item in response.json()["items"]}

            # Same course title in other program contexts and a valid other-course student cannot search the target course.
            for number in (3, 4, 5):
                denied = _json_request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(number), method="POST", path="/v1/nlp/search", payload={"course_ref": target_course, "query": "cohort-public-unique-token"})
                # The secure API may conceal an ungranted course as an empty
                # result instead of revealing its existence with 403/404.
                assert denied.status_code in {200, 403, 404}
                if denied.status_code == 200:
                    assert str(public_id) not in {item["resource_id"] for item in denied.json()["items"]}

            own_private = _json_request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1), method="POST", path="/v1/nlp/search", payload={"course_ref": target_course, "query": "cohort-private-duplicate-token", "private_resource_ids": [str(private_ids[1])], "limit": 8})
            assert own_private.status_code == 200
            assert str(private_ids[1]) in {item["resource_id"] for item in own_private.json()["items"]}
            foreign_private = _json_request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(2), method="POST", path="/v1/nlp/search", payload={"course_ref": target_course, "query": "cohort-private-duplicate-token", "private_resource_ids": [str(private_ids[1])]})
            assert foreign_private.status_code in {200, 403, 404}
            if foreign_private.status_code == 200:
                assert str(private_ids[1]) not in {item["resource_id"] for item in foreign_private.json()["items"]}

            listed_one = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1), method="GET", path=f"/v1/data/my-files?course_ref={target_course}")
            listed_six = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(6), method="GET", path=f"/v1/data/my-files?course_ref={target_course}")
            assert listed_one.status_code == listed_six.status_code == 200
            assert str(private_ids[1]) in {item["file_id"] for item in listed_one.json()["items"]}
            assert listed_six.json()["items"] == []

            own_download = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1), method="GET", path=f"/v1/data/my-files/{private_ids[1]}/download")
            foreign_download = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(2), method="GET", path=f"/v1/data/my-files/{private_ids[1]}/download")
            assert own_download.status_code == 200 and sha256(own_download.content).hexdigest() == sha256(duplicate).hexdigest()
            assert foreign_download.status_code in {403, 404}

            foreign_delete = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(2), method="DELETE", path=f"/v1/data/my-files/{private_ids[1]}")
            assert foreign_delete.status_code in {403, 404}

            # A completed owner deletion removes only owner 1's resource.  The
            # equal-content resource owned by student 2 remains readable and
            # searchable, which proves no cross-owner content deduplication.
            owner_delete = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1), method="DELETE", path=f"/v1/data/my-files/{private_ids[1]}")
            assert owner_delete.status_code == 202
            _wait_jobs(client, settings, _accepted_cleanup_jobs(owner_delete, purpose=ServicePurpose.LIBRARY, owner=_actor(1)))
            listed_after_delete = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(1), method="GET", path=f"/v1/data/my-files?course_ref={target_course}")
            assert str(private_ids[1]) not in {item["file_id"] for item in listed_after_delete.json()["items"]}
            second_download = _request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(2), method="GET", path=f"/v1/data/my-files/{private_ids[2]}/download")
            assert second_download.status_code == 200 and sha256(second_download.content).hexdigest() == sha256(duplicate).hexdigest()
            second_private = _json_request(client, settings, purpose=ServicePurpose.LIBRARY, owner=_actor(2), method="POST", path="/v1/nlp/search", payload={"course_ref": target_course, "query": "cohort-private-duplicate-token", "private_resource_ids": [str(private_ids[2])], "limit": 8})
            assert str(private_ids[2]) in {item["resource_id"] for item in second_private.json()["items"]}
            durations_ms["search_and_isolation"] = round((monotonic() - search_started) * 1000)
            outcome = "passed"
    except BaseException as error:
        primary_error_class = type(error).__name__
        raise
    finally:
        try:
            # Cleanup runs even after an assertion failure and names only this run’s resource IDs.
            with httpx.Client(timeout=_API_TIMEOUT) as cleanup_client:
                pending_cleanup: list[tuple[ServicePurpose, str, UUID]] = []
                already_withdrawn: list[tuple[ServicePurpose, str, UUID]] = []
                for purpose, owner, resource_id in reversed(created):
                    path = f"/v1/admin/academic-resources/{resource_id}" if purpose is ServicePurpose.LIBRARY_ADMIN else f"/v1/data/my-files/{resource_id}"
                    response = _request(cleanup_client, settings, purpose=purpose, owner=owner, method="DELETE", path=path)
                    assert response.status_code in {202, 204, 404, 409}
                    pending_cleanup.extend(_accepted_cleanup_jobs(response, purpose=purpose, owner=owner))
                    if response.status_code == 409:
                        already_withdrawn.append((purpose, owner, resource_id))
                if pending_cleanup:
                    cleanup_started = monotonic()
                    # A cancelled in-flight index claim may retain the
                    # worker's 720-second lease plus the repository's
                    # 30-second cleanup safety grace.  Keep the test bounded
                    # while allowing that documented fence to expire.
                    _wait_jobs(
                        cleanup_client, settings, pending_cleanup,
                        timeout_seconds=_CLEANUP_WAIT_SECONDS,
                    )
                    durations_ms["cleanup_wait"] = round((monotonic() - cleanup_started) * 1000)
                    job_counts["cleanup_completed"] = len(pending_cleanup)
                # A 409 can mean an earlier accepted cleanup reached its terminal
                # state before this finally block.  It is safe only when the
                # resource is no longer listable to its former owner/moderator.
                for purpose, owner, resource_id in already_withdrawn:
                    if purpose is ServicePurpose.LIBRARY:
                        course_ref, _ = _tree_course(cleanup_client, settings, owner=owner)
                        listed = _request(cleanup_client, settings, purpose=purpose, owner=owner, method="GET", path=f"/v1/data/my-files?course_ref={course_ref}")
                        assert listed.status_code == 200
                        assert str(resource_id) not in {item["file_id"] for item in listed.json()["items"]}
                    else:
                        listed = _request(cleanup_client, settings, purpose=purpose, owner=owner, method="GET", path=f"/v1/admin/academic-resources?course_ref={target_course}")
                        assert listed.status_code == 200
                        assert str(resource_id) not in {item["resource_id"] for item in listed.json()["items"]}
        except BaseException as error:
            cleanup_error_class = type(error).__name__
            if primary_error_class is None:
                raise
        finally:
            durations_ms["total"] = round((monotonic() - started) * 1000)
            status = "passed" if outcome == "passed" and cleanup_error_class is None else "failed"
            _write_result(
                started_at=started_at,
                run_id=run_id,
                status=status,
                outcome=outcome,
                durations_ms=durations_ms,
                resource_ids=resource_ids,
                job_counts=job_counts,
                primary_error_class=primary_error_class,
                cleanup_error_class=cleanup_error_class,
            )
