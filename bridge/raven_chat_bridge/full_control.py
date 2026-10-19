"""Bounded auth outbox. Retry preserves ControlEvent bytes, not the outer poll.

Every retry signs a fresh poll nonce/body digest; event identity/deadline and
consumed retry-slot budget stay monotonic. No background authority minting.
"""
import secrets

import frappe
import requests

from . import config, full_sessions as sessions, service_auth, storage
from .transport_tls import bridge_tls_verify
from . import v21_models as models, v21_rules as rules

AUTH_DOMAINS = frozenset({'browser.bootstrap', 'browser.renew', 'session.revoke'})
PATH = '/v2/bridge/control'


def enqueue(payload, *, owner, expires_at_ms):
    if payload.domain not in AUTH_DOMAINS or payload.owner != owner:
        sessions.deny()
    event = models.ControlEvent(event_id=storage.identity('full-auth-event', rules.wire_digest(payload)),
        idempotency_key=rules.event_key(payload), payload=payload)
    name = storage.identity('full-auth-outbox', owner.site, event.event_id)
    found = sessions.rows(sessions.EVENT, {'name': name}, ['name'], 2)
    if found:
        existing = frappe.get_doc(sessions.EVENT, name, for_update=True)
        if existing.event_digest != rules.wire_digest(event):
            sessions.deny()
        return name
    storage.insert(sessions.EVENT, name, site=owner.site, family_id=payload.family_id,
        owner_json=owner.model_dump_json(), event_id=event.event_id, event_digest=rules.wire_digest(event),
        event_json=event.model_dump_json(), state='pending', attempts=0, fence=0,
        lease_until_ms=0, expires_at_ms=expires_at_ms or 0)
    frappe.enqueue('raven_chat_bridge.full_control.pump', queue=config.queue(), timeout=30,
        enqueue_after_commit=True, job_id='full-auth:' + config.site() + ':' + name, deduplicate=True)
    return name


def exchange(request):
    """Called only after the event/fence commit; no native row locks over HTTP."""
    body = rules.canonical_json(request.model_dump(mode='json'))
    if len(body) > 1_048_576 or request.purpose != 'chat-metadata':
        sessions.deny()
    url = config.backend_url() + PATH
    core = service_auth._core()
    purpose = service_auth.service_purpose('chat-metadata')
    # Full nonce must equal the actual RFC9421 nonce, not a separately generated value.
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    facts = core.ServiceAuthRequest(method='POST', scheme='https', authority=parsed.netloc,
        path=PATH, query='', headers={}, body=body)
    headers = core.sign_http_request(facts, key=service_auth.settings('chat-metadata').signing_key(
        purpose=purpose, site=request.site), owner_user_id=request.owner.owner_pseudonym,
        channel_id=request.channel_id, nonce=request.poll_nonce)
    headers['Content-Type'] = 'application/json'
    storage.release_connection()
    with requests.request('POST', url, data=body, headers=headers, timeout=(3, 8),
            verify=bridge_tls_verify(), allow_redirects=False, stream=True) as response:
        data = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            data.extend(chunk)
            if len(data) > 1_048_576:
                sessions.deny()
        raw, status, response_headers = bytes(data), response.status_code, dict(response.headers)
    storage.begin_fresh()
    service_auth.verify_response(method='POST', url=url, body=raw, headers=response_headers,
        site=request.site, owner=request.owner.owner_pseudonym, channel=request.channel_id)
    if status != 200:
        sessions.deny()
    # Parse raw signed bytes once; strict JSON duplicate-key/depth rules apply.
    response = models.FullResponse.model_validate(rules.parse_json(raw))
    rules.validate_response(response, request, body)
    if response.events:
        sessions.deny()  # C2A is not a generic Full consumer or checkpoint processor
    return response


def _pending_candidates(now):
    """Own-table routing metadata only; not authority and never row-locking."""
    candidates = frappe.db.get_values(sessions.EVENT,
        filters={'site': config.site(), 'state': ['in', ['pending', 'sending']], 'lease_until_ms': ['<=', now]},
        fieldname=['name', 'family_id'], as_dict=True, for_update=False, cache=False, limit=10)
    if len(candidates) > 10:
        sessions.deny()
    return candidates


