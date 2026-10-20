import importlib
import json
from pathlib import Path

import pytest
from full_auth_double import auth_site, site  # noqa: F401


def test_bootstrap_persists_hash_only_and_emits_exact_c1_authority(auth_site):
    s=auth_site; native_response=s.full_browser.bootstrap(**s.args)
    assert native_response.headers['Cache-Control']=='no-store' and native_response.headers['Pragma']=='no-cache'
    result=native_response.get_json()['message']
    payload=s.full_control.models.BrowserAuthAuthority.model_validate_json(next(iter(s.rows[s.full_sessions.GRANT].values()))['authority_json'])
    assert payload.domain=='browser.bootstrap' and payload.single_use is True
    assert payload.owner.model_dump()==s.owner
    assert payload.code_digest!=result['code']
    assert len(result['code'])==43 and payload.transaction_id==result['transaction_id']
    owned={name:s.rows.get(name,{}) for name in (s.full_sessions.SESSION,s.full_sessions.GRANT,s.full_sessions.EVENT,s.storage.INBOX)}
    assert result['code'] not in json.dumps(owned)
    assert s.f.session.sid not in json.dumps(owned)
    assert 'csrf' not in json.dumps(owned)
    assert len(s.rows[s.full_sessions.SESSION])==1
    assert not any(item[0] in {'set_user','http'} for item in s.trace)
    with pytest.raises(PermissionError):s.full_browser.bootstrap(**s.args)


@pytest.mark.parametrize('change',['origin','csrf','missing-csrf','authorization','cookie','form-sid','guest','read-only','background','impersonation','roles'])
def test_bootstrap_requires_live_native_context_not_client_or_saved_claims(auth_site,change):
    s=auth_site;f=s.f
    if change=='origin':f.local.request.headers['Origin']='https://foreign.invalid'
    if change=='csrf':f.local.request.headers['X-Frappe-CSRF-Token']='wrong'
    if change=='missing-csrf':f.local.request.headers.pop('X-Frappe-CSRF-Token')
    if change=='authorization':f.local.request.headers['Authorization']='token synthetic'
    if change=='cookie':f.local.request.cookies['sid']='foreign-sid'
    if change=='form-sid':f.form_dict['sid']=f.session.sid
    if change=='guest':f.session.user='Guest'
    if change=='read-only':f.flags.read_only=True
    if change=='background':f.local.request=None
    if change=='impersonation':f.session.data.audit_user='operator'
    if change=='roles':s.rows['Has Role'].clear()
    with pytest.raises(PermissionError):s.full_browser.bootstrap(**s.args)
    assert not s.rows.get(s.full_sessions.GRANT)


def test_renew_requires_matching_existing_family_and_preserves_deadline(auth_site):
    s=auth_site; first=s.full_browser.bootstrap(**s.args).get_json()['message']
    args=s.args|{'transaction_id':'30000000-0000-4000-8000-000000000003'}
    with pytest.raises(PermissionError):s.full_browser.renew(**args,family_id='foreign')
    result=s.full_browser.renew(**args,family_id=first['family_id']).get_json()['message']
    assert result['family_id']==first['family_id']
    assert len(s.rows[s.full_sessions.SESSION])==1
    assert next(iter(s.rows[s.full_sessions.SESSION].values()))['expires_at_ms']==910000
    assert len(s.rows[s.full_sessions.GRANT])==2


def test_master_defaults_off_and_explicit_coverage_hold_denies(site,monkeypatch):
    config=importlib.import_module('raven_chat_bridge.config')
    assert config.full_auth_enabled() is False
    monkeypatch.setattr(config,'PERSONAL_NATIVE_COVERAGE_COMPLETE',False)
    site.f.conf.update(assistant_full_enabled=True,assistant_full_auth_enabled=True,assistant_personal_enabled=True)
    assert config.full_auth_configured() is True and config.full_auth_enabled() is False
    assert config.PERSONAL_NATIVE_COVERAGE_COMPLETE is False


def test_private_registry_exactly_matches_profile_inventory(auth_site):
    guard=importlib.import_module('raven_chat_bridge.doctype_guard')
    metadata=json.loads((Path(__file__).resolve().parents[1]/'endpoint_contracts.json').read_text())
    expected={name for names in metadata['doctype_profiles'].values() for name in names}
    assert guard.PRIVATE_DOCTYPES==expected
    assert all(guard.is_private_doctype(name) for name in expected)
    assert not guard.is_private_doctype('Assistant Full Unreviewed')
    assert not guard.is_private_doctype('User')
    for name in expected:
        with pytest.raises(PermissionError):guard.permission(None,user='Administrator')
