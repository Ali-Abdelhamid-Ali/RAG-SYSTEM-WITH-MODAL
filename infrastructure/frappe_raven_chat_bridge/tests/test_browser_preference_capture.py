"""Native transaction snapshot; source edits never recapture a later preference."""
import importlib,json
from types import SimpleNamespace as NS
import pytest
from test_student_isolation import isolated,A

@pytest.fixture
def capture(isolated,monkeypatch):
    f=isolated.frappe
    f.conf.update(raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True)
    module=importlib.import_module('raven_chat_bridge.browser_library')
    field=module.LIBRARY_CHAT_SELECTION_FIELD
    values={'parent-a':json.dumps({'courses':[]})};locks=[];writes=[]
    native=f.db.get_value
    def get_value(kind,key,column,**kw):
        if kind=='Raven Channel' and column==field:
            assert kw.get('for_update') is True
            locks.append(key);return values.get(key)
        return native(kind,key,column,**kw)
    def set_value(kind,key,column,value,**kw):
        writes.append((kind,key,column,value))
        if kind=='Raven Channel':values[key]=value
    monkeypatch.setattr(f.db,'get_value',get_value);monkeypatch.setattr(f.db,'set_value',set_value)
    monkeypatch.setattr(module.events,'_authorized_request',lambda *args:NS())
    return NS(module=module,values=values,locks=locks,writes=writes)


def test_first_root_question_freezes_explicit_clear_on_new_thread(capture):
    source=NS(name='root-a',channel_id='parent-a')
    capture.module.capture_source_preference(source=source,owner=A,channel='thread-a',question='native')
    frozen=getattr(source,capture.module.LIBRARY_SELECTION_MESSAGE_FIELD)
    assert json.loads(frozen)=={'courses':[]}
    assert json.loads(capture.values['thread-a'])=={'courses':[]}
    assert capture.locks==['parent-a','thread-a']
    assert [row[:2] for row in capture.writes]==[('Raven Channel','thread-a'),('Raven Message','root-a')]


def test_edit_does_not_replace_saved_source_snapshot(capture):
    source=NS(name='root-a',channel_id='parent-a')
    setattr(source,capture.module.LIBRARY_SELECTION_MESSAGE_FIELD,'existing immutable snapshot')
    capture.module.capture_source_preference(source=source,owner=A,channel='thread-a',question='edited native')
    assert capture.locks==[] and capture.writes==[]


def test_revoked_current_thread_denies_before_preference_lookup(capture,monkeypatch):
    monkeypatch.setattr(capture.module.events,'_has_current_channel_access',lambda *a:False)
    with pytest.raises(PermissionError):
        capture.module.capture_source_preference(source=NS(name='root-a',channel_id='parent-a'),owner=A,channel='thread-a',question='native')
    assert capture.locks==[] and capture.writes==[]
