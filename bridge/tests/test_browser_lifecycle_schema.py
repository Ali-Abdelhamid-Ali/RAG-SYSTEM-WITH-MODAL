"""Lifecycle mode policy only; fake Frappe is not native schema acceptance."""
import importlib,sys,types
import pytest
@pytest.fixture
def lifecycle(monkeypatch):
 for name in tuple(sys.modules):
  if name=='raven_chat_bridge'or name.startswith('raven_chat_bridge.'):monkeypatch.delitem(sys.modules,name,raising=False)
 f=types.ModuleType('frappe');f.conf={};f.ValidationError=ValueError;f.whitelist=lambda **kw:lambda fn:fn
 monkeypatch.setitem(sys.modules,'frappe',f)
 module=importlib.import_module('raven_chat_bridge.provisioning');calls=[]
 # This fixture tests mode selection only, with no native apps/DB installed.
 # Actual guard and read-only schema preflight have independent negative tests.
 compatibility=importlib.import_module('raven_chat_bridge.lms_compatibility')
 monkeypatch.setattr(compatibility,'assert_native_compatibility',lambda **kw:None)
 monkeypatch.setattr(module,'_preflight_owned_fields',lambda **kw:None)
 monkeypatch.setattr(module,'_test_actual_selection',module.ensure_library_selection_custom_fields,raising=False)
 monkeypatch.setattr(module,'_test_actual_feedback',module.ensure_native_feedback_custom_fields,raising=False)
 for name in ('ensure_student_bot_custom_field','ensure_message_handoff_custom_fields','ensure_native_feedback_custom_fields','ensure_library_selection_custom_fields','ensure_bridge_message_actions','remove_bridge_message_actions'):
  monkeypatch.setattr(module,name,lambda name=name:calls.append(name))
 return module,f,calls
@pytest.mark.parametrize('config', [{},{'raven_chat_bridge_dispatch_mode':'server'},{'raven_chat_bridge_browser_auth_enabled':True}])
def test_default_server_preserves_core_and_removes_only_bridge_actions(lifecycle,config):
 m,f,calls=lifecycle;f.conf.update(config);m.provision_lifecycle_schema()
 assert calls==['ensure_student_bot_custom_field','ensure_message_handoff_custom_fields','ensure_native_feedback_custom_fields','remove_bridge_message_actions']
def test_browser_auth_true_patch_false_adds_selection_without_actions(lifecycle):
 m,f,calls=lifecycle;f.conf.update(raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True,raven_chat_bridge_patch_features=False)
 m.provision_lifecycle_schema()
 assert calls==['ensure_student_bot_custom_field','ensure_message_handoff_custom_fields','ensure_native_feedback_custom_fields','ensure_library_selection_custom_fields','remove_bridge_message_actions']
@pytest.mark.parametrize('mode',['server','browser'])
def test_patch_mode_behavior_unchanged(lifecycle,mode):
 m,f,calls=lifecycle;f.conf.update(raven_chat_bridge_dispatch_mode=mode,raven_chat_bridge_browser_auth_enabled=True,raven_chat_bridge_patch_features=True)
 m.provision_lifecycle_schema()
 assert calls==['ensure_student_bot_custom_field','ensure_message_handoff_custom_fields','ensure_native_feedback_custom_fields','ensure_library_selection_custom_fields','ensure_bridge_message_actions']
@pytest.mark.parametrize('config',[{'raven_chat_bridge_dispatch_mode':'invalid'},{'raven_chat_bridge_dispatch_mode':True},{'raven_chat_bridge_dispatch_mode':'browser'},{'raven_chat_bridge_dispatch_mode':'browser','raven_chat_bridge_browser_auth_enabled':'true'}])
def test_invalid_browser_configuration_fails_before_any_mutation(lifecycle,config):
 m,f,calls=lifecycle;f.conf.update(config)
 with pytest.raises(ValueError):m.provision_lifecycle_schema()
 assert calls==[]


def test_actual_selection_field_creator_is_additive_idempotent_and_strict(lifecycle):
 m,f,_=lifecycle;rows={};inserted=[]
 f.db=types.SimpleNamespace(get_value=lambda doctype,filters,fields,**kwargs:rows.get((filters['dt'],filters['fieldname'])))
 class Doc:
  def __init__(self,values):self.values=values
  def insert(self,**kwargs):
   assert kwargs=={'ignore_permissions':True}
   v=self.values;rows[(v['dt'],v['fieldname'])]=v;inserted.append(v)
 f.get_doc=lambda values:Doc(values);f.DuplicateEntryError=KeyError
 m._test_actual_selection();m._test_actual_selection()
 assert len(inserted)==len(m._LIBRARY_SELECTION_FIELDS)==5
 assert all(v['hidden']and v['read_only']for v in inserted)
 inserted[0]['fieldtype']='Unexpected'
 with pytest.raises(ValueError):m._test_actual_selection()
 assert len(inserted)==5


def test_actual_feedback_fields_are_additive_strict_and_indexed(lifecycle):
 m,f,_=lifecycle;rows={};inserted=[];indexes=[]
 f.db=types.SimpleNamespace(get_value=lambda dt,filters,fields,**kw:rows.get(filters['fieldname']),add_index=lambda *args:indexes.append(args))
 class Doc:
  def __init__(self,value):self.value=value
  def insert(self,**kwargs):
   assert kwargs=={'ignore_permissions':True}
   rows[self.value['fieldname']]=dict(self.value);inserted.append(self.value)
 f.get_doc=lambda values:Doc(values)
 m._test_actual_feedback();m._test_actual_feedback()
 assert [(v['fieldname'],v['fieldtype'])for v in inserted]==[
  ('rag_feedback_desired','Select'),('rag_feedback_revision','Int'),('rag_feedback_ack_revision','Int'),
  ('rag_feedback_attempts','Int'),('rag_feedback_next_attempt_at','Datetime'),('rag_feedback_failure_code','Data'),
  ('rag_feedback_reason_code','Data'),('rag_feedback_detail','Long Text'),('rag_feedback_suggested_answer','Long Text')]
 assert all(v['dt']=='Raven Message'and v['hidden']==v['read_only']==v['no_copy']==1 for v in inserted)
 assert [v['default']for v in inserted if v['fieldtype']=='Int']==['0']*3
 assert indexes==[('Raven Message',['is_bot_message','rag_feedback_next_attempt_at','name'],'rag_native_feedback_due')]*2
 rows['rag_feedback_revision']['fieldtype']='Data'
 with pytest.raises(ValueError):m._test_actual_feedback()
 assert len(inserted)==9
