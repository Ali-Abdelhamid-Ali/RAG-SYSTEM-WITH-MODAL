import pytest

from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.tuple_schema import RetrievalRefused
from test.scr.stores.library.v2_support import SCHEMA, Derivatives, Ledger, index, point, scope


def writer_setup():
    boundary, client = index()
    ledger = Ledger()
    derivatives = Derivatives()
    return MediatedWriter(boundary=boundary, ledger=ledger, derivatives=derivatives), boundary, client, ledger, derivatives


def test_publish_checks_current_tombstone_before_each_batch_and_keeps_heartbeat():
    writer, boundary, client, ledger, _ = writer_setup()
    calls = []
    original = client.upsert

    def upsert(**kwargs):
        calls.append(len(kwargs["points"]))
        return original(**kwargs)

    client.upsert = upsert
    beats = []
    writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, points=[point(index=i) for i in range(65)], heartbeat=lambda: beats.append(1))
    assert calls == [64, 1] and len(beats) == 2
    assert ledger.events == ["begin", "check", "check", "check", "check", "end"]
    assert boundary.count(collection=SCHEMA.collection("academic"), scope=scope()) == 65


def test_pause_delete_resume_never_reactivates_late_upserts_even_from_new_writer_instance():
    writer, boundary, _, ledger, derivatives = writer_setup()
    for hybrid in (False, True):
        writer.publish(collection=SCHEMA.collection("academic", hybrid=hybrid), scope=scope(), generation=1, points=[point()], hybrid=hybrid)
    writer.purge(scope=scope(), generation=1)
    for hybrid in (False, True):
        assert boundary.count(collection=SCHEMA.collection("academic", hybrid=hybrid), scope=scope(), hybrid=hybrid) == 0
    fresh = MediatedWriter(boundary=boundary, ledger=ledger, derivatives=derivatives)
    for candidate_writer in (writer, fresh):
        with pytest.raises(RetrievalRefused, match="tombstoned"):
            candidate_writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, points=[point()])
    assert ledger.events.index("pause") < ledger.events.index("purged") < ledger.events.index("resume")
    assert derivatives.calls == [scope()]


def test_inflight_write_prevents_purge_and_no_delete_happens_before_drain():
    writer, boundary, client, ledger, _ = writer_setup()
    token = ledger.begin_write(scope=scope(), generation=1)
    deleted = []
    client.delete = lambda **kw: deleted.append(kw)
    with pytest.raises(RetrievalRefused, match="writer_not_drained"):
        writer.purge(scope=scope(), generation=1)
    assert deleted == [] and "purged" not in ledger.events and "resume" not in ledger.events
    ledger.end_write(token, uncertain=False)
    writer.purge(scope=scope(), generation=1)
    assert len(deleted) == 2


def test_pause_between_check_and_qdrant_completion_blocks_ready_then_purges_late_write():
    writer, boundary, client, ledger, _ = writer_setup()
    original = client.upsert

    def late(**kwargs):
        ledger.pause(scope=scope(), generation=1)
        with pytest.raises(RetrievalRefused, match="writer_not_drained"):
            writer.purge(scope=scope(), generation=1)
        return original(**kwargs)

    client.upsert = late
    with pytest.raises(RetrievalRefused, match="tombstoned"):
        writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, points=[point()])
    assert not ledger.slots
    writer.purge(scope=scope(), generation=1)
    assert boundary.count(collection=SCHEMA.collection("academic"), scope=scope()) == 0


def test_timeout_with_possibly_late_remote_success_keeps_unknown_slot_and_blocks_purge():
    writer, boundary, client, ledger, _ = writer_setup()
    original = client.upsert

    def uncertain(**kwargs):
        original(**kwargs)
        raise TimeoutError("TEST transport timeout")

    client.upsert = uncertain
    with pytest.raises(TimeoutError):
        writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, points=[point()])
    assert next(iter(ledger.slots.values()))[1] == "unknown"
    with pytest.raises(RetrievalRefused, match="writer_not_drained"):
        writer.purge(scope=scope(), generation=1)
    assert "purged" not in ledger.events and "resume" not in ledger.events


def test_failed_purge_readback_keeps_deleting_and_never_resumes():
    writer, boundary, client, ledger, _ = writer_setup()
    boundary.count = lambda **_: 1
    with pytest.raises(RetrievalRefused, match="purge_readback_failed"):
        writer.purge(scope=scope(), generation=1)
    assert "purged" not in ledger.events and "resume" not in ledger.events


