"""Owner-scoped foreground ingest metadata; synthetic receipts never prove indexing."""
import hashlib
import json
import uuid
import pytest
from full_checkpoint_double import checkpoint_site, sources_site, auth_site, site, body, metadata_peer  # noqa: F401

REQUEST='30000000-0000-4000-8000-000000000003'
DIGEST=hashlib.sha256(b'synthetic pdf').hexdigest()


def upload(s,monkeypatch):
    metadata_peer(s,monkeypatch)
    value=s.c.m.PrivateUploadIntent.model_validate(body(s.private.private_intent(s.conversation_id,DIGEST,13,REQUEST)))
    return value,s.f.get_doc(s.c.PRIVATE,value.resource_id,for_update=True)


def stored(s,monkeypatch):
    intent,doc=upload(s,monkeypatch);_,session=s.full_sessions.current(create=False)
    receipt=s.c.m.PrivateStorageReceipt(**s.c.F,domain='private.storage-receipt',owner=session.owner,
        upload_id=intent.upload_id,resource_id=intent.resource_id,resource_version=1,storage_receipt_id='synthetic-storage',
        original_sha256=DIGEST,byte_length=13,page_count=1,media_type='application/pdf',encrypted_at_rest=True,
        file_validation='server-verified-pdf',ready_for_reuse=False)
    event=s.c.m.ControlEvent(event_id='synthetic-storage-event',idempotency_key=s.c.r.event_key(receipt),payload=receipt)
    s.private.receive(doc,event,session);s.f.db.commit()
    return intent,doc,receipt


