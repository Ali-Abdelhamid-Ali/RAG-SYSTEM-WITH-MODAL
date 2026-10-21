# ruff: noqa: F811 -- imported pytest fixture
"""Operator collectors: independent joins, content minimization and signed reads."""
import asyncio
import json
import secrets
from types import SimpleNamespace

import pytest

from contracts.assistant_v2.rules import ContractRefusal
from scr.exchange import observations as obs
from scr.exchange.collector_store import AUTHORITIES, CollectorStore
from test.scr.integrations.test_evidence import evidence_world as evidence_world
from test.scr.integrations.test_evidence import get
from test.scr.integrations.test_v2_general_status import general_world, indexed
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import World
from tools.acceptance_v2.operator_collectors import OperatorRun

RUN = 'b' * 32
BINDING = {'site': 'university.test', 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a',
    'source_id': 'source-a', 'source_revision': 1, 'job_id': 'job-a'}


@pytest.fixture
def native_error_window():
    # Exact phase-11 commissioning.error_window shape; synthetic counts only.
    return {'run_id': RUN, 'started_at_ms': 1792592918201, 'finished_at_ms': 1792593000000,
        'site_timezone': 'Africa/Khartoum', 'started_at_utc': '2026-10-21T14:28:38.201000+00:00',
        'finished_at_utc': '2026-10-21T14:30:00+00:00',
        'error_count_before': 741, 'error_count_after': 741, 'error_groups': []}


@pytest.mark.parametrize('kind', ['error_log', 'hygiene'])
@pytest.mark.parametrize('zone', ['Africa/Khartoum', 'UTC', 'Etc/GMT+5'])
def test_exact_native_window_survives_signed_publication_and_api_read(
        evidence_world, store, principal, monkeypatch, native_error_window, kind, zone):
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    native_error_window['site_timezone'] = zone
    payload = native_error_window
    if kind == 'hygiene':
        samples = {name: ['safe-event'] for name in (
            'api', 'bridge', 'gateway', 'retrieval', 'modal', 'metrics', 'raven-card', 'realtime', 'generic-read')}
        payload = obs.hygiene(run_id=RUN, samples=samples, canaries=['nonce-a', 'nonce-b', 'identity-a', 'identity-b'],
            connections=0, error_window=native_error_window)
    save(store, principal, kind, {'run_id': RUN}, payload)
    reply = get(evidence_world, path='/v2/acceptance/' + kind, query='run_id=' + RUN)
    assert reply.status_code == 200 and reply.json() == payload and 'signature' in reply.headers


@pytest.mark.parametrize('key,value', [
    ('site_timezone', ''), ('site_timezone', 'Unknown/Site'), ('site_timezone', '../UTC'),
    ('site_timezone', '/UTC'), ('site_timezone', 'Africa//Cairo'), ('site_timezone', 'Africa/Cairo\n'),
    ('site_timezone', 'Africa/' + 'a' * 256), ('site_timezone', None), ('site_timezone', ['UTC']),
    ('started_at_utc', None), ('started_at_utc', 1792592918201), ('started_at_utc', {}),
    ('started_at_utc', '2026-10-21T14:28:38.201000'),
    ('started_at_utc', '2026-10-21T14:28:38.201000-00:00'),
    ('started_at_utc', '2026-10-21T16:28:38.201000+02:00'),
    ('started_at_utc', '2026-10-21 14:28:38.201000+00:00'),
    ('started_at_utc', '2026-10-21T14:28:38.2010000+00:00'),
    ('started_at_utc', '2026-02-30T14:28:38Z'), ('started_at_utc', '2026-10-21T14:28:60Z'),
    ('started_at_utc', '2026-10-21T24:28:38Z'), ('started_at_utc', '2026-10-21T14:28:38Z\n'),
    ('finished_at_utc', '2026-10-21T14:30:00+01:00'),
    ('finished_at_ms', 1792593000001), ('started_at_ms', True),
    ('unknown_field', 'UTC'), ('error_groups', [{'method': 'other', 'unknown_field': 'UTC'}]),
    ('source_id', '2026-10-21T14:30:00+00:00'), ('source_id', 'Etc/GMT+5'),
])
@pytest.mark.parametrize('nested', [False, True])
def test_native_window_invalid_metadata_is_refused_without_widening_other_strings(
        store, principal, native_error_window, key, value, nested):
    native_error_window[key] = value
    payload = {'error_log': native_error_window} if nested else native_error_window
    with pytest.raises(ContractRefusal):
        save(store, principal, 'hygiene' if nested else 'error_log', {'run_id': RUN}, payload)
    assert not list(store.root.iterdir())


