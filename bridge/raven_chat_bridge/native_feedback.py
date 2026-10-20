"""Durable latest native thumb intent. No network in reaction transactions."""
from datetime import datetime,timedelta
from uuid import UUID
import frappe
from . import events

PREFIX='rag_feedback_'
PAYLOAD_FIELDS=('reason_code','detail','suggested_answer')
FIELDS=('desired','revision','ack_revision','attempts','next_attempt_at','failure_code',*PAYLOAD_FIELDS)
TEXT_FIELDS=('desired','next_attempt_at','failure_code',*PAYLOAD_FIELDS)
FIELDNAMES=tuple(PREFIX+name for name in FIELDS)
REACTION_CAP=64
RECONCILE_CAP=20
MAX_ATTEMPTS=5
FAILURES={'transport','invalid_ack','acl_denied','configuration'}

def integer(value):
    if type(value)is not int or not 0<=value<=2147483647:raise frappe.ValidationError('native feedback counter invalid')
    return value

def desired_from_rows(rows,previous):
    if len(rows)>REACTION_CAP:raise frappe.ValidationError('native feedback reactions overflow')
    thumbs=[r for r in rows if not r.get('is_custom')and r.get('reaction')in ('👍','👎')]
    if not thumbs:return 'cleared'if previous in ('like','dislike','cleared')else''
    selected=max(thumbs,key=lambda r:(r['creation'],r['name']))
    return 'like'if selected['reaction']=='👍'else'dislike'

def guard_fields(doc,method=None):
    """All client save/REST/client.set_value paths run this; no request flag bypass."""
    if getattr(doc,'is_new',lambda:False)():
        if any(getattr(doc,PREFIX+name,None)not in ((None,'')if name in TEXT_FIELDS else(None,0))for name in FIELDS):
            raise frappe.PermissionError('native feedback state is server managed')
        return
    previous=doc.get_doc_before_save()
    if previous is None:raise frappe.PermissionError('native feedback previous state unavailable')
    if any(getattr(doc,name,None)!=getattr(previous,name,None)for name in FIELDNAMES):raise frappe.PermissionError('native feedback state is server managed')

def _managed_reply(message_id):
    if not message_id:return False
    meta=frappe.db.get_value('Raven Message',message_id,['name','channel_id','bot','is_bot_message','message_batch_id'],as_dict=True,cache=False)
    return bool(meta and meta.get('is_bot_message')and events._managed_bot_for_channel(meta.get('channel_id'))is not None)

def guard_reaction_update(doc,method=None):
    """Native toggle uses insert/delete. Existing rating identity is immutable."""
    if doc.is_new():return
    previous=doc.get_doc_before_save()
    if previous is None:raise frappe.PermissionError('native reaction previous state unavailable')
    def thumb(value):return not value.get('is_custom')and value.get('reaction')in('👍','👎')
    if not(thumb(previous)or thumb(doc)):return
    fields=('reaction','is_custom','message','owner','creation','name','channel_id')
    if not any(previous.get(key)!=doc.get(key)for key in fields):return
    if _managed_reply(previous.get('message'))or _managed_reply(doc.get('message')):
        raise frappe.PermissionError('native managed reply reaction identity is immutable')

def guard_reaction_rename(doc,method=None,old=None,new=None,merge=False):
    if not doc.get('is_custom')and doc.get('reaction')in('👍','👎')and _managed_reply(doc.get('message')):
        raise frappe.PermissionError('native managed reply thumb name is immutable')

