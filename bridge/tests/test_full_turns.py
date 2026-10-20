"""Native student gates and immutable metadata handoff; no actual RAG/GPU proof."""
import json
import pytest
from full_checkpoint_double import checkpoint_site, sources_site, auth_site, site, body, prepare, source_ready, metadata_peer  # noqa: F401

REQUEST='30000000-0000-4000-8000-000000000003'


def test_prepare_transports_native_text_but_never_journals_plaintext(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,value=prepare(s,monkeypatch)
    assert result['state']=='pending' and result['handoff_state']=='accepted' and result['api_admission'] is False
    assert len(s.peer_calls)==1
    payload=s.peer_calls[0].events[0].payload
    assert payload.domain=='native.turn' and payload.question=='Synthetic native question'
    assert payload.authority.selection.resources==[value]
    assert payload.authority.expires_at_ms-payload.authority.issued_at_ms<=30000
    own=json.dumps({kind:s.rows[kind] for kind in s.c.OWN})
    assert 'Synthetic native question' not in own
    assert next(iter(s.rows[s.c.DECISION].values()))['event_json']==''
    assert all('instructor_content' not in fields and 'instructor_notes' not in fields for _,_,fields,_ in s.native_reads)


@pytest.mark.parametrize('case',['off','guest','deleted-session','csrf','origin','unenrolled','locked','demo'])
def test_real_native_gate_denies_before_handoff(checkpoint_site,monkeypatch,case):
    s=checkpoint_site;value=source_ready(s);metadata_peer(s,monkeypatch)
    if case=='off':s.f.conf['assistant_full_native_adapters_enabled']=False
    elif case=='guest':s.f.session.user='Guest'
    elif case=='deleted-session':s.rows['Sessions'].clear();s.f.db.commit()
    elif case=='csrf':s.f.local.request.headers['X-Frappe-CSRF-Token']='foreign'
    elif case=='origin':s.f.local.request.headers['Origin']='https://foreign.invalid'
    elif case=='unenrolled':s.state['enrolled']=False
    elif case=='locked':s.state['locked'].add('L1')
    else:s.rows['Course Lesson']['L1']['title']='[EC-DEMO] denied'
    s.f.db.commit()
    with pytest.raises(s.f.PermissionError):s.turns.prepare(s.conversation_id,'Q',[value.resource_id],[],[],REQUEST)
    assert s.peer_calls==[]


@pytest.mark.parametrize('field,value',[('text','Edited native text'),('modified','2026-10-19 00:00:01.000001'),('owner','foreign'),('channel_id','foreign')])
def test_pending_turn_rejects_current_native_question_change(checkpoint_site,monkeypatch,field,value):
    s=checkpoint_site;result,_=prepare(s,monkeypatch)
    s.rows['Raven Message']['Q'][field]=value;s.f.db.commit();s.peer_calls.clear()
    with pytest.raises(s.f.PermissionError):s.turns.poll(s.conversation_id,result['submit']['job_id'])
    assert s.peer_calls==[]


def test_same_request_never_remints_authority_or_retransports_accepted_event(checkpoint_site,monkeypatch):
    s=checkpoint_site;result,value=prepare(s,monkeypatch)
    before={name:row['authority_json'] for name,row in s.rows[s.c.TURN].items()}
    again=body(s.turns.prepare(s.conversation_id,'Q',[value.resource_id],[],[],REQUEST))
    assert again['submit']==result['submit']
    assert before=={name:row['authority_json'] for name,row in s.rows[s.c.TURN].items()}
    assert len(s.peer_calls)==1
    with pytest.raises(s.f.PermissionError):s.turns.prepare(s.conversation_id,'Q',[],[],[],REQUEST)


def test_post_http_native_revoke_cannot_accept_handoff(checkpoint_site,monkeypatch):
    s=checkpoint_site;value=source_ready(s);metadata_peer(s,monkeypatch);peer=s.c.exchange
    def changed(request,**kw):
        response=peer(request,**kw)
        s.rows['Sessions'].clear();s.f.db.commit()
        return response
    monkeypatch.setattr(s.c,'exchange',changed)
    with pytest.raises(s.f.PermissionError):s.turns.prepare(s.conversation_id,'Q',[value.resource_id],[],[],REQUEST)
    assert len(s.peer_calls)==1
    assert all(row['state']!='accepted' for row in s.rows[s.c.DECISION].values())


def test_fresh_phase_clock_includes_first_query_and_lock_wait(checkpoint_site,monkeypatch):
    s=checkpoint_site;route=[]
    # Virtual time is advanced by the first native request, not a later source read.
    now=[0.0];monkeypatch.setattr(s.turns.time,'monotonic',lambda:now[0])
    original=s.full_sessions.current
    def waiting(**kw):
        value=original(**kw);now[0]=1.001;return value
    monkeypatch.setattr(s.full_sessions,'current',waiting)
    with pytest.raises(s.f.PermissionError):s.turns.phase(s.conversation_id,route)


@pytest.mark.parametrize('value',[['x','x'],['x']*101,{},None,[1]])
def test_ids_only_selection_rejects_duplicates_types_and_overflow(checkpoint_site,value):
    with pytest.raises(checkpoint_site.f.PermissionError):checkpoint_site.turns.identifiers(value)


def image_file(s,monkeypatch):
    import io
    from PIL import Image
    from types import SimpleNamespace as NS
    output=io.BytesIO();Image.new('RGB',(2,3)).save(output,format='PNG');data=output.getvalue()
    (s.source_root/'private/files/question.png').write_bytes(data)
    s.put('File','IMAGE',is_private=1,is_folder=0,file_url='/private/files/question.png',modified=s.stamp,content_hash='native-hash')
    provenance=NS(name='synthetic-owned-file-binding',channel_id='synthetic-thread')
    # Named C3 File-provenance port only; image parser/filesystem checks stay real.
    monkeypatch.setattr(s.turns.personal_files,'provenance',lambda name:provenance if name=='IMAGE' else None)
    monkeypatch.setattr(s.turns.personal_files,'checked',lambda row:row)
    s.f.db.commit()  # Native File writer committed before the reader phase.
    return data,provenance


def test_actual_image_decoder_digest_revision_and_after_cpu_stat_recheck(checkpoint_site,monkeypatch):
    s=checkpoint_site;data,provenance=image_file(s,monkeypatch)
    _,_,session,conversation=s.turns.phase(s.conversation_id,[])
    snapshot=s.turns._image('IMAGE',conversation,'synthetic-question',1)
    assert snapshot['resource'].width==2 and snapshot['resource'].height==3
    s.c.r.validate_image_bytes(snapshot['resource'],data)
    s.turns._recheck_image(snapshot,conversation)
    (s.source_root/'private/files/question.png').write_bytes(data+b'changed')
    with pytest.raises(s.f.PermissionError):s.turns._recheck_image(snapshot,conversation)


@pytest.mark.parametrize('case',['foreign-thread','public','symlink','not-image'])
def test_native_image_does_not_trust_url_extension_or_file_id(checkpoint_site,monkeypatch,case):
    s=checkpoint_site;data,provenance=image_file(s,monkeypatch)
    if case=='foreign-thread':provenance.channel_id='foreign-thread'
    elif case=='public':s.rows['File']['IMAGE']['is_private']=0
    elif case=='symlink':
        target=s.source_root/'private/files/question.png';target.unlink();target.symlink_to(s.source_root/'public/files/outside.png')
    else:(s.source_root/'private/files/question.png').write_bytes(b'not an image')
    s.f.db.commit()  # Persist the precise negative case, not a missing fixture.
    _,_,session,conversation=s.turns.phase(s.conversation_id,[])
    with pytest.raises(s.f.PermissionError):s.turns._image('IMAGE',conversation,'synthetic-question',1)
