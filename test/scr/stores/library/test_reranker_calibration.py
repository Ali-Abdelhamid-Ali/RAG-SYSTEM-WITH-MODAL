import json
from hashlib import sha256
import pytest
from scr.stores.library.reranker_calibration import load_reranker_calibration
from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION


def _configure(tmp_path, monkeypatch, **changes):
    evidence = tmp_path / 'evidence.json'
    from math import exp
    from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as EMBEDDING_REVISION
    candidates = [dict(resource_id='11111111-1111-1111-1111-111111111111', version_id='22222222-2222-2222-2222-222222222222', chunk_index=i, source_page_anchor_id=f'synthetic:p{i+1}', text_sha256=str(i+1)*64, relevant=(i==0)) for i in range(2)]
    dataset = dict(format='reranker-development-labels-v1', split='development', review_status='reviewed_development_labels', cases=[dict(id='synthetic-dev-1', prompt_sha256='b'*64, candidates=candidates)])
    dataset_path=tmp_path/'development.json';dataset_path.write_text(json.dumps(dataset))
    dataset_hash=sha256(dataset_path.read_bytes()).hexdigest()
    scores=[dict(**{k:v for k,v in c.items() if k!='relevant'},raw_score=raw,relevance=1/(1+exp(-raw))) for c,raw in zip(candidates,[2.0,-2.0])]
    evidence.write_text(json.dumps(dict(format='reranker-development-evidence-v2', split='development', development_dataset_sha256=dataset_hash, embedding_revision=EMBEDDING_REVISION, model_revision=MODEL_REVISION, transform='sigmoid-v1', rerank_query_construction='bare-question-v1', cases=[dict(id='synthetic-dev-1',prompt_sha256='b'*64,rerank_prompt_sha256='c'*64,candidates=scores)])))
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_DATASET_PATH',str(dataset_path))
    value = dict(format='reranker-calibration-v3', model_revision=MODEL_REVISION,
                 transform='sigmoid-v1', version='synthetic-dev-v1', min_relevance=0.5,
                 evidence_sha256=sha256(evidence.read_bytes()).hexdigest(),
                 development_dataset_sha256=dataset_hash, split='development',
                 rerank_query_construction='bare-question-v1')
    value.update(changes)
    path = tmp_path / 'calibration.json'
    path.write_text(json.dumps(value))
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_ENABLED', 'true')
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_PATH', str(path))
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256', sha256(path.read_bytes()).hexdigest())
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_EVIDENCE_PATH', str(evidence))
    return path, evidence


def test_disabled_gate_never_reads_artifacts(monkeypatch):
    monkeypatch.delenv('RAVEN_LIBRARY_RERANK_CALIBRATION_ENABLED', raising=False)
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_PATH', '/missing')
    assert load_reranker_calibration() is None


def test_pinned_artifact_load_and_evidence_tamper(tmp_path, monkeypatch):
    path, evidence = _configure(tmp_path, monkeypatch)
    result = load_reranker_calibration()
    assert result.min_relevance == 0.5 and result.version == 'synthetic-dev-v1'
    evidence.write_text('changed')
    with pytest.raises(ValueError, match='evidence hash'):
        load_reranker_calibration()


@pytest.mark.parametrize('changes', [dict(split='held_out'), dict(model_revision='wrong'),
    dict(transform='min-max'), dict(min_relevance=True), dict(min_relevance=-0.1),
    dict(min_relevance=float('nan')), dict(development_dataset_sha256='bad')])
def test_incompatible_or_invalid_calibration_is_rejected(tmp_path, monkeypatch, changes):
    _configure(tmp_path, monkeypatch, **changes)
    with pytest.raises(ValueError, match='provenance|artifact is unavailable'):
        load_reranker_calibration()


def test_modified_artifact_is_rejected_before_threshold_use(tmp_path, monkeypatch):
    path, _ = _configure(tmp_path, monkeypatch)
    path.write_text(path.read_text()+' ')
    with pytest.raises(ValueError, match='artifact hash'):
        load_reranker_calibration()