def _authorize(reply,owner=None):
    # Metadata only until private parent/thread and bot ownership are established.
    if not reply.get('is_bot_message')or reply.get('message_batch_id')!=reply.get('name'):raise frappe.PermissionError('native feedback reply unavailable')
    try:UUID(reply['name'])
    except (TypeError,ValueError):raise frappe.PermissionError('native feedback reply unavailable')from None
    channel_id=reply['channel_id'];bot=events._managed_bot_for_channel(channel_id)
    derived=getattr(bot,'student_user',None)
    if not derived or owner is not None and derived!=owner:raise frappe.PermissionError('native feedback owner unavailable')
    pair=events._student_and_bot(derived)
    if pair is None or pair[1].name!=bot.name or reply.get('bot')!=bot.raven_user:raise frappe.PermissionError('native feedback bot unavailable')
    if not events._has_current_channel_access(derived,pair[0],channel_id):raise frappe.PermissionError('native feedback channel unavailable')
    channel=frappe.get_doc('Raven Channel',channel_id)
    if getattr(channel,'is_thread',False):
        if events._authorized_thread_bot(derived,channel_id)is None:raise frappe.PermissionError('native feedback thread unavailable')
    elif not events._is_owned_parent_dm(channel,pair[0],bot):raise frappe.PermissionError('native feedback parent unavailable')
    return derived

def _locked(message_id):
    return frappe.db.get_value('Raven Message',message_id,['name','channel_id','bot','is_bot_message','message_batch_id',*FIELDNAMES],as_dict=True,for_update=True,cache=False)

def _write(message_id,values):
    if not values or not set(values)<=set(FIELDNAMES):raise frappe.ValidationError('native feedback internal field invalid')
    # Private Python helper, never whitelisted; bypasses client doc.save only internally.
    frappe.db.set_value('Raven Message',message_id,values,update_modified=False)

def _payload(reply):
    # SQL text fields can materialize an unset value as NULL or empty text.
    return {name:reply.get(PREFIX+name)or None for name in PAYLOAD_FIELDS}

def _enqueue(message_id):
    # Acceleration only; durable state survives queue/restart/connection failure.
    try:frappe.enqueue('raven_chat_bridge.native_feedback.deliver_one',message_id=message_id,enqueue_after_commit=True,queue='short',timeout=45)
    except Exception:pass

def _store_intent(reply,desired,payload):
    if desired==(reply.get(PREFIX+'desired')or'') and payload==_payload(reply):
        return {'status':'updated'if integer(reply.get(PREFIX+'ack_revision')or 0)>=integer(reply.get(PREFIX+'revision')or 0)else'queued'}
    revision=integer(reply.get(PREFIX+'revision')or 0)+1;integer(revision)
    values={PREFIX+'desired':desired,PREFIX+'revision':revision,PREFIX+'attempts':0,PREFIX+'next_attempt_at':frappe.utils.now_datetime(),PREFIX+'failure_code':None}
    values.update({PREFIX+name:value for name,value in payload.items()})
    _write(reply['name'],values)
    _enqueue(reply['name'])
    return {'status':'queued'}

def set_intent(message_id,*,owner,channel_id,payload):
    """Internal entry for validated button/form intent; never accepts a revision."""
    if not events._feature_enabled():raise frappe.PermissionError('native feedback unavailable')
    reply=_locked(message_id)
    if not reply or reply.get('channel_id')!=channel_id:raise frappe.PermissionError('native feedback reply unavailable')
    _authorize(reply,owner)
    return _store_intent(reply,payload['feedback']or'cleared',{name:payload[name]or None for name in PAYLOAD_FIELDS})

def reaction_changed(doc,method=None):
    if doc.get('is_custom')or doc.get('reaction')not in ('👍','👎'):return
    owner=frappe.session.user
    if doc.get('owner')!=owner:raise frappe.PermissionError('native feedback reaction owner unavailable')
    recompute(doc.get('message'),owner)

def reaction_doc_deleted(doc,method=None):
    if not doc.get('is_custom')and doc.get('reaction')in('👍','👎'):recompute(doc.get('message'),frappe.session.user)

def reaction_deleted(message_id):
    recompute(message_id,frappe.session.user)