def test_fence_failure_before_upsert_does_not_release_a_write_as_unknown():
    writer, _, client, ledger, _ = writer_setup()

    def bad_check(_ledger, _token):
        raise RetrievalRefused("lease_lost")

    ledger.on_check = bad_check
    client.upsert = lambda **_: pytest.fail("no upsert after fence loss")
    with pytest.raises(RetrievalRefused, match="lease_lost"):
        writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, points=[point()])
    assert ledger.slots == {} and ledger.events[-1] == "end"


def test_a_late_producer_cannot_recreate_encrypted_chunks_after_purge():
    from scr.stores.library.indexing_v2 import TupleIndexPipeline
    from test.scr.stores.library.test_retrieval_v2 import Embeddings
    from test.scr.stores.library.v2_support import Chunks, resource, text_store

    writer, _, _, _, _ = writer_setup()
    chunks = Chunks()
    pipeline = TupleIndexPipeline(schema=SCHEMA, embeddings=Embeddings(), text_store=text_store(chunks=chunks), writer=writer)
    writer.purge(scope=scope(), generation=1)
    with pytest.raises(RetrievalRefused, match="tombstoned"):
        pipeline.index(scope=scope(), resource=resource(), chunks={0: b"late-ciphertext-canary"}, generation=1)
    assert chunks.writes == []


def test_pause_during_chunk_preparation_cannot_purge_until_producer_finishes():
    writer, _, _, ledger, _ = writer_setup()

    def prepare():
        with pytest.raises(RetrievalRefused, match="writer_not_drained"):
            writer.purge(scope=scope(), generation=1)
        return [point()]

    with pytest.raises(RetrievalRefused, match="tombstoned"):
        writer.publish(collection=SCHEMA.collection("academic"), scope=scope(), generation=1, prepare=prepare)
    assert not ledger.slots
    writer.purge(scope=scope(), generation=1)
    assert ledger.events[-1] == "resume"


def test_purge_covers_every_registered_embedding_schema_and_both_profiles():
    import warnings
    from dataclasses import replace

    boundary, client = index()
    old_schema = replace(SCHEMA, tokenizer_digest="d" * 64)
    old = type(boundary)(client=client, schema=old_schema, writable=True)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        old.provision()
        old.provision(hybrid=True)
    for target in (boundary, old):
        for hybrid in (False, True):
            target.upsert_readback(collection=target.schema.collection("academic", hybrid=hybrid), scope=scope(), points=[point()], hybrid=hybrid)
    writer = MediatedWriter(boundary=boundary, ledger=Ledger(), derivatives=Derivatives(), purge_boundaries=(boundary, old))
    writer.purge(scope=scope(), generation=1)
    assert all(target.count(collection=target.schema.collection("academic", hybrid=h), scope=scope(), hybrid=h) == 0 for target in (boundary, old) for h in (False, True))


def test_evidence_counts_all_schemas_without_purging_or_claiming_undrained_success():
    from copy import deepcopy
    writer, boundary, client, ledger, derivatives = writer_setup()
    snapshot = [{'versions': [{'resource': scope().any_of[0].model_dump(mode='json')}],
                 'writer_fenced': True, 'producers_drained': True}]
    ledger.evidence = lambda **kwargs: deepcopy(snapshot)
    writer.publish(collection=SCHEMA.collection('academic'), scope=scope(), generation=1, points=[point()])
    before = list(ledger.events)
    result = writer.evidence(scope=scope())
    assert result['vector_count'] == 1 and result['readback_verified'] is False
    assert ledger.events == before and derivatives.calls == []
    boundary.delete(collection=SCHEMA.collection('academic'), scope=scope())
    assert writer.evidence(scope=scope())['readback_verified'] is True
    snapshot[0]['producers_drained'] = False
    assert writer.evidence(scope=scope())['readback_verified'] is False


def test_evidence_refuses_a_changing_fence_snapshot():
    writer, _, _, ledger, _ = writer_setup()
    replies = iter([[{'versions': [{'resource': scope().any_of[0].model_dump(mode='json')}], 'writer_fenced': True, 'producers_drained': True}], []])
    ledger.evidence = lambda **kwargs: next(replies)
    with pytest.raises(RetrievalRefused, match='snapshot_changed'):
        writer.evidence(scope=scope())
