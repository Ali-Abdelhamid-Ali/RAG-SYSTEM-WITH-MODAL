"""Named projected native/own DB double. No native/MVCC/HTTP acceptance claim."""
import importlib
from types import SimpleNamespace as NS

import pytest
from full_sources_double import sources_site, auth_site, site, pdf_file, move_lesson  # noqa: F401


@pytest.fixture
def academic_site(sources_site,monkeypatch):
    s=sources_site;f=s.f
    f.conf.update(assistant_full_academic_transport_enabled=True,assistant_full_contract_set_digest='a'*64)
    s.outbox=importlib.import_module('raven_chat_bridge.full_academic_outbox')
    s.transport=importlib.import_module('raven_chat_bridge.full_file_transport')
    s.rows[s.outbox.EVENT]={};s.rows[s.outbox.TRANSFER]={}
    s.put('Has Role','synthetic-operator-role',parent=f.session.user,parenttype='User',parentfield='roles',role='System Manager')
    previous=f.db.get_values
    def values(doctype,filters,fieldname,*,as_dict,for_update,cache,order_by=None,limit):
        if doctype not in {s.outbox.EVENT,s.outbox.TRANSFER,'User','Has Role'}:
            return previous(doctype,filters,fieldname,as_dict=as_dict,for_update=for_update,cache=cache,order_by=order_by,limit=limit)
        assert as_dict and cache is False and order_by in (None,'creation asc')
        if for_update is False:assert doctype in {s.outbox.EVENT,s.outbox.TRANSFER}
        data=list(s.rows.get(doctype,{}).values())
        s.trace.append(('academic_values',doctype,for_update,tuple(fieldname)))
        for key,value in filters.items():
            if type(value) is list:
                op,target=value
                if op=='in':data=[row for row in data if row.get(key) in target]
                elif op=='<=':data=[row for row in data if row.get(key,0)<=target]
                else:raise AssertionError('undeclared academic fixture query')
            else:data=[row for row in data if row.get(key)==value]
        return [{key:row.get(key) for key in fieldname} for row in data[:limit]]
    monkeypatch.setattr(f.db,'get_values',values)
    f.db.commit()  # Native fixture rows are committed before begin_fresh boundaries.
    s.scope=[{'course':'C','lesson':'L1'}]
    return s


def body(response):
    import json
    return response.get_json()['message']


def plan(s,scope=None):
    return body(s.outbox.preview(scope or s.scope))


def confirm(s,scope=None,*,mass=False):
    scope=scope or s.scope;p=plan(s,scope)
    result=body(s.outbox.confirm(scope,p['plan_digest'],mass))
    return p,result


def ack(s,request,outcome='accepted',code=None,retry=None):
    return s.outbox.models.FullResponse(contract='assistant-v2.1',profile='full-r1',domain='control.response',
        direction='rag-to-native',site=request.site,purpose=request.purpose,owner=None,channel_id=None,
        poll_nonce=request.poll_nonce,request_digest=s.outbox.rules.digest(request.model_dump(mode='json')),
        events=[],acks=[{'event_id':event.event_id,'idempotency_key':event.idempotency_key,'outcome':outcome,
            'refusal_code':code,'retry':retry or {'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}}
            for event in request.events])