def recompute(message_id,owner):
    if not events._feature_enabled():return
    # Ordinary messages are left native; no content, intent or egress for them.
    meta=frappe.db.get_value('Raven Message',message_id,['name','channel_id','bot','is_bot_message','message_batch_id'],as_dict=True,cache=False)
    if not meta or not meta.get('is_bot_message')or events._managed_bot_for_channel(meta['channel_id'])is None:return
    reply=_locked(message_id)
    if not reply:raise frappe.PermissionError('native feedback reply unavailable')
    _authorize(reply,owner)
    # Row lock precedes recomputation; concurrent reaction transactions serialize here.
    rows=frappe.db.get_values('Raven Message Reaction',filters={'message':message_id,'owner':owner,'is_custom':0,'reaction':['in',['👍','👎']]},fieldname=['name','creation','reaction','is_custom'],order_by='creation asc,name asc',limit=REACTION_CAP+1,as_dict=True,for_update=True,cache=False)
    old=reply.get(PREFIX+'desired')or'';desired=desired_from_rows(rows,old)
    if desired==old:return
    _store_intent(reply,desired,_payload(reply))

def ack_valid(value,sent):
    if not isinstance(value,dict)or set(value)!={'status','native_source_revision','current_revision','native_source_status'}:return False
    current=value['current_revision'];status=value['native_source_status']
    return value['status']=='updated'and type(value['native_source_revision'])is int and value['native_source_revision']==sent and type(current)is int and sent<=current<=2147483647 and ((status in ('applied','duplicate')and current==sent)or(status=='stale'and current>sent))

def settlement(reply,snapshot,*,ack=None,failure=None,now=None):
    if any(reply.get(key)!=value for key,value in snapshot.get('binding',{}).items()):return None
    if 'payload'in snapshot and _payload(reply)!=snapshot['payload']:return None
    if snapshot.get('attempt')is not None and reply.get(PREFIX+'attempts')!=snapshot['attempt']:return None
    if reply.get(PREFIX+'revision')!=snapshot['revision']or reply.get(PREFIX+'desired')!=snapshot['desired']or integer(reply.get(PREFIX+'ack_revision')or 0)>=snapshot['revision']:return None
    if ack is not None:
        if not ack_valid(ack,snapshot['revision']):raise frappe.ValidationError('native feedback invalid ack')
        return {PREFIX+'ack_revision':snapshot['revision'],PREFIX+'attempts':0,PREFIX+'next_attempt_at':None,PREFIX+'failure_code':None}
    if failure not in FAILURES:raise frappe.ValidationError('native feedback failure enum invalid')
    attempts=integer(reply.get(PREFIX+'attempts')or 0)
    return {PREFIX+'attempts':attempts,PREFIX+'next_attempt_at':None if attempts>=MAX_ATTEMPTS else now+timedelta(seconds=min(3600,30*2**(attempts-1))),PREFIX+'failure_code':failure}

def reserve_attempt(reply,snapshot,now):
    attempts=integer(reply.get(PREFIX+'attempts')or 0)
    if attempts>=MAX_ATTEMPTS:return None
    attempts+=1
    snapshot['attempt']=attempts
    return {PREFIX+'attempts':attempts,PREFIX+'next_attempt_at':None if attempts==MAX_ATTEMPTS else now+timedelta(seconds=60),PREFIX+'failure_code':None}

def _delivery_wall_budget():
    """Fail closed unless this is the bounded native RQ delivery job."""
    import signal
    import threading
    from rq import get_current_job, timeouts as rq_timeouts
    import rq.worker as rq_worker
    from pathlib import Path
    from hashlib import sha256
    if sha256(Path(rq_timeouts.__file__).read_bytes()).hexdigest()!='aa606dd3c0bc5e991ec1681b354a0bce2d1c7cbc22e3fa34629be022aa1d29e4' or sha256(Path(rq_worker.__file__).read_bytes()).hexdigest()!='55d79437f45f8e78934f5842877919c02189027a8490ef0357a111d8b67c8fe6':
        raise frappe.ValidationError('native feedback worker source unsupported')
    if threading.current_thread()is not threading.main_thread():raise frappe.ValidationError('native feedback worker deadline unavailable')
    job=get_current_job()
    if job is None or type(job.timeout)is not int or job.timeout!=45 or job.func_name!='frappe.utils.background_jobs.execute_job' or job.kwargs.get('method')!='raven_chat_bridge.native_feedback.deliver_one':
        raise frappe.ValidationError('native feedback worker deadline unavailable')
    remaining,interval=signal.getitimer(signal.ITIMER_REAL)
    handler=signal.getsignal(signal.SIGALRM);penalty=getattr(handler,'__self__',None)
    if interval!=0 or not 0<remaining<=45 or type(penalty)is not rq_timeouts.UnixSignalDeathPenalty or getattr(handler,'__func__',None)is not rq_timeouts.UnixSignalDeathPenalty.handle_death_penalty or penalty._timeout!=45 or penalty._exception is not rq_timeouts.JobTimeoutException:
        raise frappe.ValidationError('native feedback worker deadline unavailable')
    return rq_timeouts.JobTimeoutException

