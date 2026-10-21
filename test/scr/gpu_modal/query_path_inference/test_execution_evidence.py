"""Closed server receipts are correlated separately from engine stdout/content."""
import json
import os

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import execution_evidence as module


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
