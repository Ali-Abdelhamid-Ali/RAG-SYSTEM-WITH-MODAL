import secrets

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import CatalogVersion, ErrorCode, FilePart, Tombstone, UploadComplete
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.models.rag_library import RagLibraryJob
from scr.shared.service_auth import ServiceAuthRequest, ServicePurpose, sign_http_request
from test.scr.v2_support import academic, event_for, now_ms, request


def catalog(body=b"%PDF-TEST protected PDF canary", **change):
    values = dict(catalog_id="catalog-a", catalog_version=1, resource=academic(), source_digest=sha256(body), byte_length=len(body),
                  page_count=1, upload_id="upload-a", part_count=(len(body)+1048575)//1048576, generation=1)
    return CatalogVersion(**{**values, **change})


def admit(world, c):
    response = world.exchange_direct(request([event_for(c, "library-admin")], purpose="library-admin"))
    assert response.acks[0].outcome == "accepted", response


def put(world, body, *, upload_id="upload-a", number="0", query="catalog_version=1&generation=1"):
    facts = ServiceAuthRequest("PUT", "https", "rag.test", f"/v2/bridge/files/{upload_id}/parts/{number}", query, {}, body)
    headers = sign_http_request(facts, key=world.keys[ServicePurpose.LIBRARY_ADMIN], owner_user_id=None, channel_id=None, nonce=secrets.token_hex(16))
    return world.client.put(facts.target_uri, content=body, headers={**headers, "content-type": "application/octet-stream"})


def test_parts_are_durable_encrypted_and_duplicate_poll_ack_is_safe(world):
    body = b"%PDF-TEST protected PDF canary"
    c = catalog(body)
    admit(world, c)
    first = put(world, body)
    assert first.status_code == 200, first.text
    assert first.json()["receipt"]["outcome"] == "accepted"
    assert "signature" in first.headers
    assert put(world, body).json()["receipt"]["outcome"] == "duplicate"
    with world.sessions() as session:
        row = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-part"))
        assert body not in row.v2_bytes
        assert world.library.plaintext(row) == body
    done = UploadComplete(upload_id=c.upload_id, catalog_id=c.catalog_id, catalog_version=1, source_digest=c.source_digest, generation=1)
    assert world.exchange_direct(request([event_for(done, "library-admin")], purpose="library-admin")).acks[0].outcome == "accepted"
    with world.sessions() as session:
        row = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-catalog"))
        assert row.state == "pending"  # awaiting sandbox/writer, never index-ready


@pytest.mark.parametrize("query", ["catalog_version=1&generation=1&generation=1", "catalog_version=01&generation=1", "catalog_version=1&generation=+1", "catalog_version=1&generation=1&url=x", "catalog_version=1", "catalog_version=1&%67eneration=1"])
def test_ambiguous_part_query_is_refused(world, query):
    admit(world, catalog())
    assert put(world, b"%PDF-TEST protected PDF canary", query=query).status_code in {400, 401}


def test_changed_part_bytes_conflict_and_missing_parts_cannot_complete(world):
    c = catalog()
    admit(world, c)
    done = UploadComplete(upload_id=c.upload_id, catalog_id=c.catalog_id, catalog_version=1, source_digest=c.source_digest, generation=1)
    ack = world.exchange_direct(request([event_for(done, "library-admin")], purpose="library-admin")).acks[0]
    assert ack.code == ErrorCode.UPLOAD_INCOMPLETE
    assert put(world, b"%PDF-TEST protected PDF canary").status_code == 200
    assert put(world, b"XPDF-TEST protected PDF canary").status_code == 409


def test_tombstone_prevents_late_part_upload_and_stale_catalog(world):
    admit(world, catalog())
    tomb = Tombstone(resource_id="resource-a", resource_version=1, generation=2, catalog_version=2, reason="revoked", occurred_at_ms=now_ms())
    ack = world.exchange_direct(request([event_for(tomb, "library-admin")], purpose="library-admin")).acks[0]
    assert ack.outcome == "accepted"
    assert put(world, b"%PDF-TEST protected PDF canary").json()["code"] == "tombstoned"
    stale = catalog(upload_id="upload-b")
    ack = world.exchange_direct(request([event_for(stale, "library-admin", event_id="stale-catalog")], purpose="library-admin")).acks[0]
    assert ack.code in {ErrorCode.TOMBSTONED, ErrorCode.IDEMPOTENCY_CONFLICT}


def test_only_one_active_upload_per_site(world):
    admit(world, catalog())
    other = catalog(catalog_id="catalog-b", upload_id="upload-b", resource=academic(resource_id="resource-b"))
    ack = world.exchange_direct(request([event_for(other, "library-admin")], purpose="library-admin")).acks[0]
    assert ack.code == ErrorCode.BUDGET_EXCEEDED