@pytest.mark.parametrize('missing', ['site_timezone', 'started_at_utc', 'finished_at_utc', 'started_at_ms', 'finished_at_ms'])
def test_partial_native_timezone_projection_is_refused(store, principal, native_error_window, missing):
    del native_error_window[missing]
    with pytest.raises(ContractRefusal):
        save(store, principal, 'error_log', {'run_id': RUN}, native_error_window)


def test_utc_z_equal_boundaries_and_reversed_window(store, principal, native_error_window):
    native_error_window.update(started_at_utc='2026-10-21T14:30:00Z', started_at_ms=1792593000000)
    save(store, principal, 'error_log', {'run_id': RUN}, native_error_window)
    assert store.read('error_log', principal, {'run_id': RUN}) == native_error_window
    # Keep both ISO/epoch pairs consistent, but reverse their ordering.
    native_error_window.update(finished_at_utc='2026-10-21T14:28:38.201000Z', finished_at_ms=1792592918201)
    with pytest.raises(ContractRefusal):
        save(store, principal, 'error_log', {'run_id': RUN}, native_error_window)


@pytest.mark.parametrize('nested', [False, True])
def test_signed_native_window_is_revalidated_on_read(store, principal, monkeypatch, native_error_window, nested):
    from scr.exchange import collector_store
    native_error_window['started_at_utc'] = '2026-02-30T14:28:38Z'
    payload = {'error_log': native_error_window} if nested else native_error_window
    kind = 'hygiene' if nested else 'error_log'
    # A trusted signature cannot make malformed producer metadata valid.
    with monkeypatch.context() as producer:
        producer.setattr(collector_store, 'metadata', lambda *_args: None)
        save(store, principal, kind, {'run_id': RUN}, payload)
    with pytest.raises(ContractRefusal):
        store.read(kind, principal, {'run_id': RUN})


@pytest.fixture
def store(tmp_path):
    root = tmp_path / 'observations'
    root.mkdir(mode=0o700)
    return CollectorStore.for_operator(root, {role: secrets.token_bytes(32) for role in set(AUTHORITIES.values())},
        release_commit='a' * 40, commissioned_hooks=obs.HOOKS)


@pytest.fixture
def principal():
    return SimpleNamespace(site='university.test', owner_user_id='owner-a', channel_id='channel-a')


def save(store, principal, kind, selectors, payload):
    import time
    now = time.time_ns() // 1_000_000
    store.publish(kind, principal, selectors, payload, observed_at_ms=now, expires_at_ms=now + 60000)


