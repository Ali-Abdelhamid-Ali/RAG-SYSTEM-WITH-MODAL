"""Closed metadata collectors. Call only from trusted local observers, never requests.

No collector fetches Frappe. Native snapshots travel through an operator-owned
relay. Unknown evidence raises; an empty/default object is never a clean result.
"""
from __future__ import annotations

from hashlib import sha256
from urllib.parse import urlsplit

from contracts.assistant_v2.models import Binding, ErrorCode, TupleFilter
from contracts.assistant_v2.rules import ContractRefusal, canonical_json

HOOKS = ('chain', 'index', 'modal_execution', 'negative', 'revocation_barrier', 'failure',
         'hygiene', 'purge', 'general', 'status', 'lifecycle', 'error_log')
STATUS_KEYS = {'job_id', 'channel_id', 'source_id', 'source_revision', 'sequence', 'status', 'card_id', 'answer_id', 'answer_mode'}


def require(condition):
    if not condition:
        raise ContractRefusal(ErrorCode.UNAVAILABLE)


def published_status(binding, *, publications, reconnect, vault_committed_at_ms=None):
    b = Binding.model_validate(binding).model_dump(mode='json')
    events = []
    for record in publications:
        payload = record['payload']
        require(set(payload) == STATUS_KEYS and all(payload[k] == b[k] for k in ('job_id', 'channel_id', 'source_id', 'source_revision')))
        require(record['published'] is True and type(record['committed_at_ms']) is int
                and record['published_at_ms'] >= record['committed_at_ms'])
        events.append({key: record[key] for key in ('payload', 'cause', 'committed_at_ms')})
    require(bool(events) and reconnect == events[-1]['payload'])
    return {'events': events, 'reconnect': reconnect, 'vault_committed_at_ms': vault_committed_at_ms}


def modal_execution(*, run_id, gateway, platform, network):
    """Join independent platform and network observations with the gateway ID."""
    require(platform['request_id'] == gateway['request_id'] == network['request_id'])
    require(platform['execution_id'] == gateway['execution_id'] and bool(platform['execution_id']))
    require(platform['deployment'] == gateway['deployment'] and platform['workspace'] == gateway['deployment']['workspace'])
    require(network['deployment_id'] == platform['deployment']['deployment_id'] and network['destination_allowed'] is True)
    require(platform['completed_at_ms'] >= platform['started_at_ms'] and platform['run_id'] == run_id == network['run_id'])
    return {'run_id': run_id, 'request_id': gateway['request_id'], 'http_request_id': gateway['http_request_id'],
        'modal_http_request_id': platform.get('http_request_id'),
        'execution_id': platform['execution_id'], 'deployment': platform['deployment'],
        'started_at_ms': platform['started_at_ms'], 'completed_at_ms': platform['completed_at_ms'],
        'account_verified': True, 'network_destination_verified': True}


def failure(*, binding, fault, dispatches, native_status, status_evidence):
    b = Binding.model_validate(binding).model_dump(mode='json')
    matching = [r for r in dispatches if r['binding'] == b]
    require(fault['binding'] == b and fault['kind'] == 'modal-unreachable' and fault['scope'] == 'canary-job')
    require(fault['restored_at_ms'] >= fault['armed_at_ms'] and len(matching) == 1)
    dispatch = matching[0]
    require(dispatch['upstream_attempted'] is True and dispatch['outcome'] in {'failed', 'deferred', 'uncertain'})
    require(native_status in {'refused', 'deferred'})
    return {'binding': b, 'source_id': b['source_id'], 'source_revision': b['source_revision'],
        'authorised': fault['authorised'], 'fault': fault['kind'], 'fault_scope': fault['scope'],
        'upstream_attempted': True, 'status': dispatch['outcome'], 'native_status': native_status,
        'fallback_requests': dispatch['fallback_requests'], 'general_fallback_requests': dispatch['general_fallback_requests'],
        'plaintext_logged': dispatch['plaintext_logged'], 'card_plaintext': fault['card_plaintext'],
        'fault_restored': True, 'status_evidence': status_evidence}


def index(*, catalog, writer, scope):
    """A SQL state alone cannot manufacture vector readback."""
    scope = TupleFilter.model_validate(scope)
    require(len(scope.any_of) == 1)
    raw = catalog['resource']
    require(raw in [r.model_dump(mode='json') for r in scope.any_of] and catalog['state'] == 'complete')
    observed = writer.evidence(scope=scope)
    require(observed['vector_count'] > 0)
    require(any(v['resource'] == raw and v['state'] == 'active' for r in observed['resources'] for v in r['versions']))
    return {'state': 'index-ready', 'job_id': catalog['job_id'], 'version_id': catalog['version_id'],
        'resource': raw, 'pdf_sha256': catalog['source_digest'], 'readback_verified': True}


