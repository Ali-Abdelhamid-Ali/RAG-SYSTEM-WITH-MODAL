import os
from dataclasses import replace

import pytest
from sqlalchemy import create_engine, event, text

from contracts.assistant_v2.rules import ContractRefusal, dependency_hash
from scr.stores.library.encrypted_text import RETENTION_MS, EncryptedTextStore, SQLChunkRepository
from scr.stores.library.tuple_schema import RetrievalRefused
from test.scr.stores.library.v2_support import NOW, Chunks, Permits, binding, manifest, permit, resource, scope, text_store


def setup_read(*, count=2, clock=None):
    repo, grants = Chunks(), Permits()
    store = text_store(chunks=repo, permits=grants, clock=clock)
    rows = store.seal_batch(resource=resource(), chunks={i: f"CANARY-{i}".encode() for i in range(count)})
    m = manifest(*[{"dependency_id": r.chunk_id, "kind": "chunk", "digest": r.chunk_digest, "version": 1, "resource": resource()} for r in rows])
    p = grants.issue(permit(hash=dependency_hash(m)))
    return store, repo, grants, rows, m, p


def test_encrypted_at_rest_and_exact_batch_fetch_after_authoritative_single_use_permit():
    store, repo, grants, rows, m, p = setup_read(count=5)
    assert repo.reads == []
    assert all(b"CANARY" not in r.ciphertext for r in rows)
    assert all(len(r.nonce) == 12 and r.key_id == "key-test" for r in rows)
    assert len({r.nonce for r in rows}) == 5
    output = store.read(permit=p, manifest=m, scope=scope())
    assert set(output.values()) == {f"CANARY-{i}".encode() for i in range(5)}
    assert len(repo.reads) == 1 and len(repo.reads[0][1]) == 5
    assert grants.calls == [p.permit_id]
    with pytest.raises(ContractRefusal, match="permit_used"):
        store.read(permit=p, manifest=m, scope=scope())
    assert len(repo.reads) == 1


@pytest.mark.parametrize("bad", [None, {}, object()])
def test_missing_permit_never_fetches_sql(bad):
    store, repo, _, _, m, _ = setup_read()
    with pytest.raises(RetrievalRefused, match="text_permit_required"):
        store.read(permit=bad, manifest=m, scope=scope())
    assert repo.reads == []


@pytest.mark.parametrize(
    "changes", [{"stage": "scope"}, {"dependency_hash": "9" * 64}, {"consumer": "gateway", "stage": "generation"}, {"binding": binding(owner_pseudonym="other")}, {"policy_version": "other"}]
)
def test_wrong_stage_binding_hash_or_policy_never_fetches(changes):
    store, repo, _, _, m, p = setup_read()
    p = p.model_copy(update=changes)
    with pytest.raises((RetrievalRefused, ContractRefusal, ValueError)):
        store.read(permit=p, manifest=m, scope=scope())
    assert repo.reads == []


def test_schema_valid_but_unissued_permit_is_not_authority():
    store, repo, _, _, m, p = setup_read()
    with pytest.raises(RetrievalRefused, match="permit_unissued"):
        store.read(permit=p.model_copy(update={"permit_id": "forged"}), manifest=m, scope=scope())
    assert repo.reads == []


@pytest.mark.parametrize("delta", [-1, 1000, 1001])
def test_expired_and_future_permits_have_no_grace(delta):
    store, repo, _, _, m, p = setup_read(clock=lambda: NOW + delta)
    # issuance above uses the fixed native time NOW, independent of local clock.
    with pytest.raises(ContractRefusal):
        store.read(permit=p, manifest=m, scope=scope())
    assert repo.reads == []


@pytest.mark.parametrize("scope_change", [{"owner": "other"}, {"site": "other.invalid"}])
def test_cross_tenant_or_owner_is_refused_before_sql(scope_change):
    store, repo, _, _, m, p = setup_read()
    s = scope(resource(site=scope_change.get("site", "test.invalid")), **scope_change)
    with pytest.raises(RetrievalRefused, match="dependency_mismatch"):
        store.read(permit=p, manifest=m, scope=s)
    assert repo.reads == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("chunk_digest", "f" * 64),
        ("tuple_tag", "f" * 64),
        ("chunk_index", 40),
        ("key_id", "unknown"),
        ("ciphertext", b"broken"),
        ("expires_at_ms", NOW),
        ("nonce", b"x" * 12),
        ("tenant", "other.invalid"),
    ],
)
def test_swapped_corrupt_expired_or_wrong_key_rows_fail_closed(field, value):
    store, repo, _, rows, m, p = setup_read(count=1)
    row = rows[0]
    repo.rows[(row.tenant, row.chunk_id)] = replace(row, **{field: value})
    with pytest.raises(RetrievalRefused):
        store.read(permit=p, manifest=m, scope=scope())