def test_hash_pinned_opaque_evidence_cannot_authorize_a_production_threshold(tmp_path, monkeypatch):
    path,evidence = _configure(tmp_path, monkeypatch)
    evidence.write_text('{"synthetic":true}')
    _repin(path,evidence,monkeypatch)
    with pytest.raises(ValueError, match='evidence'):
        load_reranker_calibration()


def _repin(path,evidence,monkeypatch):
    artifact=json.loads(path.read_text());artifact['evidence_sha256']=sha256(evidence.read_bytes()).hexdigest()
    path.write_text(json.dumps(artifact));monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256',sha256(path.read_bytes()).hexdigest())


@pytest.mark.parametrize('fault',['overlap','revision','transform','case','duplicate','identity','text','sigmoid','bool','huge','missing_candidate','dataset_tamper','dataset_missing','duplicate_json','legacy'])
def test_structured_development_evidence_fails_closed(tmp_path,monkeypatch,fault):
    from math import exp
    path,evidence=_configure(tmp_path,monkeypatch)
    data=json.loads(evidence.read_text());c=data['cases'][0]['candidates'][0]
    if fault=='overlap':c.update(raw_score=-3.,relevance=1/(1+exp(3.)))
    elif fault=='revision':data['model_revision']='wrong'
    elif fault=='transform':data['transform']='probability'
    elif fault=='case':data['cases'][0]['id']='unknown'
    elif fault=='duplicate':data['cases'][0]['candidates'].append(dict(c))
    elif fault=='identity':c['chunk_index']=True
    elif fault=='text':c['text_sha256']='f'*64
    elif fault=='sigmoid':c['relevance']=.7
    elif fault=='bool':c['raw_score']=True
    elif fault=='huge':c['raw_score']=10**1000
    elif fault=='missing_candidate':data['cases'][0]['candidates'].pop()
    elif fault=='dataset_tamper':(tmp_path/'development.json').write_text('{}')
    elif fault=='dataset_missing':monkeypatch.delenv('RAVEN_LIBRARY_RERANK_CALIBRATION_DATASET_PATH')
    evidence.write_text(json.dumps(data))
    if fault=='duplicate_json':evidence.write_text(evidence.read_text().replace('"split": "development"','"split": "development", "split": "development"'))
    _repin(path,evidence,monkeypatch)
    if fault=='legacy':
        a=json.loads(path.read_text());a['format']='reranker-calibration-v1';path.write_text(json.dumps(a));monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256',sha256(path.read_bytes()).hexdigest())
    if fault=='legacy':
        # Pinned by message: the v1 refusal runs before the shape check, so a
        # generic ValueError would also pass if that branch were removed.
        with pytest.raises(ValueError,match='legacy opaque evidence is refused; re-derive under v3'):load_reranker_calibration()
        return
    with pytest.raises(ValueError):load_reranker_calibration()


def test_enabled_policy_receipt_binds_exact_dataset_and_evidence(tmp_path,monkeypatch):
    path,evidence=_configure(tmp_path,monkeypatch)
    policy=load_reranker_calibration()
    assert policy.evidence_sha256==sha256(evidence.read_bytes()).hexdigest()
    assert policy.development_dataset_sha256==sha256((tmp_path/'development.json').read_bytes()).hexdigest()


def test_disabled_legacy_artifact_remains_unread(tmp_path,monkeypatch):
    _configure(tmp_path,monkeypatch,format='reranker-calibration-v1')
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_ENABLED','false')
    monkeypatch.setattr('pathlib.Path.read_bytes',lambda *a:pytest.fail('disabled gate read a file'))
    assert load_reranker_calibration() is None