def purge(*, run_id, scope, writer, native):
    scope = TupleFilter.model_validate(scope)
    require(len(scope.any_of) == 1)
    resource = scope.any_of[0].model_dump(mode='json')
    observed = writer.evidence(scope=scope)
    rows = observed['resources']
    require(bool(rows) and observed['readback_verified'] is True and observed['vector_count'] == 0)
    require(all(row['writer_fenced'] and row['producers_drained'] and row['state'] == 'purged' for row in rows))
    require(native['resource'] == resource and native['run_id'] == run_id and type(native['vault_count']) is int)
    return {'run_id': run_id, 'resource': resource, 'tombstone_id': rows[0]['tombstone']['journal_digest'],
        'writer_receipt_id': rows[0]['versions'][0]['fence'], 'writer_fenced': True, 'producers_drained': True,
        'state': 'purged', 'vector_count': 0, 'text_count': sum(row['text_count'] + row['encrypted_chunk_count'] for row in rows),
        'vault_count': native['vault_count'], 'readback_verified': True}


def error_log(*, run_id, started_at_ms, finished_at_ms, count_before, count_after, methods):
    """Classify in memory; never return arbitrary native method/error text."""
    require(type(count_before) is int and type(count_after) is int and count_after >= count_before >= 0)
    groups = {'Session Stopped': 0, 'other': 0}
    for method in methods:
        groups['Session Stopped' if method == 'Session Stopped' else 'other'] += 1
    require(sum(groups.values()) == count_after - count_before)
    return {'run_id': run_id, 'started_at_ms': started_at_ms, 'finished_at_ms': finished_at_ms,
        'error_count_before': count_before, 'error_count_after': count_after,
        'error_groups': [{'method': method, 'n': n} for method, n in groups.items() if n]}


def hygiene(*, run_id, samples, canaries, connections, error_window):
    require(len(canaries) == 4 and all(isinstance(c, str) and c for c in canaries))
    coverage = {'api', 'bridge', 'gateway', 'retrieval', 'modal', 'metrics', 'raven-card', 'realtime', 'generic-read'}
    require(set(samples) == coverage)
    result = []
    for component, records in samples.items():
        require(isinstance(records, list) and bool(records) and all(isinstance(r, str) for r in records))
        content = '\n'.join(records)
        result.append({'component': component, 'collected': True, 'records': len(records),
            'content_sha256': sha256(content.encode()).hexdigest(),
            'forbidden_matches': sum(content.count(canary) for canary in canaries)})
    require(error_window['run_id'] == run_id)
    return {'run_id': run_id, 'complete': True, 'samples': result,
        'scanned_canary_digests': sorted(sha256(c.encode()).hexdigest() for c in canaries),
        'backend_to_frappe_connections': connections, 'error_log': error_window}


def lifecycle(*, run_id, before, after, submissions, dispatches, receipts, cards, process_before, process_after,
              old_release, stale_events_applied, restart):
    before, after = (Binding.model_validate(b).model_dump(mode='json') for b in (before, after))
    require(all(before[k] == after[k] for k in ('site', 'owner_pseudonym', 'channel_id', 'source_id')))
    require(after['source_revision'] > before['source_revision'] and before['job_id'] != after['job_id'])
    original = [r for r in submissions if r['binding'] == before]
    require(len(original) >= 2 and len({r['event_id'] for r in original}) == 1)
    old_receipts = [r for r in receipts if r['binding'] == before]
    old_cards = [r for r in cards if r['binding'] == before]
    require(len(old_receipts) == len(old_cards) == 1 and process_before != process_after)
    def count(records, binding):
        return len([r for r in records if r['binding'] == binding])
    return {'run_id': run_id, 'binding': before,
        'duplicate': {'binding': before, 'event_id': original[0]['event_id'], 'replayed_event_id': original[-1]['event_id'],
            'submissions_observed': len(original), 'job_count': len({r['binding']['job_id'] for r in original}),
            'upstream_dispatches': count(dispatches, before), 'receipt_count': len(old_receipts), 'card_count': len(old_cards),
            'vault_id': old_receipts[0]['vault_id'], 'card_id': old_cards[0]['card_id']},
        'edit': {'binding': after, 'previous_binding': before, 'previous_release': old_release, 'stale_events_applied': stale_events_applied},
        'restart': {**restart, 'binding': after, 'instance_before': process_before, 'instance_after': process_after,
            'upstream_dispatches': count(dispatches, after), 'receipt_count': count(receipts, after), 'card_count': count(cards, after)}}


def network(*, run_id, request_id, deployment_id, approved_url, flows, native_peers, complete):
    """Reduce an independent run-window flow capture; never expose peers/PII."""
    require(complete is True and bool(native_peers))
    endpoint = urlsplit(approved_url)
    require(endpoint.scheme == 'https' and endpoint.hostname and not endpoint.username and not endpoint.password)
    matching = [flow for flow in flows if flow['request_id'] == request_id and flow['initiator'] == 'backend']
    require(bool(matching))
    allowed = all((flow['destination'], flow['port']) == (endpoint.hostname, endpoint.port or 443) for flow in matching)
    native = sum(flow['initiator'] == 'backend' and flow['destination'] in native_peers for flow in flows)
    return {'run_id': run_id, 'request_id': request_id, 'deployment_id': deployment_id, 'destination_allowed': allowed,
        'backend_to_frappe_connections': native, 'evidence_sha256': sha256(canonical_json(flows)).hexdigest()}


