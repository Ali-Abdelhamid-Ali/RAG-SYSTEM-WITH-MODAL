"""``tools/evaluate_chunk_reranking.py``: cache-only reranker replay and calibration proposals.

Mirror of the tool (``test/inventory/non_rag_inventory.py``'s 1:1 rule).  The
rerank-cache, signed-capture CLI and calibration-proposal tests moved here
unchanged from ``test_evaluate_semantic_chunking.py`` on 2026-10-06; the
helpers ``_load`` and ``_signed_capture_payload`` they share with the semantic
chunking tests stay there and are imported.  Nothing here dispatches a model:
the tool is cache-only by construction and these tests use ``tmp_path`` caches.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from test.tools.test_evaluate_semantic_chunking import _load, _signed_capture_payload


def test_rerank_cache_is_fail_closed_and_marks_non_end_to_end_evidence() -> None:
    module = _load("rerank_eval_cache", "evaluate_chunk_reranking.py")
    body = {"model": "bge-reranker-v2-m3", "query": "q", "documents": ["d"]}

    with pytest.raises(RuntimeError, match="does not dispatch"):
        module._cached_rerank({}, body)

    baseline = {"name": "recursive", "metrics": {"held_out": {"recall_at_5": 1.0, "mrr": 0.8}}}
    selected = {"name": "semantic", "metrics": {"held_out": {"recall_at_5": 6 / 7, "mrr": 0.5}}}
    result = module._held_out_comparison(baseline=baseline, selected=selected)
    assert result["promotion_status"] == "not_supported_by_held_out_evidence"
    assert result["end_to_end_retrieval_rerank"].startswith("not_measured:")



def test_existing_rerank_cli_validates_capture_without_replay_or_dispatch(monkeypatch, tmp_path: Path, capsys) -> None:
    semantic = _load("semantic_chunk_eval_capture_cli_source", "evaluate_semantic_chunking.py")
    rerank = _load("rerank_eval_capture_cli", "evaluate_chunk_reranking.py")
    question = {"prompt": "In the myopia fact sheet, which objects appear clearly and which are blurry?", "context": []}
    query = rerank.evaluation_query(question, mode="runtime_parity")
    rerank_query = rerank.evaluation_rerank_query(question, mode="runtime_parity")
    assert rerank_query == question["prompt"] and query == "user: " + question["prompt"]
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(_signed_capture_payload(semantic, query=query, rerank_query=rerank_query)))
    # Validation-only capture must not touch the historical replay cache.
    monkeypatch.setattr(rerank, "CACHE", tmp_path / "empty-cache")
    monkeypatch.setattr(sys, "argv", [
        "evaluate_chunk_reranking.py", "--signed-capture", str(path),
        "--capture-question-id", "oph-v1-013", "--query-mode", "runtime_parity",
    ])

    rerank.main()

    output = json.loads(capsys.readouterr().out)
    assert output["attestation"] == "structurally_validated_untrusted_capture_metadata"
    assert output["candidate_count"] == 1
    assert output["rerank_query_sha256"] == semantic.sha256(rerank_query.encode()).hexdigest()


def test_calibration_proposal_refuses_unreviewed_or_validation_inputs(tmp_path):
    module = _load('rerank_calibration_proposal', 'evaluate_chunk_reranking.py')
    dataset = tmp_path / 'labels.json'
    evidence = tmp_path / 'scores.json'
    dataset.write_text(json.dumps({'format': 'reranker-development-labels-v1', 'split': 'validation',
                                   'review_status': 'reviewed_development_labels', 'cases': []}))
    evidence.write_text('{}')
    with pytest.raises(ValueError):
        module.propose_calibration(dataset_path=dataset, evidence_path=evidence,
                                   captures={}, questions={}, expected_policy_sha256='a'*64)


def _calibration_fixture(tmp_path):
    from hashlib import sha256
    from math import exp
    from tools import evaluate_semantic_chunking as semantic
    question = {'id': 'synthetic-dev', 'split': 'development', 'prompt': 'Synthetic development question', 'context': []}
    query = semantic.evaluation_query(question, mode='runtime_parity')
    rerank_query = semantic.evaluation_rerank_query(question, mode='runtime_parity')
    capture = _signed_capture_payload(semantic, query=query, rerank_query=rerank_query)
    first = capture['candidates'][0]
    second = dict(first, point_id='33333333-3333-4333-8333-333333333333', chunk_index=1, retrieval_rank=2, text_sha256='c'*64)
    capture['candidates'] = [first, second]
    capture['reranker_scores'] = [{'point_id': row['point_id'], 'raw_score': score} for row, score in zip(capture['candidates'], [2., -2.])]
    identity = lambda c: {k:c[k] for k in ('resource_id','version_id','chunk_index','text_sha256')}
    labels = [dict(**identity(c), source_page_anchor_id=f'synthetic:p{i+1}', relevant=i==0) for i,c in enumerate(capture['candidates'])]
    dataset = {'format':'reranker-development-labels-v1','split':'development','review_status':'reviewed_development_labels',
               'cases':[{'id':question['id'],'prompt_sha256':capture['query_sha256'],'candidates':labels}]}
    dataset_path=tmp_path/'labels.json';dataset_path.write_text(json.dumps(dataset))
    evidence={'format':'reranker-development-evidence-v2','split':'development','development_dataset_sha256':sha256(dataset_path.read_bytes()).hexdigest(),
              'embedding_revision':capture['embedding_revision'],'model_revision':capture['reranker_revision'],'transform':'sigmoid-v1',
              'rerank_query_construction':'bare-question-v1',
              'cases':[{'id':question['id'],'prompt_sha256':capture['query_sha256'],'rerank_prompt_sha256':capture['rerank_query_sha256'],'candidates':[
                  dict(**{k:v for k,v in row.items() if k!='relevant'},raw_score=score,relevance=1/(1+exp(-score))) for row,score in zip(labels,[2.,-2.])]}]}
    evidence_path=tmp_path/'scores.json';evidence_path.write_text(json.dumps(evidence))
    capture_path=tmp_path/'capture.json';capture_path.write_text(json.dumps(capture))
    return dict(dataset_path=dataset_path,evidence_path=evidence_path,captures={question['id']:capture_path},questions={question['id']:question},expected_policy_sha256=first['chunk_policy_sha256'])


def test_calibration_proposal_separates_only_bound_development_and_never_overwrites(tmp_path,monkeypatch):
    module=_load('rerank_proposal_bound','evaluate_chunk_reranking.py')
    args=_calibration_fixture(tmp_path)
    proposal=module.propose_calibration(**args)
    assert proposal['status']=='development_proposal_needs_review'
    assert proposal['max_negative'] < proposal['min_relevance'] <= proposal['min_positive']
    assert proposal['format']!='reranker-calibration-v2'
    # M9.7: a proposal names the reranker query construction its scores used.
    assert proposal["rerank_query_construction"] == "bare-question-v1"
    path=tmp_path/'proposal.json';module._write_calibration_proposal(path,proposal)
    assert path.stat().st_mode & 0o777 == 0o600
    before=path.read_bytes()
    with pytest.raises(FileExistsError):module._write_calibration_proposal(path,proposal)
    assert path.read_bytes()==before
    monkeypatch.setenv('RAVEN_LIBRARY_RERANK_CALIBRATION_PATH',str(tmp_path/'approved.json'))
    with pytest.raises(ValueError,match='approved'):module._write_calibration_proposal(tmp_path/'approved.json',proposal)


@pytest.mark.parametrize('fault',['policy','revision','score','text','duplicate','validation','query','missing_capture','rerank_query','legacy_v1'])
def test_calibration_proposal_rejects_unbound_capture(tmp_path,fault):
    module=_load('rerank_proposal_fault_'+fault,'evaluate_chunk_reranking.py');args=_calibration_fixture(tmp_path)
    capture_path=next(iter(args['captures'].values()));capture=json.loads(capture_path.read_text())
    if fault=='policy':args['expected_policy_sha256']='e'*64
    elif fault=='revision':capture['reranker_revision']='a'*40
    elif fault=='score':capture['reranker_scores'][0]['raw_score']=3.
    elif fault=='text':capture['candidates'][0]['text_sha256']='e'*64
    elif fault=='duplicate':capture['candidates'].append(capture['candidates'][0])
    elif fault=='validation':next(iter(args['questions'].values()))['split']='validation'
    elif fault=='query':next(iter(args['questions'].values()))['prompt']='different'
    elif fault=='missing_capture':args['captures']={}
    elif fault=='rerank_query':capture['rerank_query_sha256']=capture['query_sha256']
    elif fault=='legacy_v1':capture['format']='signed-retrieval-rerank-capture-v1';capture.pop('rerank_query_sha256')
    capture_path.write_text(json.dumps(capture))
    with pytest.raises(ValueError):module.propose_calibration(**args)


@pytest.mark.parametrize('fault,message',[
    # Evidence scored on the labelled search query: its rerank hash is the search hash.
    ('search_query_scores','rerank query hash does not match capture'),
    ('other_rerank_query','rerank query hash does not match capture'),
    ('evidence_v1','evidence v1 predates bare-question reranking'),
    ('no_construction','development evidence provenance is invalid'),
])
def test_calibration_proposal_binds_evidence_to_the_captured_rerank_query(tmp_path,fault,message):
    """M9.7 review: per case, the evidence's rerank hash must be the capture's."""
    module=_load('rerank_proposal_evidence_'+fault,'evaluate_chunk_reranking.py');args=_calibration_fixture(tmp_path)
    assert module.propose_calibration(**args)['status']=='development_proposal_needs_review'
    evidence=json.loads(args['evidence_path'].read_text());case=evidence['cases'][0]
    if fault=='search_query_scores':case['rerank_prompt_sha256']=case['prompt_sha256']
    elif fault=='other_rerank_query':case['rerank_prompt_sha256']='d'*64
    elif fault=='evidence_v1':evidence['format']='reranker-development-evidence-v1'
    elif fault=='no_construction':evidence.pop('rerank_query_construction')
    args['evidence_path'].write_text(json.dumps(evidence))
    with pytest.raises(ValueError,match=message):module.propose_calibration(**args)


def test_calibration_overlap_reports_no_cutoff_or_artifact(tmp_path):
    from math import exp
    module=_load('rerank_proposal_overlap','evaluate_chunk_reranking.py');args=_calibration_fixture(tmp_path)
    evidence=json.loads(args['evidence_path'].read_text())
    evidence['cases'][0]['candidates'][0].update(raw_score=-3.,relevance=1/(1+exp(3)))
    args['evidence_path'].write_text(json.dumps(evidence))
    capture_path=next(iter(args['captures'].values()));capture=json.loads(capture_path.read_text());capture['reranker_scores'][0]['raw_score']=-3.
    capture_path.write_text(json.dumps(capture))
    proposal=module.propose_calibration(**args)
    assert proposal['status']=='unseparable' and 'min_relevance' not in proposal
    with pytest.raises(ValueError,match='unseparable'):module._write_calibration_proposal(tmp_path/'absent.json',proposal)
    assert not (tmp_path/'absent.json').exists()


def test_calibration_cli_early_return_has_no_cache_or_dispatch(tmp_path,monkeypatch,capsys):
    module=_load('rerank_proposal_cli','evaluate_chunk_reranking.py');args=_calibration_fixture(tmp_path)
    root=tmp_path/'root';(root/'test/evaluation').mkdir(parents=True)
    (root/'test/evaluation/ophthalmology_questions.v1.json').write_text(json.dumps({'questions':list(args['questions'].values())}))
    monkeypatch.setattr(module,'ROOT',root);monkeypatch.setattr(module,'CACHE',tmp_path/'nonexistent-cache')
    monkeypatch.setattr(module,'_cached_rerank',lambda *_:pytest.fail('no replay or model dispatch'))
    proposal=tmp_path/'out.json';case,path=next(iter(args['captures'].items()))
    monkeypatch.setattr(sys,'argv',['tool','--calibration-labels',str(args['dataset_path']),'--calibration-evidence',str(args['evidence_path']),
                                  '--calibration-capture',f'{case}={path}','--expected-policy-sha256',args['expected_policy_sha256'],
                                  '--calibration-proposal',str(proposal)])
    module.main()
    assert json.loads(capsys.readouterr().out)['status']=='development_proposal_needs_review'
    assert proposal.exists()


def test_runtime_parity_replay_reranks_on_the_bare_question_construction(tmp_path, monkeypatch, capsys):
    """M9.7: the replay builds ``body["query"]`` from ``evaluation_rerank_query``.

    In ``runtime_parity`` the reranker cache key is the bare question, so a
    cache keyed on the labelled search text fails closed (no dispatch); in
    ``historical_raw`` the key text is the historical query, unchanged.
    """
    from hashlib import sha256
    module = _load('rerank_replay_bare_question', 'evaluate_chunk_reranking.py')
    question = {'id': 'q1', 'split': 'held_out', 'prompt': 'What is myopia?', 'context': [{'role': 'user', 'content': 'Hello.'}],
                'gold_evidence': {'source_page_anchor_id': 'doc:p1', 'quote_anchor': 'Myopia blurs'}}
    root = tmp_path / 'root'; (root / 'test/evaluation').mkdir(parents=True)
    (root / 'test/evaluation/ophthalmology_questions.v1.json').write_text(json.dumps({'questions': [question]}))
    cache = tmp_path / 'cache'; cache.mkdir()
    (cache / 'selected-policy.json').write_text(json.dumps({'name': 'selected'}))
    chunks = [{'text': 'Myopia blurs distant objects.', 'metadata': {'source': 'doc'}}]
    for name in ('recursive_700_200', 'selected'):
        (cache / f'comparison-v3-development-{name}-chunks.json').write_text(json.dumps(chunks))
    seen = []

    def cached(_cache, body):
        seen.append(body['query'])
        key = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        if key not in _cache:
            raise RuntimeError('reranker cache is incomplete; evaluator does not dispatch')
        return [{'index': 0, 'relevance_score': 1.0}]

    labelled = {'model': 'bge-reranker-v2-m3', 'query': 'user: What is myopia?', 'documents': ['Myopia blurs distant objects.']}
    (cache / 'rerank-cache.json').write_text(json.dumps({sha256(json.dumps(labelled, sort_keys=True).encode()).hexdigest(): {}}))
    monkeypatch.setattr(module, 'ROOT', root)
    monkeypatch.setattr(module, 'CACHE', cache)
    monkeypatch.setattr(module, '_cached_rerank', cached)
    monkeypatch.setattr(sys, 'argv', ['tool', '--query-mode', 'runtime_parity', '--output', 'parity.json'])
    with pytest.raises(RuntimeError, match='cache is incomplete'):
        module.main()
    assert seen == ['What is myopia?']

    bare = dict(labelled, query='What is myopia?')
    (cache / 'rerank-cache.json').write_text(json.dumps({sha256(json.dumps(bare, sort_keys=True).encode()).hexdigest(): {}}))
    seen.clear()
    monkeypatch.setattr(sys, 'argv', ['tool', '--query-mode', 'runtime_parity', '--output', 'parity-2.json'])
    module.main()
    assert seen == ['What is myopia?', 'What is myopia?']
    assert all('user:' not in query for query in seen)

    seen.clear()
    monkeypatch.setattr(sys, 'argv', ['tool', '--query-mode', 'historical_raw', '--output', 'historical.json'])
    with pytest.raises(RuntimeError, match='cache is incomplete'):
        module.main()
    assert seen == ['Hello.\nWhat is myopia?'] == [module.evaluation_query(question, mode='historical_raw')]


# --- the tool's own metric and input helpers ----------------------------------


def test_metrics_score_reciprocal_rank_and_recall_and_report_an_empty_split_as_unmeasured() -> None:
    module = _load("rerank_eval_metrics", "evaluate_chunk_reranking.py")
    assert module._metrics([]) == {"n": 0, "mrr": None, "recall_at_1": None, "recall_at_5": None}
    rows = [{"evidence_rank": 1}, {"evidence_rank": 4}, {"evidence_rank": 6}, {"evidence_rank": None}]
    assert module._metrics(rows) == {
        "n": 4,
        "mrr": pytest.approx((1 + 1 / 4 + 1 / 6) / 4),
        "recall_at_1": 0.25,
        "recall_at_5": 0.5,
    }


def test_rows_are_split_into_development_and_held_out_and_never_mixed() -> None:
    module = _load("rerank_eval_split", "evaluate_chunk_reranking.py")
    rows = [
        {"question_id": "d1", "split": "development", "evidence_rank": 1, "anchor_present": True},
        {"question_id": "h1", "split": "held_out", "evidence_rank": None, "anchor_present": False},
        {"question_id": "v1", "split": "validation", "evidence_rank": 1, "anchor_present": True},
    ]
    questions = {"d1": {"language": "en"}, "h1": {"language": "ar"}, "v1": {"language": "en"}}

    result = module._rows_by_split(rows, questions)

    assert set(result) == {"development", "held_out"}
    assert (result["development"]["n"], result["development"]["recall_at_1"]) == (1, 1.0)
    assert (result["held_out"]["n"], result["held_out"]["mrr"]) == (1, 0.0)
    assert result["held_out"]["slices"]["arabic"]["n"] == 1


def test_a_held_out_comparison_without_regression_still_never_activates_a_policy() -> None:
    module = _load("rerank_eval_no_regression", "evaluate_chunk_reranking.py")
    same = {"recall_at_5": 0.9, "mrr": 0.7}
    result = module._held_out_comparison(
        baseline={"name": "recursive", "metrics": {"held_out": same}},
        selected={"name": "semantic", "metrics": {"held_out": dict(same)}},
    )
    assert (result["recall_at_5_regression"], result["mrr_regression"]) == (False, False)
    assert result["promotion_status"] == "no_regression_observed_in_this_replay"
    assert result["activation"] == "never_changed_by_evaluator"


@pytest.mark.parametrize("cached", [
    ["not", "a", "dict"],
    {"model": "another-reranker", "data": []},
    {"model": "bge-reranker-v2-m3", "data": "scores"},
    {"model": "bge-reranker-v2-m3", "data": [{"index": 1, "relevance_score": 0.1}]},
    {"model": "bge-reranker-v2-m3", "data": [{"index": 0, "relevance_score": True}]},
    {"model": "bge-reranker-v2-m3", "data": [{"index": 0, "relevance_score": float("nan")}]},
])
def test_a_cached_rerank_response_must_cover_every_document_with_a_finite_score(cached) -> None:
    from hashlib import sha256

    module = _load("rerank_eval_invalid_cache", "evaluate_chunk_reranking.py")
    body = {"model": "bge-reranker-v2-m3", "query": "q", "documents": ["d"]}
    key = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    with pytest.raises(ValueError, match="cached reranker response is invalid"):
        module._cached_rerank({key: cached}, body)


def test_a_valid_cached_rerank_response_is_returned_in_document_order() -> None:
    from hashlib import sha256

    module = _load("rerank_eval_valid_cache", "evaluate_chunk_reranking.py")
    body = {"model": "bge-reranker-v2-m3", "query": "q", "documents": ["a", "b"]}
    key = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    cached = {"model": "bge-reranker-v2-m3", "data": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": -1}]}
    assert [item["index"] for item in module._cached_rerank({key: cached}, body)] == [0, 1]


def test_bounded_input_reads_up_to_four_mebibytes_and_refuses_more(tmp_path: Path) -> None:
    module = _load("rerank_eval_bounded", "evaluate_chunk_reranking.py")
    limit = 4 * 1024 * 1024
    exact = tmp_path / "exact.json"
    exact.write_bytes(b"x" * limit)
    assert len(module._bounded_input(exact)) == limit
    over = tmp_path / "over.json"
    over.write_bytes(b"x" * (limit + 1))
    with pytest.raises(ValueError, match="offline size limit"):
        module._bounded_input(over)


@pytest.mark.parametrize("extra", [
    [],
    ["--contextual"],
    ["--signed-capture", "capture.json"],
])
def test_calibration_mode_refuses_partial_or_combined_arguments_before_reading_anything(
    tmp_path: Path, monkeypatch, extra: list[str],
) -> None:
    module = _load("rerank_eval_cli_refusal", "evaluate_chunk_reranking.py")
    monkeypatch.setattr(module, "ROOT", tmp_path / "absent-root")
    monkeypatch.setattr(module, "CACHE", tmp_path / "absent-cache")
    monkeypatch.setattr(module, "propose_calibration", lambda **_: pytest.fail("no proposal on refused arguments"))
    argv = ["tool", "--calibration-labels", str(tmp_path / "labels.json")]
    if extra:
        argv += ["--calibration-evidence", "e.json", "--calibration-capture", "c=p.json",
                 "--expected-policy-sha256", "a" * 64, "--calibration-proposal", "out.json", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exit_:
        module.main()
    assert exit_.value.code == 2


def test_calibration_capture_bindings_must_be_unique_case_id_path_pairs(tmp_path: Path, monkeypatch) -> None:
    module = _load("rerank_eval_cli_bindings", "evaluate_chunk_reranking.py")
    monkeypatch.setattr(module, "propose_calibration", lambda **_: pytest.fail("no proposal on refused bindings"))
    base = ["tool", "--calibration-labels", "l.json", "--calibration-evidence", "e.json",
            "--expected-policy-sha256", "a" * 64, "--calibration-proposal", str(tmp_path / "out.json")]
    for bindings in (["no-separator"], ["=path.json"], ["case="], ["case=a.json", "case=b.json"]):
        monkeypatch.setattr(sys, "argv", base + [arg for binding in bindings for arg in ("--calibration-capture", binding)])
        with pytest.raises(SystemExit):
            module.main()