def deliver_one(message_id):
    if not events._feature_enabled():return
    reply=_locked(message_id)
    if not reply:return
    snapshot={'revision':integer(reply.get(PREFIX+'revision')or 0),'desired':reply.get(PREFIX+'desired')or'','payload':_payload(reply),'binding':{key:reply.get(key)for key in ('name','channel_id','bot','message_batch_id')}}
    if snapshot['revision']<=integer(reply.get(PREFIX+'ack_revision')or 0)or snapshot['desired']not in ('like','dislike','cleared')or integer(reply.get(PREFIX+'attempts')or 0)>=MAX_ATTEMPTS:return
    due=reply.get(PREFIX+'next_attempt_at');now=frappe.utils.now_datetime()
    if due is None or due>now:return
    timeout_exception=_delivery_wall_budget()
    reservation=reserve_attempt(reply,snapshot,now)
    if reservation is None:return
    _write(message_id,reservation)
    reply.update(reservation)
    try:owner=_authorize(reply)
    except frappe.PermissionError:
        change=settlement(reply,snapshot,failure='acl_denied',now=now)
        if change:_write(message_id,change)
        frappe.db.commit();return
    channel=reply['channel_id']
    # Explicit worker-only commit releases native row lock BEFORE bounded HTTP.
    frappe.db.commit();ack=None;failure='transport'
    try:
        payload={'feedback':None if snapshot['desired']=='cleared'else snapshot['desired'],'native_source_revision':snapshot['revision']}
        payload.update({name:value for name,value in snapshot['payload'].items()if value is not None})
        ack=events._service_json('patch',f'/v1/chats/{events._canonical_chat_locator(channel)}/messages/{message_id}/feedback',payload,purpose=events.service_purpose('native-feedback'),user=owner,channel_id=channel,timeout=(3.05,15))
        if not ack_valid(ack,snapshot['revision']):ack=None;failure='invalid_ack'
    except timeout_exception:raise
    except Exception:ack=None
    current=_locked(message_id)
    if not current:return
    change=settlement(current,snapshot,ack=ack,failure=None if ack is not None else failure,now=frappe.utils.now_datetime())
    if change:_write(message_id,change)
    frappe.db.commit()

def due_rows(*,after=None,limit=RECONCILE_CAP):
    if type(limit)is not int or not 1<=limit<=RECONCILE_CAP:raise frappe.ValidationError('native feedback reconcile cap invalid')
    msg=frappe.qb.DocType('Raven Message');due=msg.rag_feedback_next_attempt_at
    query=frappe.qb.from_(msg).select(msg.name,due).where((msg.is_bot_message==1)&due.isnotnull()&(due<=frappe.utils.now_datetime()))
    if after is not None:query=query.where((due>after[0])|((due==after[0])&(msg.name>after[1])))
    return query.orderby(due).orderby(msg.name).limit(limit).run(as_dict=True)

def reconcile_due():
    if not events._feature_enabled():return
    # Composite (is_bot_message,next_attempt_at,name); NULL after ack/exhaustion.
    for row in due_rows():
        try:frappe.enqueue('raven_chat_bridge.native_feedback.deliver_one',message_id=row['name'],enqueue_after_commit=True,queue='short',timeout=45)
        except Exception:frappe.db.rollback()
