import ast,copy,importlib.util,json,sys,types
from datetime import datetime,timedelta
from pathlib import Path
from uuid import uuid4
import pytest
P=Path(__file__).resolve().parents[1];SOURCE=P;FIXTURES=Path(__file__).resolve().parent/'fixtures/native_feedback_sources';CLIENT=FIXTURES/'frappe_client.py'
@pytest.fixture
def native(monkeypatch):
    f=types.ModuleType('frappe');f.PermissionError=type('PermissionError',(Exception,),{});f.ValidationError=type('ValidationError',(Exception,),{});f.session=types.SimpleNamespace(user='studentA');now=datetime(2026,10,16,12)
    f.utils=types.SimpleNamespace(now_datetime=lambda:now)
    reply={'name':str(uuid4()),'channel_id':'threadA','is_bot_message':1,'bot':'bot-user','message_batch_id':None,'rag_feedback_desired':'','rag_feedback_revision':0,'rag_feedback_ack_revision':0,'rag_feedback_attempts':0,'rag_feedback_next_attempt_at':None,'rag_feedback_failure_code':None};reply['message_batch_id']=reply['name'];rows=[];calls=[];channel=types.SimpleNamespace(is_thread=True)
    class DB:
        def get_value(self,doctype,name,fields,**kwargs):
            calls.append(('lock'if kwargs.get('for_update')else'read',doctype));return copy.deepcopy(reply)
        def get_values(self,doctype,**kwargs):
            assert kwargs['for_update']is True and kwargs['cache']is False and kwargs['limit']==65
            assert kwargs['filters']['reaction']==['in',['👍','👎']] and kwargs['filters']['is_custom']==0
            calls.append(('reactions',kwargs));return copy.deepcopy(rows)
        def set_value(self,doctype,name,values,**kwargs):reply.update(values);calls.append(('write',dict(values)))
        def commit(self):calls.append(('commit',))
        def rollback(self):calls.append(('rollback',))
    f.db=DB();f.get_all=lambda *a,**kw:(calls.append(('reactions',kw))or copy.deepcopy(rows));f.get_doc=lambda *a:channel;f.enqueue=lambda *a,**kw:calls.append(('enqueue',kw))
    bot=types.SimpleNamespace(name='botA',raven_user='bot-user',student_user='studentA')
    e=types.ModuleType('raven_chat_bridge.events');e._feature_enabled=lambda:True;e._managed_bot_for_channel=lambda _:bot;e._student_and_bot=lambda owner:('ravenA',bot)if owner=='studentA'else None;e._has_current_channel_access=lambda *a:True;e._authorized_thread_bot=lambda *a:bot;e._is_owned_parent_dm=lambda *a:True;e._canonical_chat_locator=lambda _:'locator';e.service_purpose=lambda _: 'native-feedback'
    e._service_json=lambda *a,**kw:(_ for _ in ()).throw(AssertionError('no network expected'))
    monkeypatch.setitem(sys.modules,'frappe',f);monkeypatch.setitem(sys.modules,'raven_chat_bridge.events',e);package=types.ModuleType('raven_chat_bridge');package.__path__=[str(SOURCE/'raven_chat_bridge')];package.events=e;monkeypatch.setitem(sys.modules,'raven_chat_bridge',package)
    file=P/'raven_chat_bridge/native_feedback.py';s=importlib.util.spec_from_file_location('raven_chat_bridge.native_feedback',file);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
    m._delivery_wall_budget=lambda:TimeoutError
    return m,f,e,reply,rows,calls,now

def test_latest_surviving_native_thumb_delete_reveals_older_then_clear(native):
    m,f,e,reply,rows,calls,now=native
    rows.extend([{'name':'a','creation':now,'reaction':'👍','is_custom':0},{'name':'b','creation':now,'reaction':'👎','is_custom':0}]);m.recompute(reply['name'],'studentA');assert reply['rag_feedback_desired']=='dislike'and reply['rag_feedback_revision']==1
    assert next(i for i,r in enumerate(calls)if r[0]=='lock')<next(i for i,r in enumerate(calls)if r[0]=='reactions')
    assert not any(c[0]=='commit'for c in calls)and calls[-1][1]['enqueue_after_commit']is True
    rows.pop();m.reaction_deleted(reply['name']);assert reply['rag_feedback_desired']=='like'and reply['rag_feedback_revision']==2
    rows.clear();m.reaction_deleted(reply['name']);assert reply['rag_feedback_desired']=='cleared'and reply['rag_feedback_revision']==3
    m.reaction_deleted(reply['name']);assert reply['rag_feedback_revision']==3

