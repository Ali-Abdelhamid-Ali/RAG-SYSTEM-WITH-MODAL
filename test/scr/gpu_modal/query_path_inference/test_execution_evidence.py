"""Closed server receipts are correlated separately from engine stdout/content."""
import json
import os
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import execution_evidence as module
from scr.gpu_modal.query_path_inference import startup_timeline


def receipt():
    return module.execution_receipt(load_manifest(), request_id='a' * 32, http_request_id='b' * 32, started_at_ms=1, completed_at_ms=2)


def test_receipts_relay_only_whitelisted_metadata_and_keep_execution_identity_unique(monkeypatch):
    first, second = receipt(), receipt()
    assert first['execution_id'] != second['execution_id']
    read_fd, write_fd = os.pipe()
    monkeypatch.setenv('ASSISTANT_EXECUTION_AUDIT_FD', str(write_fd))
    assert module.emit(first)
    os.write(write_fd, b'{"answer":"PRIVATE ANSWER CANARY"}\n')
    tampered = {**second, 'question': 'PRIVATE QUESTION CANARY'}
    os.write(write_fd, json.dumps(tampered).encode() + b'\n')
    os.close(write_fd)
    observed = []
    module.relay(read_fd, load_manifest(), sink=lambda text, **kw: observed.append(text))
    assert len(observed) == 1 and json.loads(observed[0]) == first
    assert 'PRIVATE' not in observed[0]
    assert module.execution_receipt(load_manifest(), request_id='student@example.invalid', http_request_id='b' * 32,
        started_at_ms=1, completed_at_ms=2) is None


def test_missing_or_failed_audit_pipe_does_not_fabricate_an_execution_receipt(monkeypatch):
    monkeypatch.delenv('ASSISTANT_EXECUTION_AUDIT_FD', raising=False)
    assert not module.emit(receipt())
    monkeypatch.setenv('ASSISTANT_EXECUTION_AUDIT_FD', '999999')
    assert not module.emit(receipt())


def test_startup_phase_pipe_relay_refuses_unknown_fields_names_and_invalid_times(monkeypatch, capsys):
    read_fd, write_fd = os.pipe()
    monkeypatch.setenv('ASSISTANT_EXECUTION_AUDIT_FD', str(write_fd))
    startup_timeline.mark('generation_engine_ready', clock=lambda: 123.0)
    invalid = [
        {'coldstart_phase': 'synthetic-private-canary', 'unix': 123},
        {'coldstart_phase': 'generation_engine_ready', 'unix': 123, 'prompt': 'synthetic-private-canary'},
        *({'coldstart_phase': 'generation_engine_ready', 'unix': value} for value in (True, -1, float('nan'), float('inf'), 'private')),
    ]
    for value in invalid:
        os.write(write_fd, json.dumps(value).encode() + b'\n')
    os.close(write_fd)
    observed = []
    module.relay(read_fd, load_manifest(), sink=lambda text, **kw: observed.append(json.loads(text)))
    assert observed == [{'coldstart_phase': 'generation_engine_ready', 'unix': 123.0}]
    assert capsys.readouterr() == ('', '')


def test_native_execution_metadata_uses_build_identity_not_empty_registry_digest():
    from dataclasses import replace

    from scr.gpu_modal.query_path_inference.image_build import image_pins

    policy = replace(load_manifest(), image_source='modal_build', image_ref='', image_digest='', image_pull_secret='', **image_pins())
    value = module.execution_receipt(policy, request_id='a' * 32, http_request_id='b' * 32, started_at_ms=1, completed_at_ms=2)
    assert policy.image_digest == ''
    assert value['deployment']['image_digest'] == policy.runtime_image_digest
    read_fd, write_fd = os.pipe()
    os.write(write_fd, json.dumps(value).encode() + b'\n')
    os.close(write_fd)
    observed = []
    module.relay(read_fd, policy, sink=lambda text, **kw: observed.append(json.loads(text)))
    assert observed == [value]


@pytest.mark.parametrize('minimum,maximum', [(0, 1), (1, 1), (0, 2), (1, 2), (0, 4), (1, 4)])
def test_approved_capacity_receipt_matches_gateway_exchange_and_rejects_changed_approval(minimum, maximum, monkeypatch):
    from contracts.assistant_v2.models import Deployment, PromptManifest
    from scr.exchange.evidence import deployment_evidence
    from scr.gpu_modal.gateway import app
    from test.scr.gpu_modal.gateway.wire_helpers import inference_body

    policy = replace(load_manifest(), min_containers=minimum, max_containers=maximum,
                     cold_start_policy='min0-snapshot-wake', cold_start_approval_version='TEST-capacity-1')
    policy.require_ready()
    monkeypatch.setattr(app, 'load_manifest', lambda: policy)
    manifest = PromptManifest.model_validate(inference_body()['manifest'])
    deployment = manifest.deployment.model_dump(mode='json')
    deployment.update(min_containers=minimum, max_containers=maximum,
                      cold_start_policy=policy.cold_start_policy,
                      cold_start_approval_version=policy.cold_start_approval_version)
    manifest = manifest.model_copy(update={'deployment': Deployment.model_validate(deployment)})
    value = module.execution_receipt(policy, request_id='a' * 32, http_request_id='b' * 32,
                                     started_at_ms=1, completed_at_ms=2)
    assert value['deployment'] == app._deployment_evidence()['deployment'] == deployment_evidence(manifest)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, json.dumps(value).encode() + b'\n')
    for field in ('approval_version', 'cold_start_policy', 'cold_start_approval_version'):
        changed = {**value, 'deployment': {**value['deployment'], field: 'TEST-unapproved'}}
        os.write(write_fd, json.dumps(changed).encode() + b'\n')
    os.close(write_fd)
    observed = []
    module.relay(read_fd, policy, sink=lambda text, **kw: observed.append(json.loads(text)))
    assert observed == [value]
