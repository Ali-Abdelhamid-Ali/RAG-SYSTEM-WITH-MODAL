"""Native-shape portable doubles, not live Frappe/Socket/index acceptance."""
import importlib
from contextvars import copy_context
from types import SimpleNamespace

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401

ASSISTANT='ec94dc8b-02a3-48b1-a844-753b6484c660'
BOT='7be6cdd8-62fb-4841-9001-b6856919997b'
OWNER='student-a@example.invalid'


def setup_native_shape(site,monkeypatch,state='pending'):
    lifecycle=importlib.import_module('raven_chat_bridge.personal_lifecycle')
    binding=SimpleNamespace(name=ASSISTANT,assistant_id=ASSISTANT,native_owner=OWNER,
        bot_id=BOT,bot_raven_user=BOT,state=state,ownership_version=1,site='university.invalid')
    bot=SimpleNamespace(name=BOT,bot_name=BOT,is_ai_bot=0,bot_functions=[],student_user=None,
                        openai_assistant_id=None,openai_vector_store_id=None)
    monkeypatch.setattr(lifecycle.ownership,'session_owner',lambda **kw:(OWNER,'student-raven'))
    def get_doc(doctype,name,**kwargs):
        if doctype==lifecycle.ownership.OWNERSHIP and name==ASSISTANT:return binding
        if doctype=='Raven Bot' and name==BOT:return bot
        raise AssertionError('Unexpected native document request')
    monkeypatch.setattr(site.f,'get_doc',get_doc)
    return lifecycle,binding,bot


def native_user(lifecycle,display=BOT,new=True,**changes):
    class Base:
        def has_permission(self,permtype='read',*,debug=False,user=None):return False
    class Doc(lifecycle.PersonalRavenUserMixin,Base):
        def is_new(self):return self._new
        def as_dict(self):return {k:v for k,v in vars(self).items() if k!='_new'}
    doc=Doc()
    # Projection from pinned Raven User JSON defaults plus Select first-option
    # behavior in Frappe create_new.get_static_default_value; explicit Bot fields
    # overwrite the generic type='User' default before native save.
    values={'doctype':'Raven User','name':None if new else BOT,'owner':OWNER,'modified_by':OWNER,
        'docstatus':0,'idx':0,'type':'Bot','bot':BOT,'user':None,'enabled':1,
        'full_name':display,'first_name':display,'availability_status':'','chat_style':'Simple',
        'filter_recent_activity':1,'filter_joined_channels':0,'time_format':'12-hour',
        'sort_channels_by':'Alphabetical Order','link_previews':'Preview Card','hide_read_receipts':0,
        'quiet_hours_nudge':'No Nudge','channel_groups':[],'pinned_channels':[],
        'pinned_workspaces':[],'user_image':None,'_new':new}
    values.update(changes)
    for key,value in values.items():setattr(doc,key,value)
    return doc


def test_all_native_default_projection_is_accepted_only_inside_exact_scope(site,monkeypatch):
    lifecycle,binding,_=setup_native_shape(site,monkeypatch)
    doc=native_user(lifecycle)
    assert doc.has_permission('create') is False
    with lifecycle._issued(binding,'create',BOT):
        assert doc.has_permission('create') is True
        assert doc.has_permission('read') is False
    assert doc.has_permission('create') is False


def test_copied_context_is_revoked_even_when_native_body_raises(site,monkeypatch):
    lifecycle,binding,_=setup_native_shape(site,monkeypatch)
    doc=native_user(lifecycle);copied=None
    with pytest.raises(RuntimeError):
        with lifecycle._issued(binding,'create',BOT):
            copied=copy_context()
            assert copied.run(doc.has_permission,'create') is True
            raise RuntimeError('native failure')
    assert lifecycle._CAPABILITY.get() is None
    with pytest.raises(site.f.PermissionError):copied.run(doc.has_permission,'create')


@pytest.mark.parametrize('field,value',[('is_ai_bot',1),('student_user','foreign'),
    ('bot_name','Shared Name Assistant'),('openai_assistant_id','cloud'),('bot_functions',['tool'])])
