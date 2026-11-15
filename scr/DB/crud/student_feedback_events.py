"""Conversation-owned immutable intents. Caller owns transactions; no network."""
from datetime import timedelta
from uuid import UUID,uuid5
from sqlalchemy import select,func,or_,exists
from sqlalchemy.orm import aliased
from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event,StudentFeedbackGate as Gate
from scr.DB.models.base import utc_now,normalize_utc

NAMESPACE=UUID('8c6c88c8-77bf-4a9f-a967-b822a6945c52')
QUEUE_CAP=2048
MAX_ATTEMPTS=12

class FeedbackDeliveryConflict(ValueError):pass
class FeedbackQueueFull(ValueError):pass


def enqueue_feedback(session,*,binding,rating):
    """The injected verifier holds the job row lock, serializing revisions."""
    if rating not in ('like','dislike',None):raise FeedbackDeliveryConflict('feedback_rating_invalid')
    job_id=getattr(binding,'job_id',None);accepted=getattr(binding,'accepted_at',None)
    if not isinstance(job_id,UUID)or accepted is None:raise FeedbackDeliveryConflict('feedback_job_binding_missing')
    # Lock order: verified job (caller) -> singleton gate -> event rows -> activity.
    gate=session.scalar(select(Gate).where(Gate.id==1).with_for_update())
    if gate is None:raise FeedbackDeliveryConflict('feedback_gate_missing')
    latest=session.scalar(select(Event).where(Event.job_id==job_id).order_by(Event.revision.desc()).limit(1).with_for_update())
    state='cleared'if rating is None else'set'
    if latest is not None and(latest.event_state,latest.rating)==(state,rating):return latest
    if latest is None and rating is None:return None
    pending=session.scalars(select(Event.id).where(Event.status!='delivered').limit(QUEUE_CAP).with_for_update()).all()
    if len(pending)>=QUEUE_CAP:raise FeedbackQueueFull('feedback_delivery_queue_full')
    revision=latest.revision+1 if latest else 1
    row=Event(id=str(uuid5(NAMESPACE,f'{job_id}:{revision}')),job_id=job_id,revision=revision,rating=rating,event_state=state,
        supersedes=latest.id if latest else None,destination_scope=latest.destination_scope if latest else None,accepted_at=normalize_utc(accepted).replace(tzinfo=None),traceparent=getattr(binding,'traceparent',None))
    session.add(row);session.flush();return row


def event_snapshot(row):
    value = {key:getattr(row,key)for key in ('id','job_id','revision','rating','event_state','supersedes','accepted_at','traceparent','fence','attempts','destination_scope')}
    value['job_id']=str(value['job_id'])
    return value


def eligible_feedback(now):
    prior=aliased(Event)
    return (Event.status.in_(("pending","leased")), Event.available_at<=now,
        or_(Event.lease_expires_at.is_(None),Event.lease_expires_at<=now),
        ~exists(select(1).where(prior.job_id==Event.job_id,prior.revision<Event.revision,prior.status!='delivered')))


def claim_feedback(session,*,scope,now=None,event_id=None):
    now=normalize_utc(now or utc_now()).replace(tzinfo=None)
    row=session.scalar(select(Event).where(Event.id == event_id if event_id is not None else True,*eligible_feedback(now)).order_by(Event.created_at,Event.id).limit(1).with_for_update(skip_locked=True))
    if row is None:return None
    inherited=session.scalar(select(Event.destination_scope).where(Event.job_id==row.job_id,
        Event.revision<row.revision,Event.destination_scope.is_not(None)).order_by(Event.revision.desc()).limit(1))
    if row.destination_scope not in(None,scope) or inherited not in(None,scope):
        row.status='blocked';row.failure_code='destination_scope_changed';row.lease_expires_at=None;return None
    if row.attempts>=MAX_ATTEMPTS:
        row.status='blocked';row.failure_code='delivery_attempts_exhausted';row.lease_expires_at=None;return None
    row.destination_scope=scope;row.status='leased';row.fence+=1;row.attempts+=1;row.lease_expires_at=now+timedelta(seconds=60)
    session.flush();return event_snapshot(row)


def settle_feedback(session,*,event_id,fence,delivered,conflict=False,now=None):
    now=normalize_utc(now or utc_now()).replace(tzinfo=None);row=session.scalar(select(Event).where(Event.id==event_id).with_for_update())
    if row is None or row.status!='leased'or row.fence!=fence or row.lease_expires_at is None or normalize_utc(row.lease_expires_at).replace(tzinfo=None)<=now:return False
    row.lease_expires_at=None
    if delivered:row.status='delivered';row.delivered_at=now;row.failure_code=None
    elif conflict:row.status='blocked';row.failure_code='remote_binding_conflict'
    else:
        row.status='pending';row.failure_code='remote_delivery_unconfirmed';row.available_at=now+timedelta(seconds=min(300,2**min(row.attempts,8)))
    return True