DELETE_KEYS = ('run_id', 'resource', 'intent_id', 'intent_sha256', 'tombstone_id', 'deleted_at_ms', 'expires_at_ms')


def delete_identity(payload, selectors, principal):
    """Exact native identities, never an unrelated academic tuple or owner."""
    require(isinstance(payload, dict))
    resource = payload.get('resource', {})
    require(isinstance(resource, dict))
    require(resource.get('site') == principal.site and resource.get('doctype') in ('File', 'LMS Enrollment'))
    require(all(resource.get(key) == selectors.get(key) for key in ('run_id', 'doctype', 'name')))
    require(payload.get('run_id', resource['run_id']) == resource['run_id'])
    expected = {'site', 'run_id', 'doctype', 'name'}
    if resource['doctype'] == 'LMS Enrollment':
        expected |= {'owner_pseudonym', 'course_id'}
        require(resource.get('owner_pseudonym') == principal.owner_user_id and bool(resource.get('course_id')))
    require(set(resource) == expected)
    require(all(isinstance(payload.get(key), str) and bool(payload[key]) for key in ('intent_id', 'intent_sha256')))
    require(type(payload.get('expires_at_ms')) is int)


def delete_absence(writer):
    """Validate the optional, writer-signed never-bound resource zero counts."""
    if 'absence_verified' not in writer and 'absence_evidence' not in writer:
        return {}
    require(writer.get('absence_verified') is True)
    blocks = writer.get('absence_evidence')
    require(isinstance(blocks, list) and 0 < len(blocks) <= 100)
    counts_keys = {'catalog_count', 'job_count', 'text_count', 'encrypted_chunk_count',
                   'in_flight_writers', 'unknown_writers', 'vector_counts'}
    for block in blocks:
        require(isinstance(block, dict) and set(block) == {'resource', 'counts'})
        require(block['resource'] in writer['resources'])
        counts = block['counts']
        require(isinstance(counts, dict) and set(counts) == counts_keys)
        require(all(type(counts[k]) is int and counts[k] == 0 for k in counts_keys - {'vector_counts'}))
        vectors = counts['vector_counts']
        require(isinstance(vectors, dict) and bool(vectors)
            and all(isinstance(k, str) and bool(k) and type(v) is int and v == 0 for k, v in vectors.items()))
    return {'absence_verified': True, 'absence_evidence': blocks}


def delete_completion(*, native, writer, now_ms):
    """Join independent signed native and writer snapshots, in cleanup order.

    This collector runs on the operator authority host. No native connection or
    cleanup mutation is made in an API handler. A tombstone alone cannot pass.
    """
    require(all(native.get(key) == writer.get(key) and native.get(key) is not None for key in DELETE_KEYS))
    require(native.get('native_absent') is True and native.get('vault_count') == 0 and type(native.get('vault_count')) is int)
    require(writer.get('writer_fenced') is True and writer.get('producers_drained') is True
            and writer.get('readback_verified') is True and bool(writer.get('writer_receipt_id')))
    require(all(type(writer.get(key)) is int and writer[key] == 0 for key in ('vector_count', 'text_count')))
    require(native.get('writer_receipt_id') == writer['writer_receipt_id'])
    times = [native['deleted_at_ms'], writer.get('writer_cleanup_at_ms'), native.get('native_cleanup_at_ms'),
             native.get('observed_at_ms'), now_ms, native['expires_at_ms']]
    require(all(type(t) is int and t >= 0 for t in times) and times == sorted(times) and now_ms < native['expires_at_ms'])
    require(native.get('resources') == writer.get('resources') and isinstance(native.get('resources'), list))
    require(native.get('job_ids') == writer.get('job_ids') and isinstance(native.get('job_ids'), list))
    return {**{key: native[key] for key in DELETE_KEYS}, 'state': 'purged', 'native_absent': True,
        'writer_fenced': True, 'producers_drained': True, 'readback_verified': True,
        'writer_receipt_id': writer['writer_receipt_id'], 'writer_cleanup_at_ms': writer['writer_cleanup_at_ms'],
        'native_cleanup_at_ms': native['native_cleanup_at_ms'], 'vector_count': 0, 'text_count': 0, 'vault_count': 0,
        **delete_absence(writer)}


def collect_delete_completion(*, store, principal, selectors, now_ms):
    """Existing local CollectorStore signers; read back both authority records.

    The writer signs delete_writer only after its exact enrollment-scoped job
    cleanup or all bound File catalogs have drained and verified zero readback.
    Never erase a shared course index to acknowledge an enrollment deletion.
    """
    value = read_delete_completion(store=store, principal=principal, selectors=selectors, now_ms=now_ms)
    store.publish('native_delete', principal, selectors, value, observed_at_ms=now_ms,
                  expires_at_ms=value['expires_at_ms'])
    return value


def read_delete_completion(*, store, principal, selectors, now_ms):
    native = store.read('delete_native', principal, selectors)
    writer = store.read('delete_writer', principal, selectors)
    delete_identity(native, selectors, principal)
    delete_identity(writer, selectors, principal)
    return delete_completion(native=native, writer=writer, now_ms=now_ms)