def test_foreign_or_native_ai_bot_shape_cannot_gain_nested_permission(site,monkeypatch,field,value):
    lifecycle,binding,bot=setup_native_shape(site,monkeypatch)
    setattr(bot,field,value)
    with lifecycle._issued(binding,'create',BOT):
        with pytest.raises(site.f.PermissionError):native_user(lifecycle).has_permission('create')


def test_owner_change_and_unrelated_user_never_gain_capability(site,monkeypatch):
    lifecycle,binding,_=setup_native_shape(site,monkeypatch)
    with lifecycle._issued(binding,'create',BOT):
        assert native_user(lifecycle,doctype='User').has_permission('create') is False
        binding.native_owner='foreign'
        with pytest.raises(site.f.PermissionError):native_user(lifecycle).has_permission('create')


def test_active_display_sync_cannot_change_profile_preferences(site,monkeypatch):
    lifecycle,binding,_=setup_native_shape(site,monkeypatch,state='active')
    doc=native_user(lifecycle,display='Student Assistant',new=False)
    baseline=doc.as_dict();baseline['full_name']='Old Assistant';baseline['first_name']='Old Assistant'
    with lifecycle._issued(binding,'display-sync','Student Assistant',baseline):
        assert doc.has_permission('write') is True
        doc.chat_style='Left-Right'
        with pytest.raises(site.f.PermissionError):doc.has_permission('write')


def test_same_student_display_does_not_become_unique_native_bot_label(site,monkeypatch):
    lifecycle,_,_=setup_native_shape(site,monkeypatch)
    from contextlib import contextmanager
    native_names=[];displays=[];scopes=[]
    @contextmanager
    def scope(binding,operation,display,baseline=None):
        assert operation=='create' and display==binding.bot_id and baseline is None
        lifecycle.ownership.identifier(binding.bot_id)
        assert lifecycle._CAPABILITY.get() is None
        cap=SimpleNamespace(lease=lifecycle._Lease())
        token=lifecycle._CAPABILITY.set(cap)
        scopes.append((binding.bot_id,operation,display))
        try:yield
        finally:
            cap.lease.active=False
            lifecycle._CAPABILITY.reset(token)
    class Bot:
        is_ai_bot=0;bot_functions=[]
        def __init__(self,payload):self.payload=payload
        def insert(self,**kwargs):
            assert kwargs['ignore_permissions'] is True
            assert self.payload['bot_name']==kwargs['set_name']
            self.name=kwargs['set_name'];self.raven_user=self.name;native_names.append(self.name)
        def reload(self):pass
    monkeypatch.setattr(lifecycle,'_issued',scope)
    monkeypatch.setattr(site.f,'get_doc',lambda payload:Bot(payload))
    monkeypatch.setattr(lifecycle,'_write_display',lambda binding,display,operation:displays.append((binding.bot_id,display,operation)))
    for bot_id in [BOT,'a277b7d0-e6e8-4612-9383-6c038a6057e1']:
        binding=SimpleNamespace(name=ASSISTANT,bot_id=bot_id,bot_raven_user=bot_id,parent_channel_id=None)
        lifecycle.create_reserved_bot(binding,'Same Name Assistant')
    assert lifecycle._CAPABILITY.get() is None
    assert len(set(native_names))==2
    assert [x[1] for x in displays]==['Same Name Assistant','Same Name Assistant']
    assert all(x[2]=='provision-display' for x in displays)
    assert all(operation=='create' and bot_id==display for bot_id,operation,display in scopes)


def test_reserved_bot_orphan_share_refuses_before_native_insert(site,monkeypatch):
    lifecycle,binding,_=setup_native_shape(site,monkeypatch)
    def shares(kind,**kwargs):
        assert kind=='DocShare' and kwargs['for_update'] is True and kwargs['cache'] is False
        return [{'name':'orphan'}]
    monkeypatch.setattr(site.f.db,'get_values',shares)
    monkeypatch.setattr(site.f,'get_doc',lambda *args,**kwargs:pytest.fail('native insert must not start'))
    with pytest.raises(site.f.PermissionError):lifecycle.create_reserved_bot(binding,'Same Name Assistant')
