"""Scoped synthetic approvals; no credentials or student text."""
import hashlib
import json
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.retrieval_server.config import read_manifest as load_retrieval_manifest
from scr.gpu_modal.retrieval_server.config import wire_pins


@pytest.fixture
def retrieval_manifest(approved_manifest, tmp_path, monkeypatch):
    generation = load_manifest()
    manifest = replace(load_retrieval_manifest(), workspace=generation.workspace,
        compute_region=generation.compute_region, routing_region=generation.routing_region,
        approval_version=generation.approval_version, policy_digest=generation.policy_digest,
        data_class='academic', deployment_id='reranker-release-1', image_digest='d' * 64,
        image_ref='registry.invalid/reranker@sha256:' + 'd' * 64, image_pull_secret='reranker-registry',
        modal_url='https://university--reranker.modal.run')
    cloud = {'workspace_id': manifest.workspace, 'compute_region': manifest.compute_region, 'routing_region': manifest.routing_region,
             'approval_version': manifest.approval_version, 'policy_digest': manifest.policy_digest, 'data_class': manifest.data_class,
             'deployment_id': manifest.deployment_id, 'image_digest': manifest.image_digest, 'reranker_url': manifest.modal_url}
    configuration = {'cloud': cloud, 'reranker': wire_pins(), 'embedding': {'model': 'bge-m3'},
                     'approved_origin': 'https://retrieval.internal.invalid',
                     'gateway': {'base_url': 'https://gateway.internal.invalid', 'approved_origin': 'https://gateway.internal.invalid'}}
    path = tmp_path / 'shared-retrieval.json'
    path.write_text(json.dumps(configuration))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', str(path))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    # Write the deployment manifest, using JSON strings which are valid TOML.
    target = tmp_path / 'reranker.toml'
    target.write_text('\n'.join(f'{key} = {json.dumps(value)}' for key, value in vars(manifest).items()))
    monkeypatch.setenv('ASSISTANT_MODAL_RETRIEVAL_MANIFEST', str(target))
    return manifest