def test_ciphertext_and_metadata_are_both_authenticated_even_with_matching_digest():
    store, repo, _, rows, m, p = setup_read(count=1)
    row = rows[0]
    repo.rows[(row.tenant, row.chunk_id)] = replace(row, expires_at_ms=NOW + 1000)
    with pytest.raises(RetrievalRefused, match="chunk_authentication_failed"):
        store.read(permit=p, manifest=m, scope=scope())


def test_missing_chunk_refuses_whole_batch_and_retention_is_bounded():
    store, repo, _, rows, m, p = setup_read()
    del repo.rows[(rows[0].tenant, rows[0].chunk_id)]
    with pytest.raises(RetrievalRefused, match="chunks_unavailable"):
        store.read(permit=p, manifest=m, scope=scope())
    with pytest.raises(RetrievalRefused, match="chunk_retention_invalid"):
        store.seal_batch(resource=resource(), chunks={0: b"x"}, ttl_ms=RETENTION_MS + 1)


def test_real_sql_repository_uses_one_executemany_and_one_select_for_a_batch():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text("""CREATE TABLE rag_encrypted_chunks (
            tenant TEXT, chunk_id TEXT, tuple_tag TEXT, chunk_index INTEGER, chunk_digest TEXT,
            key_id TEXT, nonce BLOB, ciphertext BLOB, created_at_ms BIGINT, expires_at_ms BIGINT,
            PRIMARY KEY (tenant,chunk_id), UNIQUE(key_id,nonce))""")
        )
    calls = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, s, p, ctx, many: calls.append((s, many)))
    grants = Permits()
    repo = SQLChunkRepository(engine.begin)
    store = EncryptedTextStore(repository=repo, keys={"key-test": os.urandom(32)}, active_key_id="key-test", permits=grants, now_ms=lambda: NOW)
    rows = store.seal_batch(resource=resource(), chunks={i: ("SQL-CANARY-" + str(i)).encode() for i in range(10)})
    m = manifest(*[{"dependency_id": r.chunk_id, "kind": "chunk", "digest": r.chunk_digest, "version": 1, "resource": resource()} for r in rows])
    p = grants.issue(permit(hash=dependency_hash(m)))
    assert len(calls) == 2 and calls[-1][1] is True
    calls.clear()
    result = store.read(permit=p, manifest=m, scope=scope())
    assert len(result) == 10
    assert len(calls) == 1 and calls[0][1] is False
    assert all("SQL-CANARY" not in statement for statement, _ in calls)
    original_rows = repo.fetch_batch(tenant="test.invalid", chunk_ids=tuple(r.chunk_id for r in rows))
    store._now = lambda: NOW + 1000
    registered = []
    store._register = lambda **kwargs: registered.append(kwargs["rows"])
    returned = store.seal_batch(resource=resource(), chunks={i: ("SQL-CANARY-" + str(i)).encode() for i in range(10)})
    original_by_id = {row.chunk_id: row for row in original_rows}
    assert {row.chunk_id: row for row in returned} == original_by_id
    assert len(registered) == 1 and {row.chunk_id: row for row in registered[0]} == original_by_id
    retried_rows = repo.fetch_batch(tenant="test.invalid", chunk_ids=tuple(r.chunk_id for r in rows))
    assert original_rows == retried_rows, "retry must not overwrite ciphertext, nonce or retention"
    with pytest.raises(RetrievalRefused, match="immutable_chunk_conflict"):
        store.seal_batch(resource=resource(), chunks={0: b"changed"})
    engine.dispose()


def test_private_text_requires_owner_tuple_and_an_explicit_extended_profile():
    from contracts.assistant_v2.models import PrivateTuple
    from scr.stores.library.tuple_schema import chunk_id

    repo, grants = Chunks(), Permits()
    store = text_store(chunks=repo, permits=grants)
    res = PrivateTuple(site="test.invalid", owner_pseudonym="owner-test", resource_id="upload-test", resource_version=1)
    row = store.seal_batch(resource=res, chunks={0: b"PRIVATE-CANARY"})[0]
    dep = {"dependency_id": row.chunk_id, "kind": "chunk", "digest": row.chunk_digest, "version": 1, "resource": res}
    base = manifest()
    from contracts.assistant_v2.models import PromptManifest

    m = PromptManifest.model_validate({**base.model_dump(mode="json"), "profile": "extended", "dependencies": [base.dependencies[0].model_dump(mode="json"), dep]})
    p = grants.issue(permit(hash=dependency_hash(m)))
    assert store.read(permit=p, manifest=m, scope=scope(res)) == {chunk_id(res, 0): b"PRIVATE-CANARY"}