@pytest.mark.parametrize('kind,selectors', [
    ('index', {'run_id': RUN}), ('purge', {'run_id': RUN}), ('hygiene', {'run_id': RUN}), ('error_log', {'run_id': RUN}),
    ('modal_execution', {'run_id': RUN, 'request_id': 'request-a'}),
    ('failure', {'run_id': RUN, 'source_id': 'source-a'}),
    ('lifecycle', {'run_id': RUN, 'source_id': 'source-a', 'source_revision': 1}),
    ('revocation_barrier', {'run_id': RUN, 'source_id': 'source-a', 'source_revision': 1, 'stage': 'scope', 'answer_mode': 'grounded'}),
])
def test_each_collector_is_signed_read_only_and_never_substitutes_missing_evidence(evidence_world, store, principal, monkeypatch, kind, selectors):
    from urllib.parse import urlencode
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    query = urlencode(selectors)
    path = '/v2/acceptance/' + kind
    assert get(evidence_world, path=path, query=query).status_code == 202
    payload = {**selectors, 'state': 'deferred'}
    save(store, principal, kind, selectors, payload)
    reply = get(evidence_world, path=path, query=query)
    assert reply.status_code == 200 and reply.json() == payload
    assert reply.headers['cache-control'] == 'no-store' and 'signature' in reply.headers
    assert evidence_world.client.get(path + '?' + query).status_code == 401
    assert evidence_world.client.post(path + '?' + query).status_code == 405
    assert get(evidence_world, path=path, query=query, body=b'CANARY').status_code == 401
    assert get(evidence_world, path=path, query=query + '&run_id=' + RUN).status_code == 400
    assert get(evidence_world, path=path, query=query, owner='owner-b').status_code == 202


def test_capabilities_are_release_pinned_and_require_all_commissioned_authorities(evidence_world, store, monkeypatch):
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    monkeypatch.setenv('ASSISTANT_RELEASE_COMMIT', store.release_commit)
    body = get(evidence_world, path='/v2/bridge/evidence/capabilities').json()
    assert set(obs.HOOKS) <= set(body['hooks']) and body['schema_version'] == 2
    monkeypatch.setenv('ASSISTANT_RELEASE_COMMIT', 'c' * 40)
    assert 'modal_execution' not in get(evidence_world, path='/v2/bridge/evidence/capabilities').json()['hooks']
    with pytest.raises(ContractRefusal):
        CollectorStore(store.root, {'native': secrets.token_bytes(32)}, release_commit='a' * 40, commissioned_hooks=obs.HOOKS)


@pytest.mark.parametrize('payload', [{'answer': 'PRIVATE'}, {'payload': {'prompt': 'PRIVATE'}},
    {'source_id': 'student@example.invalid'}, {'samples': [{'content': 'PRIVATE'}]}, {'source_id': 'Alice Smith'},
    {'vector_count': False}, {'account_verified': 1}])
def test_observation_store_cannot_be_used_as_a_content_or_pii_tunnel(store, principal, payload):
    with pytest.raises(ContractRefusal):
        save(store, principal, 'index', {'run_id': RUN}, payload)
    assert not list(store.root.iterdir())


def test_tampering_wrong_selector_permissions_and_expiry_are_refused(store, principal):
    selectors = {'run_id': RUN}
    save(store, principal, 'index', selectors, {'run_id': RUN, 'state': 'complete'})
    path = store.path('index', principal, selectors)
    original = path.read_bytes()
    item = json.loads(original)
    item['observation']['payload']['state'] = 'purged'
    path.write_text(json.dumps(item))
    with pytest.raises(ContractRefusal): store.read('index', principal, selectors)
    path.write_bytes(original)
    path.chmod(0o644)
    with pytest.raises(ContractRefusal): store.read('index', principal, selectors)
    path.chmod(0o600)
    wrong = store.path('index', principal, {'run_id': 'd' * 32})
    wrong.write_bytes(original); wrong.chmod(0o600)
    with pytest.raises(ContractRefusal): store.read('index', principal, {'run_id': 'd' * 32})
    assert store.expire(now_ms=item['observation']['expires_at_ms'] + 1) == 2
    with pytest.raises(ContractRefusal): store.read('index', principal, selectors)