def test_button_and_reaction_share_server_revisions_and_preserve_rich_metadata(native):
    m,f,e,r,rows,calls,now=native
    payload={'feedback':'dislike','reason_code':'incorrect','detail':'تفصيل','suggested_answer':'corrected answer'}
    assert m.set_intent(r['name'],owner='studentA',channel_id='threadA',payload=payload)=={'status':'queued'}
    assert r['rag_feedback_revision']==1 and r['rag_feedback_detail']=='تفصيل'
    m.set_intent(r['name'],owner='studentA',channel_id='threadA',payload=payload)
    assert r['rag_feedback_revision']==1
    rows.append({'name':'thumb','creation':now,'reaction':'👍','is_custom':0})
    m.recompute(r['name'],'studentA')
    assert r['rag_feedback_revision']==2 and r['rag_feedback_desired']=='like'
    assert m._payload(r)=={name:payload[name]for name in m.PAYLOAD_FIELDS}
    m.set_intent(r['name'],owner='studentA',channel_id='threadA',payload=payload)
    assert r['rag_feedback_revision']==3 and r['rag_feedback_desired']=='dislike'
    assert not any(c[0]=='commit'for c in calls)

@pytest.mark.parametrize('channel,owner',[('foreign','studentA'),('threadA','studentB')])
def test_button_reauthorizes_exact_reply_owner_and_channel_before_write(native,channel,owner):
    m,f,e,r,rows,calls,now=native
    with pytest.raises(f.PermissionError):m.set_intent(r['name'],owner=owner,channel_id=channel,payload={'feedback':'like','reason_code':None,'detail':None,'suggested_answer':None})
    assert not any(c[0]in('write','enqueue','commit')for c in calls)

