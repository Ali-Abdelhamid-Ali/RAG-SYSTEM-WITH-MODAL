"""Negotiated general policy and historical byte/hash/AAD compatibility."""
import json
from copy import deepcopy
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError

from contracts.assistant_v2.models import ClientSubmission, EncryptedResult, JobEnvelope, JobStatus, PromptManifest, ScopeSnapshot, TupleFilter
from contracts.assistant_v2.rules import canonical_json, dependency_hash, result_aad, validate_result_digests

VECTORS = json.loads((Path(__file__).resolve().parents[3] / 'contracts/assistant_v2/vectors/valid.json').read_text())


def general_manifest():
    return deepcopy(next(v['value'] for v in VECTORS if v['schema'] == 'prompt_manifest' and v['value'].get('answer_mode') == 'general'))


def test_historical_manifest_and_results_preserve_exact_bytes_hash_and_aad():
    for vector in VECTORS:
        if vector['schema'] not in {'prompt_manifest', 'encrypted_result'}:
            continue
        raw = vector['value']
        model = (PromptManifest if vector['schema'] == 'prompt_manifest' else EncryptedResult).model_validate(raw)
        assert canonical_json(model.model_dump(mode='json')) == canonical_json(raw)
        if isinstance(model, EncryptedResult):
            validate_result_digests(model)
            if 'answer_mode' not in raw['manifest']:
                assert model.manifest.answer_mode == 'grounded'
                assert b'answer_mode' not in result_aad(model)


@pytest.mark.parametrize('field,value', [('no_evidence_reason', 'timeout'), ('no_evidence_reason', 'not_authorized'),
    ('no_evidence_reason', 'index_not_ready'), ('no_evidence_reason', 'policy_error'), ('no_evidence_reason', 'revoked'),
    ('no_evidence_reason', None), ('decision_policy_version', None), ('decision_policy_version', 'unknown'), ('course_id', None)])
def test_error_denial_unknown_policy_and_missing_course_are_never_general_reasons(field, value):
    raw = general_manifest(); raw[field] = value
    with pytest.raises(ValidationError): PromptManifest.model_validate(raw)


@pytest.mark.parametrize('kind', ['chunk', 'neighbor', 'history', 'summary', 'image'])
def test_general_forbids_every_nonquestion_dependency(kind):
    raw = general_manifest()
    raw['dependencies'].append({**raw['dependencies'][0], 'dependency_id': 'foreign', 'kind': kind})
    with pytest.raises(ValidationError): PromptManifest.model_validate(raw)


def test_general_citations_field_and_client_chosen_mode_are_refused():
    raw = general_manifest(); raw['citations'] = ['invented']
    with pytest.raises(ValidationError): PromptManifest.model_validate(raw)
    for field, value in [('answer_mode', 'general'), ('no_evidence_reason', 'course_no_resources'), ('general_answer_policy', 'general-v1')]:
        with pytest.raises(ValidationError): ClientSubmission(question='test', course_id='course-a', **{field: value})


def test_empty_scope_stays_denied_and_course_only_variant_requires_negotiation():
    with pytest.raises(ValidationError): ScopeSnapshot(contract='lms-access-v1', policy_version='1', checked_at_ms=1, allowed=[])
    with pytest.raises(ValidationError): TupleFilter(site='university.invalid', owner_pseudonym='owner', any_of=[])
    job = deepcopy(next(v['value']['events'][0]['job'] for v in VECTORS if v['schema'] == 'control_request'
                        and v['value']['events'][0].get('job', {}).get('scope', {}).get('contract') == 'course-question-v1'))
    JobEnvelope.model_validate(job)
    job.pop('general_answer_policy')
    with pytest.raises(ValidationError): JobEnvelope.model_validate(job)


def test_general_reason_and_mode_are_authenticated_by_hash_and_aad():
    raw = next(v['value'] for v in VECTORS if v['schema'] == 'encrypted_result' and v['value']['manifest'].get('answer_mode') == 'general')
    original = EncryptedResult.model_validate(raw)
    changed_manifest = original.manifest.model_copy(update={'no_evidence_reason': 'course_no_resources'})
    assert dependency_hash(original.manifest) != dependency_hash(changed_manifest)
    changed = original.model_copy(update={'manifest': changed_manifest, 'dependency_hash': dependency_hash(changed_manifest)})
    assert result_aad(original) != result_aad(changed)
    import base64
    with pytest.raises(InvalidTag):
        AESGCM(bytes(range(32))).decrypt(base64.b64decode(original.nonce_b64), base64.b64decode(original.ciphertext_b64), result_aad(changed))


@pytest.mark.parametrize('status', ['ready', 'searching', 'generating'])
def test_backend_cannot_claim_ready_or_send_unsequenced_new_phases(status):
    with pytest.raises(ValidationError):
        JobStatus(event_id='event', binding=general_manifest()['binding'], status=status)


def test_template_pin_vectors_match_runner_gateway_and_bridge():
    from contracts.assistant_v2 import models
    from scr.gpu_modal.gateway import assistant_v2 as gateway
    from scr.runner.prompt import TEMPLATE_DIGEST, TEMPLATE_VERSION, assemble
    vectors = json.loads((Path(__file__).resolve().parents[3] / 'contracts/assistant_v2/vectors/template_pins.json').read_text())
    for vector in vectors:
        mode, version, expected = (vector[k] for k in ('answer_mode', 'template_version', 'template_digest'))
        prefix = 'GENERAL' if mode == 'general' else 'GROUNDED'
        assert version == getattr(models, prefix + '_TEMPLATE_VERSION')
        assert expected == getattr(models, prefix + '_TEMPLATE_DIGEST')
        if mode == 'general':
            assert (version, expected) == (gateway.GENERAL_TEMPLATE_VERSION, gateway.GENERAL_TEMPLATE_DIGEST)
        else:
            assert (version, expected) == (TEMPLATE_VERSION, TEMPLATE_DIGEST)
            assert (version, expected) == (gateway.GROUNDED_TEMPLATE_VERSION, gateway.GROUNDED_TEMPLATE_DIGEST)
        prompt = assemble('TEST question', {} if mode == 'general' else {'chunk-a': b'TEST chunk'},
                          [] if mode == 'general' else ['chunk-a'], answer_mode=mode, template_version=version)
        assert prompt.startswith(getattr(models, prefix + '_TEMPLATE'))