def test_intent_registered_before_delivery_and_no_original_native_copy(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc=upload(s,monkeypatch)
    assert doc.state=='pending' and doc.expires_at_ms==intent.issued_at_ms+300000
    assert doc.ingest_id==s.c.storage.reference_id('full-private-ingest',intent.owner.site,intent.upload_id,intent.resource_id,1)
    assert len(s.peer_calls)==1 and s.peer_calls[0].events[0].payload==intent
    assert all('data_b64' not in row and 'question' not in row for row in s.rows[s.c.PRIVATE].values())
    again=body(s.private.private_intent(s.conversation_id,DIGEST,13,REQUEST))
    assert again==intent.model_dump(mode='json') and len(s.peer_calls)==1
    current=s.rows[s.c.PRIVATE][doc.name]
    assert current['poll_attempts']==0 and current['ingest_id']==doc.ingest_id
    assert current['expires_at_ms']==doc.expires_at_ms
    assert len([row for row in s.rows[s.c.DECISION].values() if row['record_kind']=='outgoing'])==1


def test_deterministic_ingest_id_has_explicit_cross_consumer_vector(checkpoint_site):
    parts=('full-private-ingest','synthetic.invalid','10000000-0000-4000-8000-000000000001',
        '20000000-0000-4000-8000-000000000002',1)
    digest=hashlib.sha256(json.dumps(parts,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    expected=str(uuid.uuid5(uuid.NAMESPACE_URL,'assistant-v2:'+digest))
    assert checkpoint_site.c.storage.reference_id(*parts)==expected
    assert digest=='8dbbab2c5719e8c07e0b4d764e673cdf69ba9750a55722faefa5e532b50890dc'
    assert expected=='b5550b92-743e-5b48-8bd9-b8cd4291d3e7'


def test_pending_progress_is_not_reuse_authority_and_never_renews_deadline(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc=upload(s,monkeypatch);deadline=doc.expires_at_ms
    answer=body(s.private.private_reuse(doc.name,1))
    assert answer=={'state':'pending','authority':None}
    current=s.rows[s.c.PRIVATE][doc.name]
    assert current['expires_at_ms']==deadline and current['ingest_id']==doc.ingest_id


def test_storage_ownership_before_question_and_original_download_is_independent_of_index(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch)
    assert doc.state=='stored' and not receipt.ready_for_reuse
    ack=s.c.m.PrivateOwnershipAck.model_validate_json(doc.ack_json)
    assert ack.accepted and ack.storage_receipt_digest==s.c.r.wire_digest(receipt)
    authority=body(s.private.private_read(doc.name,1))
    assert authority['domain']=='private.file-read' and authority['resource']['original_sha256']==DIGEST
    assert authority['expires_at_ms']-authority['issued_at_ms']<=1000
    assert not doc.ready_json


@pytest.mark.parametrize('change',['owner','version','forgotten','guest'])
def test_private_state_and_read_never_leak_to_wrong_authority(checkpoint_site,monkeypatch,change):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch)
    if change=='owner':s.rows[s.c.PRIVATE][doc.name]['native_owner']='foreign'
    elif change=='forgotten':s.rows[s.c.PRIVATE][doc.name]['state']='forgotten'
    elif change=='guest':s.f.session.user='Guest'
    s.f.db.commit()
    with pytest.raises(s.f.PermissionError):s.private.private_reuse(doc.name,2 if change=='version' else 1)
    with pytest.raises(s.f.PermissionError):s.private.private_read(doc.name,2 if change=='version' else 1)


def test_storage_receipt_digest_and_owner_must_match_original_intent(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc=upload(s,monkeypatch);_,session=s.full_sessions.current(create=False)
    receipt=s.c.m.PrivateStorageReceipt(**s.c.F,domain='private.storage-receipt',owner=session.owner,
        upload_id=intent.upload_id,resource_id=intent.resource_id,resource_version=1,storage_receipt_id='synthetic-storage',
        original_sha256='f'*64,byte_length=13,page_count=1,media_type='application/pdf',encrypted_at_rest=True,
        file_validation='server-verified-pdf',ready_for_reuse=False)
    event=s.c.m.ControlEvent(event_id='wrong-storage',idempotency_key=s.c.r.event_key(receipt),payload=receipt)
    with pytest.raises(s.c.r.Refusal,match='storage-receipt-mismatch'):s.private.receive(doc,event,session)
    assert doc.state=='pending' and not doc.storage_json and not doc.ready_json


def test_forget_fences_old_progress_without_claiming_physical_cleanup(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch)
    answer=body(s.private.private_forget(doc.name,1,REQUEST))
    assert answer['cleanup']=='pending' and answer['tombstone']['domain']=='resource.forget'
    saved=s.rows[s.c.PRIVATE][doc.name]
    assert saved['state']=='forgotten' and saved['fence']>0
    calls=len(s.peer_calls)
    again=body(s.private.private_forget(doc.name,1,REQUEST))
    assert again==answer and len(s.peer_calls)==calls
    with pytest.raises(s.f.PermissionError):s.private.private_read(doc.name,1)


def test_independent_ingest_request_before_question_is_denied_until_c5(checkpoint_site,monkeypatch):
    from contracts.assistant_v21.goldens import resource_lifecycle_extension_vectors as v
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch);_,session=s.full_sessions.current(create=False)
    raw=v.request().model_dump(mode='json')
    raw.update(owner=session.owner.model_dump(mode='json'),family_id=session.family_id,session_epoch=session.session_epoch,
        resource=s.private.resource(doc).model_dump(mode='json'),upload_id=doc.upload_id,ingest_id=doc.ingest_id,
        storage_receipt_digest=s.c.r.wire_digest(receipt),ownership_ack_digest=s.c.r.wire_digest(s.c.m.PrivateOwnershipAck.model_validate_json(doc.ack_json)),
        original_deadline_ms=doc.expires_at_ms,requested_at_ms=10000,deadline_ms=11000)
    request=s.c.m.PrivateIngestRequest.model_validate(raw)
    event=s.c.m.ControlEvent(event_id='ingest-without-question',idempotency_key=s.c.r.event_key(request),payload=request)
    s.private.receive(doc,event,session)
    decision=next(s.c.m.PrivateIngestDecision.model_validate_json(row['event_json']) for row in s.rows[s.c.DECISION].values()
        if row['record_kind']=='outgoing' and row['purpose']=='library' and 'private.ingest-decision' in row['event_json'])
    assert decision.outcome=='deny' and decision.code=='profile-disabled' and decision.permit is None
    assert not s.rows[s.c.TURN] and doc.state=='ingesting' and not doc.ready_json


def ready_fixture(s,doc):
    ready=s.c.m.PrivateReady(**s.c.F,domain='private.ready',resource=s.private.resource(doc),parser_digest='a'*64,
        chunker_digest='b'*64,embedding_digest='c'*64,tokenizer_digest='d'*64,schema_version=1,
        artifact_fingerprint='e'*64,derivative_generation=1,indexed_chunk_count=1)
    return ready.model_copy(update={'artifact_fingerprint':s.c.r.private_fingerprint(ready)})


def test_signed_ready_is_not_physical_index_proof(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch);_,session=s.full_sessions.current(create=False)
    ready=ready_fixture(s,doc)
    event=s.c.m.ControlEvent(event_id='signed-ready',idempotency_key=s.c.r.event_key(ready),payload=ready)
    s.private.receive(doc,event,session)
    assert doc.state=='stored' and not doc.ready_json
    record=next(row for row in s.rows[s.c.DECISION].values() if row['event_id']=='signed-ready')
    assert record['state']=='refused' and record['safe_code']=='profile-disabled'


def test_trusted_ready_fixture_reuse_is_read_only_without_another_embedding(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch)
    # Explicit fixture-only trusted completed artifact. This is not a C5 result.
    ready=ready_fixture(s,doc);s.c.save(doc,state='ready',ready_json=ready.model_dump_json());s.f.db.commit()
    before=len(s.peer_calls)
    for _ in range(2):
        response=body(s.private.private_reuse(doc.name,1))
        assert response['state']=='ready' and response['authority']['ingest_again'] is False
        assert response['authority']['embed_again'] is False
    assert len(s.peer_calls)==before


def test_same_owner_new_native_login_retains_original_read_without_old_grant(checkpoint_site,monkeypatch):
    s=checkpoint_site;intent,doc,receipt=stored(s,monkeypatch)
    sid='synthetic-second-native-session'
    s.f.session.sid=sid;s.f.local.session_obj.sid=sid;s.f.local.request.cookies['sid']=sid
    s.put('Sessions',sid,sid=sid,user=s.f.session.user,status='Active',lastupdate='2026-10-19 00:00:00')
    _,fresh=s.full_sessions.current(create=True);s.f.db.commit()
    assert fresh.family_id!=intent.session.family_id
    answer=body(s.private.private_read(doc.name,1))
    assert answer['current_session']['family_id']==fresh.family_id
    assert answer['resource']['resource_id']==doc.name
    assert s.rows[s.c.PRIVATE][doc.name]['storage_json']==receipt.model_dump_json()