@pytest.mark.parametrize('empty_course', [False, True])
def test_general_chain_reports_actual_search_and_zero_text_counters_without_null_resource_crash(empty_course):
    world = World()
    try:
        if not empty_course: indexed(world)
        asyncio.run(general_world(world, empty_course=empty_course))
        from scr.exchange.evidence import EvidenceReader
        data = EvidenceReader(world.sessions).job(SimpleNamespace(site='university.test', owner_user_id='owner-a', channel_id='channel-a'), job_id='job-a')
        assert data['manifest']['answer_mode'] == data['result']['answer_mode'] == 'general'
        assert data['result']['citations'] == [] and data['result']['decision_policy_version'] == 'general-v1'
        assert data['retrieval']['text_reads'] == data['retrieval']['rerank_requests'] == 0
        assert data['retrieval']['search_completed'] is not empty_course
        assert bool(data['retrieval']['tuple_filter']) is not empty_course
    finally:
        world.client.close(); world.engine.dispose()


def test_grounded_chain_counts_operations_that_really_happened(evidence_world):
    world = evidence_world
    asyncio.run(run_world(world))
    data = get(world).json()
    assert data['retrieval']['text_reads'] == data['retrieval']['rerank_requests'] == 1
    assert data['retrieval']['search_completed'] is True
    assert data['manifest']['binding'] == data['binding']


def test_hygiene_and_error_log_are_collected_without_returning_raw_logs_or_methods():
    methods = ['Session Stopped', 'PRIVATE-STUDENT-ERROR']
    window = obs.error_log(run_id=RUN, started_at_ms=1, finished_at_ms=2, count_before=4, count_after=6, methods=methods)
    samples = {name: ['safe-event'] for name in ('api', 'bridge', 'gateway', 'retrieval', 'modal', 'metrics', 'raven-card', 'realtime', 'generic-read')}
    result = obs.hygiene(run_id=RUN, samples=samples, canaries=['nonce-a', 'nonce-b', 'identity-a', 'identity-b'], connections=0, error_window=window)
    encoded = json.dumps(result)
    assert all(value not in encoded for value in ['safe-event', 'PRIVATE-STUDENT-ERROR', 'nonce-a', 'identity-a'])
    assert window['error_groups'] == [{'method': 'Session Stopped', 'n': 1}, {'method': 'other', 'n': 1}]
    assert all(row['forbidden_matches'] == 0 for row in result['samples'])
    samples['bridge'] = ['identity-a']
    assert next(r for r in obs.hygiene(run_id=RUN, samples=samples, canaries=['nonce-a', 'nonce-b', 'identity-a', 'identity-b'],
        connections=0, error_window=window)['samples'] if r['component'] == 'bridge')['forbidden_matches'] == 1
    with pytest.raises(ContractRefusal):
        obs.error_log(run_id=RUN, started_at_ms=1, finished_at_ms=2, count_before=0, count_after=3, methods=methods)


def test_modal_audit_requires_independent_exact_execution_deployment_and_network():
    gateway = {'request_id': 'inference-a', 'http_request_id': 'http-a', 'execution_id': 'fc-a',
        'deployment': {'workspace': 'university', 'deployment_id': 'prod-a'}}
    platform = {'run_id': RUN, 'request_id': 'inference-a', 'execution_id': 'fc-a', 'deployment': gateway['deployment'],
        'workspace': 'university', 'started_at_ms': 1, 'completed_at_ms': 2}
    network = {'run_id': RUN, 'request_id': 'inference-a', 'deployment_id': 'prod-a', 'destination_allowed': True}
    result = obs.modal_execution(run_id=RUN, gateway=gateway, platform=platform, network=network)
    assert result['account_verified'] is True and result['network_destination_verified'] is True
    platform['execution_id'] = 'fc-foreign'
    with pytest.raises(ContractRefusal): obs.modal_execution(run_id=RUN, gateway=gateway, platform=platform, network=network)
    platform['execution_id'] = 'fc-a'; network['destination_allowed'] = False
    with pytest.raises(ContractRefusal): obs.modal_execution(run_id=RUN, gateway=gateway, platform=platform, network=network)


