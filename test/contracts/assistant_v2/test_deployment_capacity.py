"""Approved capacity survives wire consumers and remains authenticated metadata."""
import importlib.util
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from contracts.assistant_v2.models import Deployment, EncryptedResult, PromptManifest
from contracts.assistant_v2.rules import dependency_hash, result_aad

ROOT = Path(__file__).resolve().parents[3]


def mirror(path):
    spec = importlib.util.spec_from_file_location('capacity_mirror', ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.Deployment.model_rebuild(_types_namespace=vars(module))
    return module.Deployment


MODELS = [Deployment, mirror('scr/gpu_modal/gateway/assistant_v2.py'),
          mirror('bridge/raven_chat_bridge/v2_models.py')]
RECORDS = json.loads((ROOT / 'contracts/assistant_v2/vectors/valid.json').read_text())
BASE = next(row['value'] for row in RECORDS if row['schema'] == 'prompt_manifest')
RESULT = next(row['value'] for row in RECORDS if row['schema'] == 'encrypted_result')


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('minimum', [0, 1])
@pytest.mark.parametrize('maximum', [1, 2, 4])
def test_approved_capacity_roundtrips_identically(model, minimum, maximum):
    wire = {**BASE['deployment'], 'min_containers': minimum, 'max_containers': maximum,
            'cold_start_policy': 'min0-snapshot-wake', 'cold_start_approval_version': 'TEST-capacity-1',
            'revision': 'assistant-v2-deployment-v1'}
    assert model.model_validate(wire).model_dump(mode='json') == wire


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('patch', [
    {'max_containers': 1}, {'max_containers': 2}, {'min_containers': 0},
    {'max_containers': 3}, {'max_containers': 8}, {'max_containers': True},
    {'max_containers': 1.0}, {'min_containers': False}, {'min_containers': '1'},
    {'cold_start_policy': 'min0-snapshot-wake'},
    {'cold_start_approval_version': 'TEST-unbound'},
    {'cold_start_policy': 'unknown'}, {'revision': 'unknown'},
])
def test_unapproved_or_ambiguous_capacity_refused_in_every_reader(model, patch):
    with pytest.raises(ValidationError):
        model.model_validate({**BASE['deployment'], **patch})


@pytest.mark.parametrize('field,value', [
    ('min_containers', 0), ('max_containers', 1), ('max_containers', 2),
    ('cold_start_approval_version', 'TEST-capacity-2'),
    ('approval_version', 'TEST-approval-2'),
])
def test_capacity_and_approvals_change_permit_hash_and_vault_aad(field, value):
    before = deepcopy(BASE)
    before['deployment'].update(cold_start_policy='min0-snapshot-wake',
                                cold_start_approval_version='TEST-capacity-1')
    after = deepcopy(before)
    after['deployment'][field] = value
    first, second = PromptManifest.model_validate(before), PromptManifest.model_validate(after)
    assert dependency_hash(first) != dependency_hash(second)
    original = EncryptedResult.model_validate(RESULT)
    assert result_aad(original.model_copy(update={'manifest': first, 'dependency_hash': dependency_hash(first)})) != result_aad(
        original.model_copy(update={'manifest': second, 'dependency_hash': dependency_hash(second)}))


def test_default_and_unknown_revision_are_explicit():
    wire = {k: v for k, v in BASE['deployment'].items()
            if k not in {'revision', 'cold_start_policy', 'cold_start_approval_version'}}
    model = Deployment.model_validate(wire)
    assert (model.min_containers, model.max_containers, model.cold_start_policy) == (1, 4, 'warm-floor')
    assert model.revision == 'assistant-v2-deployment-v1'


def test_acceptance_projections_preserve_approved_capacity(monkeypatch):
    from scr.exchange.evidence import deployment_evidence
    from scr.gpu_modal.gateway import app
    from tools.acceptance_v2.run import deployment_projection

    manifest = PromptManifest.model_validate(BASE)
    manifest = manifest.model_copy(update={'deployment': manifest.deployment.model_copy(update={
        'max_containers': 1, 'cold_start_policy': 'min0-snapshot-wake',
        'cold_start_approval_version': 'TEST-capacity-1'})})
    expected = deployment_evidence(manifest)
    policy = SimpleNamespace(**expected, runtime_image_digest=expected['image_digest'], require_ready=lambda: None)
    monkeypatch.setattr(app, 'load_manifest', lambda: policy)
    assert app._deployment_evidence()['deployment'] == expected
    assert deployment_projection(policy) == expected
