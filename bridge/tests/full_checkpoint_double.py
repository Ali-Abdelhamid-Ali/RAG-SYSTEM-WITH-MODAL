"""Named transactional native/own projection double; NOT native/MVCC proof.

Native User/Sessions/role/enrollment/lesson gates run through existing helpers.
C3 conversation projection is a fixed fixture port, not body-derived authority.
Crypto tests separately execute the shipped SDK, never a mock verifier.
"""
import importlib
import hashlib
import json
from types import SimpleNamespace as NS

import pytest
from full_sources_double import sources_site, auth_site, site, pdf_file, move_lesson  # noqa: F401


@pytest.fixture
def checkpoint_site(sources_site,monkeypatch):
    s=sources_site;f=s.f
    f.conf.update(assistant_full_native_adapters_enabled=True,assistant_full_contract_set_digest='a'*64,
        assistant_full_native_negotiated_contract_set_digest='a'*64)
    c=importlib.import_module('raven_chat_bridge.full_native_control')
    s.c=c;s.turns=importlib.import_module('raven_chat_bridge.full_turns')
    s.private=importlib.import_module('raven_chat_bridge.full_files')
    s.checkpoints=importlib.import_module('raven_chat_bridge.full_checkpoints')
    s.sync=importlib.import_module('raven_chat_bridge.full_academic_sync')
    for doctype in c.OWN:s.rows.setdefault(doctype,{})
    for doctype in ('Assistant Full Academic Event','Assistant Full Academic Transfer'):s.rows.setdefault(doctype,{})
    previous=f.db.get_values
    def values(doctype,filters,fieldname,*,as_dict,for_update,cache,limit,order_by=None):
        owned=doctype in c.OWN or doctype in {'Assistant Full Academic Event','Assistant Full Academic Transfer'}
        route=doctype==s.fs.SOURCE and for_update is False
        discovery=doctype=='Course Lesson' and fieldname==['name'] and for_update is False
        if not (owned or route or discovery):
            return previous(doctype,filters,fieldname,as_dict=as_dict,for_update=for_update,cache=cache,limit=limit,order_by=order_by)
        assert as_dict is True and cache is False and type(for_update) is bool and type(limit) is int and 1<=limit<=101
        assert not {'instructor_content','instructor_notes'} & set(fieldname)
        assert order_by in (None,'alias asc','name asc','modified asc','creation asc')
        s.trace.append(('adapter_values',doctype,for_update,tuple(fieldname)))
        data=list(s.rows.get(doctype,{}).values())
        for key,expected in filters.items():
            if type(expected) is list:
                op,value=expected
                if op=='in':data=[row for row in data if row.get(key) in value]
                elif op=='>':data=[row for row in data if row.get(key) is not None and row[key]>value]
                elif op=='<=':data=[row for row in data if row.get(key) is not None and row[key]<=value]
                else:raise AssertionError('undeclared adapter projection operator')
            else:data=[row for row in data if row.get(key)==expected]
        if order_by:
            field,_=order_by.split();data.sort(key=lambda row:row.get(field,'') or '')
        return [{key:row.get(key) for key in fieldname} for row in data[:limit]]
    monkeypatch.setattr(f.db,'get_values',values)
    s.conversation_id='20000000-0000-4000-8000-000000000002'
    def conversation(identifier):
        if identifier!=s.conversation_id:c.deny()
        return {'owner':dict(s.owner),'conversation_id':identifier,'conversation_version':1,
            'root_message_id':'synthetic-root','channel_id':'synthetic-thread',
            'native_kind':'ordinary-private-dm-thread','is_ai_thread':False,'thread_bot':None}
    monkeypatch.setattr(s.turns.conversations,'projection',conversation)
    s.put('Raven Message','Q',owner=f.session.user,channel_id='synthetic-thread',text='Synthetic native question',
        modified=s.stamp,is_bot_message=0)
    # Only a native request can create this own C2 family; later RPCs use create=False.
    s.full_sessions.current(create=True)
    f.db.commit()
    s.peer_calls=[]
    return s


def body(response):
    return response.get_json()['message']


def metadata_peer(s,monkeypatch,*,events=None,outcome='accepted'):
    """Typed peer PORT double only. SDK crypto proof lives in the SDK suite."""
    def exchange(request,**kwargs):
        if kwargs.get('before_send'):kwargs['before_send']()
        s.peer_calls.append(request)
        raw=s.c.r.canonical_json(request.model_dump(mode='json'))
        s.c.storage.release_connection()
        return s.c.m.FullResponse(**s.c.F,domain='control.response',direction='rag-to-native',site=request.site,
            purpose=request.purpose,owner=request.owner,channel_id=request.channel_id,poll_nonce=request.poll_nonce,
            request_digest=hashlib.sha256(raw).hexdigest(),events=events or [],
            acks=[{'event_id':event.event_id,'idempotency_key':event.idempotency_key,'outcome':outcome,
                'refusal_code':None,'retry':{'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}}
                for event in request.events])
    monkeypatch.setattr(s.c,'exchange',exchange)


def source_ready(s):
    graph=s.fs.graph('C','L1')
    catalog=s.academic.publish(s.academic.read_lesson(graph))
    # Explicit synthetic registry FACT for nonpaid adapter comparisons only.
    # This call is never represented as actual C5 index/Qdrant evidence.
    s.fs.record_index_ready(catalog.resource.resource_id,expected_version=1,expected_generation=1,
        expected_sha256=catalog.resource.original_sha256)
    s.f.db.commit()
    return catalog.resource


def prepare(s,monkeypatch):
    value=source_ready(s);metadata_peer(s,monkeypatch)
    result=body(s.turns.prepare(s.conversation_id,'Q',[value.resource_id],[],[],
        '30000000-0000-4000-8000-000000000003'))
    s.f.db.commit()  # Successful native POST boundary, before another begin_fresh.
    return result,value