def test_fault_controller_always_restores_and_refuses_a_dispatch_only_fault(store, principal):
    import time
    run = OperatorRun(run_id=RUN, approved_bindings=[BINDING], store=store, principal=principal,
        expires_at_ms=time.time_ns() // 1_000_000 + 60000)
    calls = []
    with pytest.raises(RuntimeError):
        with run.modal_fault(BINDING, arm=lambda b: calls.append('arm'), restore=lambda b: calls.append('restore'),
                inspect_fault=lambda b: {'binding': b, 'restored': True, 'kind': 'modal-unreachable', 'scope': 'canary-job',
                    'authorised': True, 'card_plaintext': False}):
            raise RuntimeError('worker disappeared')
    assert calls == ['arm', 'restore']
    dispatches = [{'binding': BINDING, 'upstream_attempted': False, 'outcome': 'failed', 'fallback_requests': 0,
        'general_fallback_requests': 0, 'plaintext_logged': False}]
    with pytest.raises(ContractRefusal): run.failure(binding=BINDING, dispatches=dispatches, native_status='refused', status_evidence={})
    dispatches[0]['upstream_attempted'] = True
    result = run.failure(binding=BINDING, dispatches=dispatches, native_status='refused', status_evidence={})
    assert result['fault_restored'] is True and result['general_fallback_requests'] == 0
    with pytest.raises(ContractRefusal):
        run.require_binding({**BINDING, 'job_id': 'ordinary-student'})


def test_lifecycle_joins_duplicate_original_events_counts_and_actual_process_change():
    after = {**BINDING, 'source_revision': 2, 'job_id': 'job-edited'}
    value = obs.lifecycle(run_id=RUN, before=BINDING, after=after,
        submissions=[{'binding': BINDING, 'event_id': 'event-a'}] * 2,
        dispatches=[{'binding': BINDING}, {'binding': after}],
        receipts=[{'binding': BINDING, 'vault_id': 'vault-a'}, {'binding': after}],
        cards=[{'binding': BINDING, 'card_id': 'card-a'}, {'binding': after}],
        process_before='worker-a', process_after='worker-b', old_release='refused', stale_events_applied=0,
        restart={'sequence_before': 4, 'sequence_after': 5, 'cursor_before': 4, 'cursor_after': 6, 'reconnect': {}, 'durable_snapshot': {}})
    assert value['duplicate']['submissions_observed'] == 2 and value['duplicate']['upstream_dispatches'] == 1
    assert value['edit']['binding'] == after and value['restart']['receipt_count'] == 1


def test_platform_collector_reads_the_actual_pinned_server_log_context_and_rejects_spoofed_headers():
    from datetime import UTC, datetime

    from scr.exchange.platform_audit import collect_modal
    deployment = {'workspace': 'university', 'compute_region': 'eu-west', 'routing_region': 'eu-west', 'deployment_id': 'prod'}
    gateway = {'request_id': 'inference', 'http_request_id': 'http', 'execution_id': 'exec-a', 'deployment': deployment}
    record = {'schema': 'university-generation-execution-v1', 'request_id': 'inference', 'http_request_id': 'http',
        'execution_id': 'exec-a', 'started_at_ms': 1000, 'completed_at_ms': 2000, 'deployment': deployment}
    entry = SimpleNamespace(message=json.dumps(record), object_id='fu-approved', context_ids=['ta-real'], timestamp=datetime.fromtimestamp(3, UTC))
    info = SimpleNamespace(server_url='https://approved.modal.run', unauthenticated=False, image_info=SimpleNamespace(image_name='image@sha256:pinned', image_id='im-approved'),
        routing_region='eu-west', compute_regions=['eu-west'])
    server = SimpleNamespace(object_id='fu-approved', info=lambda **kw: info, logs=SimpleNamespace(fetch=lambda **kw: iter([entry])))
    args = dict(server=server, workspace='university', approved_server_id='fu-approved', approved_url=info.server_url,
        approved_image_ref=info.image_info.image_name, approved_image_id='im-approved', deployment=deployment, run_id=RUN, gateway=gateway,
        network={'run_id': RUN, 'request_id': 'inference', 'execution_id': 'exec-a', 'deployment_id': 'prod', 'destination_allowed': True}, started_at_ms=0, finished_at_ms=4000)
    assert collect_modal(**args)['execution_id'] == 'exec-a'
    entry.context_ids = []
    with pytest.raises(ContractRefusal): collect_modal(**args)
    entry.context_ids = ['ta-real']; entry.object_id = 'fu-foreign'
    with pytest.raises(ContractRefusal): collect_modal(**args)


def test_index_and_purge_collect_real_sql_fences_and_all_registered_vector_readbacks():
    from contracts.assistant_v2.models import TupleFilter
    from scr.DB.clock import db_now
    from scr.DB.models.assistant_v2 import TupleCatalogRow
    from scr.DB.models.library_v2 import TombstoneRow
    from scr.stores.library.mediated_writer import MediatedWriter
    from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger
    from scr.stores.library.tuple_schema import RetrievalRefused, tuple_tag
    from test.scr.stores.library.v2_support import SCHEMA, index, point, resource
    world = World()
    selected = resource()
    scope = TupleFilter(site=selected.site, owner_pseudonym='owner-test', any_of=[selected])
    boundary, qdrant = index()
    ledger = SQLWriterLedger(world.sessions)
    writer = MediatedWriter(boundary=boundary, ledger=ledger, derivatives=SQLDerivativePurger(world.sessions))
    try:
        with world.sessions.begin() as session:
            session.add(TupleCatalogRow(site=selected.site, tuple_tag=tuple_tag(selected), resource_json=selected.model_dump(mode='json'),
                generation=1, catalog_version=1, state='active'))
        catalog = {'resource': selected.model_dump(mode='json'), 'state': 'complete', 'job_id': 'index-a',
            'version_id': tuple_tag(selected), 'source_digest': 'a' * 64}
        with pytest.raises(ContractRefusal): obs.index(catalog=catalog, writer=writer, scope=scope)
        writer.publish(collection=SCHEMA.collection('academic'), scope=scope, generation=1, points=[point()])
        assert obs.index(catalog=catalog, writer=writer, scope=scope)['readback_verified'] is True
        token = ledger.begin_write(scope=scope, generation=1)
        ledger.end_write(token, uncertain=True)
        with world.sessions.begin() as session:
            session.add(TombstoneRow(site=selected.site, resource_id=selected.resource_id, resource_version=1, catalog_version=2,
                generation=2, state='deleting', reason='deleted', occurred_at=db_now(session), journal_digest='b' * 64))
        native = {'run_id': RUN, 'resource': selected.model_dump(mode='json'), 'vault_count': 0}
        with pytest.raises(RetrievalRefused): writer.purge(scope=scope, generation=2)
        with pytest.raises(ContractRefusal): obs.purge(run_id=RUN, scope=scope, writer=writer, native=native)
        # Trusted reconciliation, not lease expiry, resolves the unknown send.
        from scr.DB.models.assistant_v2 import WriterSlotRow
        with world.sessions.begin() as session: session.get(WriterSlotRow, token).state = 'completed'
        writer.purge(scope=scope, generation=2)
        proof = obs.purge(run_id=RUN, scope=scope, writer=writer, native=native)
        assert proof['writer_fenced'] and proof['producers_drained'] and proof['readback_verified']
        assert proof['vector_count'] == proof['text_count'] == proof['vault_count'] == 0
    finally:
        qdrant.close(); world.client.close(); world.engine.dispose()


def test_api_observer_public_keys_can_verify_but_cannot_publish(store, principal):
    selectors = {'run_id': RUN}
    save(store, principal, 'index', selectors, {'run_id': RUN, 'state': 'complete'})
    reader = CollectorStore(store.root, store.keys, release_commit=store.release_commit, commissioned_hooks=obs.HOOKS)
    assert reader.read('index', principal, selectors)['state'] == 'complete'
    with pytest.raises(ContractRefusal): save(reader, principal, 'index', selectors, {'run_id': RUN, 'state': 'purged'})


def test_independent_network_capture_reduces_real_destinations_without_exposing_peers():
    flows = [{'request_id': 'request-a', 'initiator': 'backend', 'destination': 'approved.modal.run', 'port': 443}]
    args = dict(run_id=RUN, request_id='request-a', deployment_id='prod', approved_url='https://approved.modal.run',
        flows=flows, native_peers=['native.internal'], complete=True)
    proof = obs.network(**args)
    assert proof['destination_allowed'] is True and proof['backend_to_frappe_connections'] == 0
    assert 'approved.modal.run' not in json.dumps(proof)
    flows.append({'request_id': 'request-other', 'initiator': 'backend', 'destination': 'native.internal', 'port': 443})
    assert obs.network(**args)['backend_to_frappe_connections'] == 1
    with pytest.raises(ContractRefusal): obs.network(**{**args, 'complete': False})


def test_each_observer_can_read_other_authorities_without_their_private_keys(tmp_path, principal):
    root = tmp_path / 'separated-observers'; root.mkdir(mode=0o700)
    seeds = {role: secrets.token_bytes(32) for role in ('modal', 'network')}
    network_writer = CollectorStore.for_operator(root, {'network': seeds['network']}, release_commit='a' * 40)
    selectors = {'run_id': RUN, 'request_id': 'request-a'}
    save(network_writer, principal, 'network', selectors, {**selectors, 'destination_allowed': True})
    modal_writer = CollectorStore.for_operator(root, {'modal': seeds['modal']}, public_keys=network_writer.keys, release_commit='a' * 40)
    assert modal_writer.read('network', principal, selectors)['destination_allowed'] is True
    with pytest.raises(ContractRefusal): save(modal_writer, principal, 'network', selectors, {**selectors, 'destination_allowed': False})


@pytest.mark.parametrize('rewritten', [False, True])
def test_platform_request_id_is_additional_evidence_not_the_join_key(rewritten):
    from datetime import UTC, datetime

    from scr.exchange.platform_audit import collect_modal
    deployment = {'workspace': 'university', 'compute_region': 'eu-west', 'routing_region': 'eu-west', 'deployment_id': 'prod'}
    gateway = {'request_id': 'inference', 'http_request_id': 'gateway-http', 'execution_id': 'exec-a', 'deployment': deployment}
    record = {'schema': 'university-generation-execution-v1', 'request_id': 'inference',
        'http_request_id': 'modal-http' if rewritten else 'gateway-http', 'execution_id': 'exec-a',
        'started_at_ms': 1000, 'completed_at_ms': 2000, 'deployment': deployment}
    entry = SimpleNamespace(message=json.dumps(record), object_id='fu-approved', context_ids=['ta-real'], timestamp=datetime.fromtimestamp(3, UTC))
    info = SimpleNamespace(server_url='https://approved.modal.run', unauthenticated=False,
        image_info=SimpleNamespace(image_name=None, image_id='im-approved'), routing_region='eu-west', compute_regions=['eu-west'])
    server = SimpleNamespace(object_id='fu-approved', info=lambda **kw: info, logs=SimpleNamespace(fetch=lambda **kw: iter([entry])))
    args = dict(server=server, workspace='university', approved_server_id='fu-approved', approved_url=info.server_url,
        approved_image_ref='', approved_image_id='im-approved', deployment=deployment, run_id=RUN, gateway=gateway,
        network={'run_id': RUN, 'request_id': 'inference', 'execution_id': 'exec-a', 'deployment_id': 'prod', 'destination_allowed': True}, started_at_ms=0, finished_at_ms=4000)
    result = collect_modal(**args)
    assert result['http_request_id'] == 'gateway-http'
    assert result['modal_http_request_id'] == record['http_request_id']
    for field in ('request_id', 'execution_id'):
        changed = {**record, field: 'foreign'}
        entry.message = json.dumps(changed)
        with pytest.raises(ContractRefusal):
            collect_modal(**args)