def claim():
    """Consume one retry slot before send; attempts is not an HTTP count."""
    candidates = _pending_candidates(storage.now_ms())
    for item in candidates:
        linked = sessions.rows(sessions.SESSION, {'site': config.site(), 'family_id': item['family_id']}, ['name'], 2)
        if len(linked) != 1:
            sessions.deny()
        family = frappe.get_doc(sessions.SESSION, linked[0]['name'], for_update=True)
        doc = frappe.get_doc(sessions.EVENT, item['name'], for_update=True)
        if (doc.site, doc.family_id) != (config.site(), family.family_id):
            sessions.deny()
        now = storage.now_ms()  # Re-evaluate after waiting for family/event locks.
        if doc.state not in {'pending', 'sending'} or doc.lease_until_ms > now:
            continue
        event = models.ControlEvent.model_validate_json(doc.event_json)
        if (event.payload.domain not in AUTH_DOMAINS or rules.wire_digest(event) != doc.event_digest
                or event.payload.family_id != family.family_id
                or event.payload.owner != models.Owner.model_validate_json(family.owner_json)):
            sessions.deny()
        if doc.attempts >= 3 or (doc.expires_at_ms and now >= doc.expires_at_ms):
            sessions.update(doc, state='dead-letter')
            continue
        if event.payload.domain != 'session.revoke':
            if family.state != 'active' or now >= family.expires_at_ms or family.session_epoch != event.payload.session_epoch:
                sessions.update(doc, state='cancelled')
                continue
        owner = models.Owner.model_validate_json(doc.owner_json)
        if owner != event.payload.owner or owner.site != config.site():
            sessions.deny()
        sessions.update(doc, state='sending', attempts=doc.attempts + 1, fence=doc.fence + 1,
            lease_until_ms=now + 15_000)
        request = models.FullControl(contract='assistant-v2.1', profile='full-r1', domain='control.full',
            direction='native-to-rag', site=owner.site, purpose='chat-metadata', owner=owner,
            channel_id=owner.parent_channel_id, poll_nonce=secrets.token_hex(24), events=[event])
        return doc.name, doc.fence, request
    return None


def finish(name, fence, request, response):
    # Same order as native revoke: Session -> Grant -> Event. No Event lock is
    # taken while waiting for a family/grant lock held by User security hooks.
    payload = request.events[0].payload
    linked = sessions.rows(sessions.SESSION, {'site': request.site, 'family_id': payload.family_id}, ['name'], 2)
    if len(linked) != 1:
        sessions.deny()
    family = frappe.get_doc(sessions.SESSION, linked[0]['name'], for_update=True)
    grant = None
    if payload.domain in {'browser.bootstrap', 'browser.renew'}:
        grant_name = storage.identity('full-auth-grant', request.site, payload.transaction_id)
        grant = frappe.get_doc(sessions.GRANT, grant_name, for_update=True)
        if grant.authority_digest != rules.wire_digest(payload):
            sessions.deny()
    doc = frappe.get_doc(sessions.EVENT, name, for_update=True)
    if ((doc.site, doc.family_id) != (request.site, family.family_id) or doc.state != 'sending'
            or storage.now_ms() >= doc.lease_until_ms or doc.fence != fence
            or doc.event_digest != rules.wire_digest(request.events[0])
            or models.Owner.model_validate_json(doc.owner_json) != request.owner
            or models.Owner.model_validate_json(family.owner_json) != request.owner):
        sessions.deny()
    rules.validate_response(response, request, rules.canonical_json(request.model_dump(mode='json')))
    if response.events:
        sessions.deny()
    ack = response.acks[0]
    now = storage.now_ms()
    if doc.expires_at_ms and now >= doc.expires_at_ms:
        sessions.update(doc, state='dead-letter', lease_until_ms=0)
        return
    if grant is not None:
        if grant.state != 'pending' or family.state != 'active' or family.session_epoch != payload.session_epoch:
            sessions.update(doc, state='cancelled', lease_until_ms=0)
            return
        if now >= min(grant.expires_at_ms, family.expires_at_ms, doc.expires_at_ms):
            sessions.update(doc, state='dead-letter', lease_until_ms=0)
            return
    retry = ack.retry
    if (ack.outcome == 'refused' and ack.refusal_code == 'unavailable'
            and retry.mode == 'retry-identical-transport' and retry.remaining_attempts > 0 and doc.attempts < 3):
        eligible_at = now + retry.retry_after_ms
        if doc.expires_at_ms and eligible_at >= doc.expires_at_ms:
            sessions.update(doc, state='dead-letter', lease_until_ms=0)
            return
        # attempts is a consumed retry-slot budget: a tighter remote allowance
        # reserves discarded slots permanently, without changing event bytes/schema.
        consumed = max(doc.attempts, 3 - retry.remaining_attempts)
        sessions.update(doc, state='pending', attempts=consumed, lease_until_ms=eligible_at)
        return
    state = 'acked' if ack.outcome in {'accepted', 'duplicate'} else 'refused'
    sessions.update(doc, state=state, lease_until_ms=0)
    if grant is not None:
        sessions.update(grant, state='acked' if state == 'acked' else 'refused')


def pump():
    if not config.full_auth_enabled():
        return
    try:
        claimed = claim()
        frappe.db.commit()
        if not claimed:
            return
        name, fence, request = claimed
        response = exchange(request)
        finish(name, fence, request, response)
        frappe.db.commit()
    except Exception:
        # Lease remains durable until expiry; do not print response/error/identity/keys.
        frappe.db.rollback()
    finally:
        storage.release_connection()


def tick():
    if config.full_auth_enabled():
        frappe.enqueue('raven_chat_bridge.full_control.pump', queue=config.queue(), timeout=30,
            job_id='full-auth:' + config.site(), deduplicate=True)