def test_runtime_policy_binds_verified_calibration_bytes_and_fails_before_activation(tmp_path,monkeypatch):
    from scr.integrations.raven_job_service import native_library_runtime_policy_evidence
    path,evidence=_configure(tmp_path,monkeypatch)
    for feature in ['LOCAL_QUERY','HYBRID','NEIGHBORS','DIVERSITY','QUERY_REWRITE','DENSE_CALIBRATION']:
        monkeypatch.setenv('RAVEN_LIBRARY_'+feature+'_ENABLED','false')
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_ENABLED','true')
    receipt=native_library_runtime_policy_evidence()['reranker_calibration']
    assert receipt['format']=='reranker-calibration-v3'
    assert native_library_runtime_policy_evidence()['rerank']['query_construction']=='bare-question-v1'
    assert receipt['evidence_sha256']==sha256(evidence.read_bytes()).hexdigest()
    assert receipt['development_dataset_sha256']==sha256((tmp_path/'development.json').read_bytes()).hexdigest()
    assert str(tmp_path) not in repr(receipt)
    (tmp_path/'development.json').write_text('{}')
    with pytest.raises(ValueError,match='dataset'):
        native_library_runtime_policy_evidence()


def test_v2_calibration_is_refused_as_predating_bare_question_reranking(tmp_path, monkeypatch):
    """M9.7: v2 thresholds were derived on the labelled search query."""
    path, _ = _configure(tmp_path, monkeypatch)
    assert load_reranker_calibration().version == 'synthetic-dev-v1'
    for artifact_change in (
        # A genuine v2 artifact: v2 format and the v2 key set.
        lambda a: (a.update(format='reranker-calibration-v2'), a.pop('rerank_query_construction')),
        # A v2 artifact that grew the new key is still a v2 artifact.
        lambda a: a.update(format='reranker-calibration-v2'),
    ):
        _configure(tmp_path, monkeypatch)
        artifact = json.loads(path.read_text())
        artifact_change(artifact)
        path.write_text(json.dumps(artifact))
        monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256', sha256(path.read_bytes()).hexdigest())
        with pytest.raises(ValueError, match='v2 scores predate bare-question reranking'):
            load_reranker_calibration()


def test_v1_calibration_is_refused_by_name_before_the_shape_check(tmp_path, monkeypatch):
    """A v1 artifact refuses as legacy whatever its keys (v1 shape, v2 shape, v3 shape)."""
    path, _ = _configure(tmp_path, monkeypatch)
    assert load_reranker_calibration().version == 'synthetic-dev-v1'
    for artifact_change in (
        # v3 key set, v1 format.
        lambda a: a.update(format='reranker-calibration-v1'),
        # v2 key set, v1 format.
        lambda a: (a.update(format='reranker-calibration-v1'), a.pop('rerank_query_construction')),
        # An opaque v1 artifact with none of the later keys.
        lambda a: (a.clear(), a.update(format='reranker-calibration-v1', evidence_sha256='a' * 64)),
    ):
        _configure(tmp_path, monkeypatch)
        artifact = json.loads(path.read_text())
        artifact_change(artifact)
        path.write_text(json.dumps(artifact))
        monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256', sha256(path.read_bytes()).hexdigest())
        with pytest.raises(ValueError, match='legacy opaque evidence is refused; re-derive under v3'):
            load_reranker_calibration()


@pytest.mark.parametrize('construction', ['labelled-search-query-v0', '', None, 'BARE-QUESTION-V1'])
def test_v3_calibration_with_another_query_construction_is_refused(tmp_path, monkeypatch, construction):
    _configure(tmp_path, monkeypatch, rerank_query_construction=construction)
    with pytest.raises(ValueError, match='provenance is invalid'):
        load_reranker_calibration()


def test_v3_calibration_without_the_query_construction_key_is_refused(tmp_path, monkeypatch):
    path, _ = _configure(tmp_path, monkeypatch)
    artifact = json.loads(path.read_text())
    artifact.pop('rerank_query_construction')
    path.write_text(json.dumps(artifact))
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256', sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match='shape is invalid'):
        load_reranker_calibration()


def _rewrite_evidence(path, evidence, monkeypatch, change):
    data = json.loads(evidence.read_text())
    change(data)
    evidence.write_text(json.dumps(data))
    _repin(path, evidence, monkeypatch)