def test_rich_payload_is_snapshotted_across_transport_retry_and_clear(native):
    m,f,e,r,rows,calls,now=native
    payload={'feedback':'dislike','reason_code':'incorrect','detail':'detail','suggested_answer':'answer'}
    m.set_intent(r['name'],owner='studentA',channel_id='threadA',payload=payload)
    sent=[]
    def fail(*args,**kwargs):sent.append(args[2]);raise RuntimeError('transport down')
    e._service_json=fail;m.deliver_one(r['name'])
    assert sent==[{**payload,'native_source_revision':1}] and r['rag_feedback_attempts']==1
    f.utils.now_datetime=lambda:now+timedelta(seconds=31)
    def success(*args,**kwargs):
        sent.append(args[2]);return {'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'applied'}
    e._service_json=success;m.deliver_one(r['name'])
    assert sent[0]==sent[1] and r['rag_feedback_ack_revision']==1
    m.set_intent(r['name'],owner='studentA',channel_id='threadA',payload=dict.fromkeys(payload))
    assert r['rag_feedback_revision']==2 and r['rag_feedback_desired']=='cleared'
    assert m._payload(r)==dict.fromkeys(m.PAYLOAD_FIELDS)

def test_rich_payload_change_cannot_accept_stale_worker_settlement(native):
    m,f,e,r,rows,calls,now=native
    r.update(rag_feedback_revision=1,rag_feedback_desired='dislike',rag_feedback_detail='new')
    snap={'revision':1,'desired':'dislike','payload':{'reason_code':None,'detail':'old','suggested_answer':None}}
    assert m.settlement(r,snap,failure='transport',now=now)is None
    assert m.settlement(r,snap,ack={'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'duplicate'})is None

@pytest.mark.parametrize('field',['reason_code','detail','suggested_answer'])
def test_rich_metadata_is_server_guarded_on_insert_and_update(native,field):
    m,f,e,r,rows,calls,now=native
    doc=types.SimpleNamespace(is_new=lambda:True,**{m.PREFIX+field:'forged'})
    with pytest.raises(f.PermissionError):m.guard_fields(doc)
    doc.is_new=lambda:False;doc.get_doc_before_save=lambda:types.SimpleNamespace()
    with pytest.raises(f.PermissionError):m.guard_fields(doc)

def test_ordinary_custom_emoji_no_intent_no_enqueue(native):
    m,f,e,reply,rows,calls,now=native
    m.reaction_changed({'owner':'studentA','message':reply['name'],'reaction':'🎉','is_custom':0});m.reaction_changed({'owner':'studentA','message':reply['name'],'reaction':'👍','is_custom':1})
    assert calls==[]
    m.reaction_deleted(reply['name']);assert not any(c[0]=='write'for c in calls)

@pytest.mark.parametrize('case',['foreign','revoked_thread','doctor','forged_reply','bot'])
def test_current_acl_owner_and_managed_reply_deny_before_intent_or_egress(native,case):
    m,f,e,reply,rows,calls,now=native
    if case=='foreign':f.session.user='studentB'
    if case=='doctor':f.session.user='doctor'
    if case=='revoked_thread':e._has_current_channel_access=lambda *a:False
    if case=='forged_reply':reply['message_batch_id']='foreign'
    if case=='bot':reply['bot']='foreignbot'
    with pytest.raises(f.PermissionError):m.recompute(reply['name'],f.session.user)
    assert not any(c[0]in ('write','enqueue')for c in calls)

def test_late_ack_failure_cannot_change_new_revision_or_reopen_ack(native):
    m,f,e,r,rows,calls,now=native;snapshot={'revision':1,'desired':'like'};r.update(rag_feedback_revision=2,rag_feedback_desired='dislike')
    ack={'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'applied'}
    assert m.settlement(r,snapshot,ack=ack)is None and m.settlement(r,snapshot,failure='transport',now=now)is None
    snapshot={'revision':2,'desired':'dislike'};r['rag_feedback_ack_revision']=2
    assert m.settlement(r,snapshot,failure='transport',now=now)is None

def test_ack_requires_exact_echo_not_generic_200_and_exhaustion_retains_intent(native):
    m,f,e,r,rows,calls,now=native
    assert not m.ack_valid({'status':'updated'},1)
    assert not m.ack_valid({'status':'updated','native_source_revision':True,'current_revision':1,'native_source_status':'applied'},1)
    r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_attempts=5)
    update=m.settlement(r,{'revision':1,'desired':'like'},failure='transport',now=now)
    assert update['rag_feedback_attempts']==5 and update['rag_feedback_next_attempt_at']is None and 'rag_feedback_desired'not in update

def compiled_client_function(name,frappe):
    tree=ast.parse(CLIENT.read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name==name);node.decorator_list=[];ns={'frappe':frappe,'json':json,'_':lambda x:x,'Any':object};exec(compile(ast.Module(body=[node],type_ignores=[]),str(CLIENT),'exec'),ns);return ns[name]

def test_actual_pinned_client_set_value_and_save_trigger_no_request_flag_guard(native):
    m,f,e,r,rows,calls,now=native
    f.model=types.SimpleNamespace(default_fields=[],child_table_fields=[]);f.get_meta=lambda _:types.SimpleNamespace(istable=False)
    class Doc:
        def __init__(self):self.rag_feedback_revision=1;self.rag_feedback_desired='like';self.flags=types.SimpleNamespace(native_feedback_trusted=True)
        def update(self,values):self.__dict__.update(values)
        def is_new(self):return False
        def get_doc_before_save(self):return types.SimpleNamespace(rag_feedback_revision=1,rag_feedback_desired='like')
        def save(self):m.guard_fields(self)
        def as_dict(self):return self.__dict__
    f.get_doc=lambda *a:Doc()
    with pytest.raises(f.PermissionError):compiled_client_function('set_value',f)('Raven Message','reply','rag_feedback_revision',99)
    f.get_doc=lambda *a:(lambda d:(d.update({'rag_feedback_desired':'dislike'})or d))(Doc())
    with pytest.raises(f.PermissionError):compiled_client_function('save',f)({'doctype':'Raven Message'})

def test_native_raw_delete_and_controller_paths_pin_hook_transaction_source():
    root=FIXTURES
    react=(root/'raven_reactions.py').read_text();controller=(root/'raven_message_reaction.py').read_text()
    assert react.index('frappe.db.delete(')<react.index('frappe.get_hooks("raven_message_reaction_after_delete")')
    assert 'def after_insert(self)'in controller and 'calculate_message_reaction(self.message'in controller
    hooks=(P/'raven_chat_bridge/hooks.py').read_text();assert 'native_feedback.reaction_changed'in hooks and 'native_feedback.reaction_deleted'in hooks

def test_actual_native_react_insert_and_raw_delete_recompute_same_transaction(native):
    m,f,e,r,rows,calls,now=native
    source=FIXTURES/'raven_reactions.py'
    tree=ast.parse(source.read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name=='react');node.decorator_list=[]
    Unique=type('UniqueValidationError',(Exception,),{});f.exceptions=types.SimpleNamespace(UniqueValidationError=Unique)
    f.has_permission=lambda *a,**kw:True;f.get_cached_value=lambda doctype,name,field:r['channel_id']if field=='channel_id'else'bot-user';f.publish_realtime=lambda *a,**kw:None
    f.get_hooks=lambda name:['native-delete'];f.get_attr=lambda name:m.reaction_deleted
    def get_doc(value,*args):
        if not isinstance(value,dict):return types.SimpleNamespace(is_thread=True)
        class Reaction:
            def insert(self,**kw):
                if any(row['reaction']==value['reaction']for row in rows):raise Unique()
                rows.append({**value,'name':str(uuid4()),'creation':now})
                m.reaction_changed(value)
        return Reaction()
    f.get_doc=get_doc
    def delete(doctype,filters):rows[:]=[row for row in rows if not all(row.get(k)==v for k,v in filters.items())]
    f.db.delete=delete;f.throw=lambda message,**kw:(_ for _ in ()).throw(f.ValidationError('native_react_failed'))
    scope={'frappe':f,'_':lambda value:value,'calculate_message_reaction':lambda *a:None}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec'),scope)
    assert scope['react'](r['name'],'👍')=='Ok'and r['rag_feedback_desired']=='like'
    assert scope['react'](r['name'],'👍')=='Ok'and r['rag_feedback_desired']=='cleared'and not rows
    assert not any(call[0]=='commit'for call in calls)

def test_drop_after_commit_acceleration_leaves_recoverable_due_intent(native):
    m,f,e,r,rows,calls,now=native;rows.append({'name':'thumb','creation':now,'reaction':'👍','is_custom':0})
    f.enqueue=lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('queue down'))
    m.recompute(r['name'],'studentA')
    assert r['rag_feedback_revision']==1 and r['rag_feedback_ack_revision']==0 and r['rag_feedback_next_attempt_at']==now
    m.due_rows=lambda **kw:[{'name':r['name'],'rag_feedback_next_attempt_at':now}]
    queued=[];f.enqueue=lambda *a,**kw:queued.append(kw);m.reconcile_due();assert queued==[{'message_id':r['name'],'enqueue_after_commit':True,'queue':'short','timeout':45}]

def test_worker_releases_native_lock_before_transport_and_settles_cas(native):
    m,f,e,r,rows,calls,now=native;r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_next_attempt_at=now)
    def send(*args,**kwargs):
        assert calls[-1]==('commit',)
        assert kwargs['purpose']=='native-feedback'and kwargs['timeout']==(3.05,15)
        assert args[2]=={'feedback':'like','native_source_revision':1}
        return {'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'applied'}
    e._service_json=send;m.deliver_one(r['name'])
    assert r['rag_feedback_ack_revision']==1 and r['rag_feedback_next_attempt_at']is None

def test_binding_change_rejects_late_ack_and_failure(native):
    m,f,e,r,rows,calls,now=native
    r.update(rag_feedback_revision=1,rag_feedback_desired='like')
    snapshot={'revision':1,'desired':'like','binding':{'channel_id':'different'}}
    assert m.settlement(r,snapshot,ack={'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'applied'})is None
    assert m.settlement(r,snapshot,failure='transport',now=now)is None

def test_client_insert_cannot_seed_feedback_state(native):
    m,f,e,r,rows,calls,now=native
    doc=types.SimpleNamespace(is_new=lambda:True,rag_feedback_revision=9)
    with pytest.raises(f.PermissionError):m.guard_fields(doc)
    doc.rag_feedback_revision=0;m.guard_fields(doc)

def test_current_read_deadlock_preserves_original_failure_without_retry(native):
    m,f,e,r,rows,calls,now=native
    class NativeDeadlock(Exception):pass
    failure=NativeDeadlock('not output')
    def fail(*args,**kwargs):raise failure
    f.db.get_values=fail
    with pytest.raises(NativeDeadlock)as raised:m.recompute(r['name'],'studentA')
    assert raised.value is failure
    assert not any(call[0]in ('commit','write','enqueue')for call in calls)

def test_uninstall_dry_run_returns_before_feedback_state_read():
    tree=ast.parse((P/'raven_chat_bridge/provisioning.py').read_text())
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name=='before_uninstall')
    node.decorator_list=[]
    f=types.SimpleNamespace(get_meta=lambda *a:(_ for _ in ()).throw(AssertionError('dryrun must not read')))
    scope={'frappe':f,'click':types.SimpleNamespace(get_current_context=lambda **kw:None)}
    exec(compile(ast.Module(body=[node],type_ignores=[]),'<candidate uninstall>','exec'),scope)
    scope['before_uninstall']()

@pytest.mark.parametrize('key,value',[('reaction','👎'),('reaction','🎉'),('message','other'),('owner','studentB'),('is_custom',1),('creation',datetime(2020,1,1)),('channel_id','foreign')])
def test_actual_client_update_cannot_change_managed_thumb_identity(native,key,value):
    m,f,e,r,rows,calls,now=native
    f.model=types.SimpleNamespace(default_fields=[],child_table_fields=[]);f.get_meta=lambda _:types.SimpleNamespace(istable=False)
    prior={'message':r['name'],'reaction':'👍','is_custom':0,'owner':'studentA','creation':now,'channel_id':'threadA','name':'reactionA'}
    class Reaction(dict):
        def is_new(self):return False
        def get_doc_before_save(self):return prior
        def save(self):m.guard_reaction_update(self)
        def as_dict(self):return dict(self)
    f.get_doc=lambda *a:Reaction(prior)
    with pytest.raises(f.PermissionError):compiled_client_function('set_value',f)('Raven Message Reaction','reactionA',key,value)
    def loaded(*args):
        doc=Reaction(prior);doc[key]=value;return doc
    f.get_doc=loaded
    with pytest.raises(f.PermissionError):compiled_client_function('save',f)({'doctype':'Raven Message Reaction'})

def test_reaction_guard_prevents_entering_thumb_or_managed_message_but_preserves_read_and_ordinary(native):
    m,f,e,r,rows,calls,now=native
    class Reaction(dict):
        def is_new(self):return False
        def get_doc_before_save(self):return self.prior
    ordinary=Reaction(message=r['name'],reaction='🎉',is_custom=0,owner='studentA');ordinary.prior=dict(ordinary)
    ordinary['reaction']='👍'
    with pytest.raises(f.PermissionError):m.guard_reaction_update(ordinary)
    incoming=Reaction(message=r['name'],reaction='👍',is_custom=0,owner='studentA');incoming.prior={**incoming,'message':'ordinary-message'}
    with pytest.raises(f.PermissionError):m.guard_reaction_update(incoming)
    incoming.prior=dict(incoming);incoming['is_read']=1;m.guard_reaction_update(incoming)
    ordinary['reaction']='🎈';m.guard_reaction_update(ordinary)

def test_two_workers_reserve_once_before_http_and_count_single_attempt(native):
    m,f,e,r,rows,calls,now=native;r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_next_attempt_at=now)
    sent=[]
    def send(*args,**kwargs):
        sent.append(1)
        assert r['rag_feedback_attempts']==1 and r['rag_feedback_next_attempt_at']==now+timedelta(seconds=60)
        m.deliver_one(r['name'])
        return {'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'applied'}
    e._service_json=send;m.deliver_one(r['name'])
    assert sent==[1] and r['rag_feedback_ack_revision']==1 and r['rag_feedback_attempts']==0

def test_crash_reservation_recovers_after_lease_and_fifth_stays_exhausted(native):
    m,f,e,r,rows,calls,now=native;r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_next_attempt_at=now)
    class Crash(BaseException):pass
    e._service_json=lambda *a,**kw:(_ for _ in ()).throw(Crash())
    for attempt in range(1,6):
        f.utils.now_datetime=lambda:now+timedelta(seconds=61*(attempt-1))
        with pytest.raises(Crash):m.deliver_one(r['name'])
        assert r['rag_feedback_attempts']==attempt
    assert r['rag_feedback_next_attempt_at']is None and r['rag_feedback_revision']==1 and r['rag_feedback_ack_revision']==0
    m.deliver_one(r['name']);assert r['rag_feedback_attempts']==5

def test_late_settlement_from_previous_reservation_cannot_change_retry_state(native):
    m,f,e,r,rows,calls,now=native;r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_attempts=2)
    snap={'revision':1,'desired':'like','attempt':1}
    assert m.settlement(r,snap,failure='transport',now=now)is None
    assert m.settlement(r,snap,ack={'status':'updated','native_source_revision':1,'current_revision':1,'native_source_status':'duplicate'})is None

def test_rq_deadline_exception_is_not_swallowed_as_transport_retry(native):
    m,f,e,r,rows,calls,now=native;r.update(rag_feedback_revision=1,rag_feedback_desired='like',rag_feedback_next_attempt_at=now)
    failure=TimeoutError('hidden')
    e._service_json=lambda *a,**kw:(_ for _ in ()).throw(failure)
    with pytest.raises(TimeoutError)as got:m.deliver_one(r['name'])
    assert got.value is failure and r['rag_feedback_attempts']==1 and r['rag_feedback_next_attempt_at']==now+timedelta(seconds=60)

@pytest.mark.parametrize('case',['valid','no_job','wrong_wrapper','wrong_method','wrong_timeout','expired','too_long','repeat_timer','wrong_handler','wrong_source'])
def test_real_deadline_guard_rejects_unbounded_or_foreign_context(native,monkeypatch,case):
    m,f,e,r,rows,calls,now=native
    # Exercise actual candidate function, not the fixture's transport stub.
    tree=ast.parse((P/'raven_chat_bridge/native_feedback.py').read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name=='_delivery_wall_budget');scope={'frappe':f};exec(compile(ast.Module(body=[node],type_ignores=[]),'<deadline>','exec'),scope)
    rq=types.ModuleType('rq');rq.__path__=[];timeouts=types.ModuleType('rq.timeouts');worker=types.ModuleType('rq.worker')
    public=FIXTURES/'rq'
    timeouts.__file__=str(public/'timeouts.py');worker.__file__=str(public/'worker.py')
    class JobTimeoutException(Exception):pass
    class UnixSignalDeathPenalty:
        _timeout=45;_exception=JobTimeoutException
        def handle_death_penalty(self,*args):raise self._exception()
    timeouts.UnixSignalDeathPenalty=UnixSignalDeathPenalty;timeouts.JobTimeoutException=JobTimeoutException
    job=types.SimpleNamespace(timeout=45,func_name='frappe.utils.background_jobs.execute_job',kwargs={'method':'raven_chat_bridge.native_feedback.deliver_one'})
    if case=='no_job':job=None
    if case=='wrong_wrapper':job.func_name='foreign'
    if case=='wrong_method':job.kwargs['method']='foreign'
    if case=='wrong_timeout':job.timeout=300
    if case=='wrong_source':worker.__file__=str(CLIENT)
    rq.get_current_job=lambda:job;rq.timeouts=timeouts;rq.worker=worker
    for name,value in [('rq',rq),('rq.timeouts',timeouts),('rq.worker',worker)]:monkeypatch.setitem(sys.modules,name,value)
    import signal
    timer=(30.0,0.0)
    if case=='expired':timer=(0.0,0.0)
    if case=='too_long':timer=(300.0,0.0)
    if case=='repeat_timer':timer=(30.0,5.0)
    monkeypatch.setattr(signal,'getitimer',lambda _:timer)
    monkeypatch.setattr(signal,'getsignal',lambda _: (lambda *a:None)if case=='wrong_handler'else UnixSignalDeathPenalty().handle_death_penalty)
    if case=='valid':assert scope['_delivery_wall_budget']()is JobTimeoutException
    else:
        with pytest.raises(f.ValidationError):scope['_delivery_wall_budget']()

@pytest.mark.parametrize('reaction,custom,denied',[('👍',0,True),('👎',0,True),('🎉',0,False),('👍',1,False)])
def test_actual_native_rename_dispatch_preserves_thumb_tie_order(native,reaction,custom,denied):
    m,f,e,r,rows,calls,now=native
    source=FIXTURES/'frappe_rename_doc.py'
    tree=ast.parse(source.read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name=='rename_doc');node.decorator_list=[]
    class ReachedNativeValidation(Exception):pass
    invoked=[]
    class Reaction(dict):
        def run_method(self,event,*args):
            invoked.append((event,args));return m.guard_reaction_rename(self,event,*args)
    doc=Reaction(message=r['name'],reaction=reaction,is_custom=custom);doc.name='a';doc.doctype='Raven Message Reaction'
    f.get_meta=lambda _:types.SimpleNamespace(naming_rule='Random');f.get_doc=lambda *a:doc
    scope={'frappe':f,'Document':object,'sbool':bool,'validate_rename':lambda **kw:(_ for _ in ()).throw(ReachedNativeValidation())}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec'),scope)
    with pytest.raises(f.PermissionError if denied else ReachedNativeValidation):scope['rename_doc']('Raven Message Reaction','a','z')
    assert invoked==[('before_rename',('a','z',False))]
    assert not any(call[0]in('write','commit','enqueue')for call in calls)
