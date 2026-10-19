"""Owned-table portable double; native HTTP/MVCC/hook acceptance remains separate."""
import importlib
import sys
import types
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401


@pytest.fixture
def auth_site(site, monkeypatch):
    f = site.f
    model=types.ModuleType('frappe.model');document=types.ModuleType('frappe.model.document');document.Document=object
    monkeypatch.setitem(sys.modules,'frappe.model',model)
    monkeypatch.setitem(sys.modules,'frappe.model.document',document)
    f.conf.update(assistant_full_enabled=True, assistant_full_auth_enabled=True, assistant_personal_enabled=True)
    f.flags = NS(read_only=False)
    sid = 'synthetic-native-session-000000001'
    f.session.sid = sid
    f.session.data = NS(csrf_token='synthetic-csrf', session_expiry='01:00:00', last_updated='native-now')
    f.native_elapsed=0
    f.utils.now=lambda:'native-now'
    f.utils.time_diff_in_seconds=lambda now,last:f.native_elapsed
    native_sessions=types.ModuleType('frappe.sessions')
    native_sessions.get_expiry_in_seconds=lambda value:3600
    native_sessions.get_expired_threshold=lambda:'2026-10-18 00:00:00'
    monkeypatch.setitem(sys.modules,'frappe.sessions',native_sessions)
    site.put('Sessions',sid,sid=sid,user=f.session.user,status='Active',lastupdate='2026-10-19 00:00:00')
    f.local.session_obj = NS(sid=sid, user=f.session.user)
    f.local.request = NS(method='POST', headers={'Origin':'https://' + f.local.site,
        'X-Frappe-CSRF-Token':'synthetic-csrf','Sec-Fetch-Site':'same-origin'}, cookies={'sid':sid})
    f.form_dict = {}
    for row in site.rows['Has Role'].values():
        row['parentfield'] = 'roles'
    old_get = f.get_doc
    monkeypatch.setattr(f, 'get_doc', lambda *a, **kw:old_get(*a))
    def save(doc, **kw):
        site.rows[doc.doctype][doc.name] = {k:v for k,v in vars(doc).items() if k != '_before'}
        site.trace.append(('save',doc.doctype,doc.name))
        return doc
    monkeypatch.setattr(site.Doc, 'save', save, raising=False)
    monkeypatch.setattr(f.db, 'table_exists', lambda name:name in site.rows, raising=False)
    old_values = f.db.get_values
    def get_values(doctype, filters, fieldname, *, as_dict, limit, for_update, cache, order_by=None):
        if doctype not in {'Assistant Full Session','Assistant Full Auth Grant','Assistant Full Auth Event','Sessions'}:
            return old_values(doctype, filters, fieldname, as_dict=as_dict, limit=limit, for_update=for_update, cache=cache)
        assert cache is False
        if for_update is False:
            assert doctype=='Assistant Full Auth Event' and fieldname==['name','family_id'] and limit==10
            assert set(filters)=={'site','state','lease_until_ms'}
        else:assert for_update is True
        site.trace.append(('full_values',doctype,for_update,tuple(fieldname)))
        data=list(site.rows.get(doctype,{}).values())
        for key,value in filters.items():
            if isinstance(value,list):
                op,target=value
                if op=='in':data=[row for row in data if row.get(key) in target]
                elif op=='>':data=[row for row in data if row.get(key,0)>target]
                elif op=='<=':data=[row for row in data if row.get(key,0)<=target]
                else:raise AssertionError('unsupported fixture operator')
            else:data=[row for row in data if row.get(key)==value]
        if order_by:
            assert order_by=='session_epoch desc'
            data.sort(key=lambda row:row['session_epoch'],reverse=True)
        return [{key:row.get(key) for key in fieldname} for row in data[:limit]]
    monkeypatch.setattr(f.db,'get_values',get_values)
    sessions = importlib.import_module('raven_chat_bridge.full_sessions')
    monkeypatch.setattr(sessions.config, 'PERSONAL_NATIVE_COVERAGE_COMPLETE', True)
    owner = {'site':f.local.site,'owner_pseudonym':'synthetic-owner',
        'assistant_id':'10000000-0000-4000-8000-000000000001','ownership_version':1,'parent_channel_id':'synthetic-parent'}
    # C3 binding graph is an explicit port double; eligibility/current native role reads stay real.
    monkeypatch.setattr(sessions.ownership,'current',lambda **kw:NS(name=owner['assistant_id']))
    monkeypatch.setattr(sessions.ownership,'projection',lambda binding:dict(owner))
    monkeypatch.setattr(sessions.storage,'now_ms',lambda:10000)
    browser = importlib.import_module('raven_chat_bridge.full_browser')
    control = importlib.import_module('raven_chat_bridge.full_control')
    site.full_sessions,site.full_browser,site.full_control = sessions,browser,control
    site.owner = owner
    site.args = dict(transaction_id='20000000-0000-4000-8000-000000000002',pkce_challenge='c'*43,
        state_digest='1'*64,nonce_digest='2'*64)
    return site