def _pre_m97_evidence(data):
    """The exact pre-M9.7 evidence shape: v1, no construction, no rerank hash."""
    data['format'] = 'reranker-development-evidence-v1'
    data.pop('rerank_query_construction')
    for case in data['cases']:
        case.pop('rerank_prompt_sha256')


@pytest.mark.parametrize('change', [
    # Unchanged pre-M9.7 evidence under a v3 artifact.
    _pre_m97_evidence,
    # v1 evidence that grew the new keys is still v1 evidence.
    lambda data: data.update(format='reranker-development-evidence-v1'),
], ids=['pre_m97_shape', 'v1_with_new_keys'])
def test_v3_artifact_over_v1_evidence_is_refused_by_name(tmp_path, monkeypatch, change):
    """M9.7 review: the threshold is set by the evidence, so the evidence must
    name the rerank construction itself; a v3 label on the artifact alone is not
    enough.  Pinned by message: the v1 refusal runs before the shape check."""
    path, evidence = _configure(tmp_path, monkeypatch)
    assert load_reranker_calibration().version == 'synthetic-dev-v1'
    _rewrite_evidence(path, evidence, monkeypatch, change)
    with pytest.raises(ValueError, match='evidence v1 predates bare-question reranking'):
        load_reranker_calibration()


@pytest.mark.parametrize('change', [
    lambda data: data.pop('rerank_query_construction'),
    lambda data: data.update(rerank_query_construction='labelled-search-query-v0'),
    lambda data: data.update(rerank_query_construction=None),
    lambda data: data.update(rerank_query_construction='BARE-QUESTION-V1'),
    lambda data: data.update(format='reranker-development-evidence-v3'),
], ids=['no_construction', 'other_construction', 'null_construction', 'case_folded', 'unknown_format'])
def test_evidence_without_the_bare_question_construction_is_refused(tmp_path, monkeypatch, change):
    path, evidence = _configure(tmp_path, monkeypatch)
    _rewrite_evidence(path, evidence, monkeypatch, change)
    with pytest.raises(ValueError, match='development evidence provenance is invalid'):
        load_reranker_calibration()


@pytest.mark.parametrize('change', [
    lambda data: data['cases'][0].pop('rerank_prompt_sha256'),
    lambda data: data['cases'][0].update(rerank_prompt_sha256='not-a-digest'),
    lambda data: data['cases'][0].update(rerank_prompt_sha256=None),
    lambda data: data['cases'][0].update(rerank_prompt_sha256='C' * 64),
], ids=['missing', 'not_hex', 'null', 'upper_case'])
def test_evidence_case_without_a_rerank_query_hash_is_refused(tmp_path, monkeypatch, change):
    path, evidence = _configure(tmp_path, monkeypatch)
    _rewrite_evidence(path, evidence, monkeypatch, change)
    with pytest.raises(ValueError, match='evidence cases are invalid'):
        load_reranker_calibration()


def test_labels_dataset_keeps_its_v1_case_shape(tmp_path, monkeypatch):
    """Labels name the question, not the reranker text: a rerank hash there is refused."""
    path, evidence = _configure(tmp_path, monkeypatch)
    dataset_path = tmp_path / 'development.json'
    dataset = json.loads(dataset_path.read_text())
    dataset['cases'][0]['rerank_prompt_sha256'] = 'c' * 64
    dataset_path.write_text(json.dumps(dataset))
    data = json.loads(evidence.read_text())
    data['development_dataset_sha256'] = sha256(dataset_path.read_bytes()).hexdigest()
    evidence.write_text(json.dumps(data))
    artifact = json.loads(path.read_text())
    artifact.update(development_dataset_sha256=data['development_dataset_sha256'], evidence_sha256=sha256(evidence.read_bytes()).hexdigest())
    path.write_text(json.dumps(artifact))
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256', sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match='evidence cases are invalid'):
        load_reranker_calibration()
