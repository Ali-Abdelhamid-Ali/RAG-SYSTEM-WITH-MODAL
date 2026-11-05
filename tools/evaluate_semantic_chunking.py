"""Public NEI-fixture chunk comparison, with real BGE vectors cached locally.

Run with PYTHONPATH=. .venv/bin/python tools/evaluate_semantic_chunking.py --offline.

This evaluator is a cache-only replay. It does not start containers, dispatch
models, write Qdrant/SQL, or alter active versions. A prior direct bearer
Gateway diagnostic path was not an authorized application route, so cache
misses now fail closed rather than sending a model request.
"""
from __future__ import annotations
import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib.metadata import version as package_version
from uuid import UUID
import json
import math
from pathlib import Path
import time

from tokenizers import Tokenizer
from scr.stores.documents.chunker import LangChainDocumentChunker
from scr.stores.documents.semantic_chunker import SemanticDocumentChunker, SemanticChunkPolicy
from scr.stores.documents.extraction import load_pdf_documents
from scr.stores.documents.pdf_quality_policy import pdf_extraction_quality_policy_evidence
from scr.stores.library.retrieval_context import RERANK_QUERY_CONSTRUCTION, build_native_rerank_query, build_native_retrieval_query
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
from scr.gpu_modal.bge_reranker_v2_m3_inference.model_provenance import MODEL_REVISION as RERANKER_MODEL_REVISION

ROOT=Path(__file__).resolve().parents[1]
CACHE=ROOT/'.cache/semantic-chunking'

SEMANTIC_ALGORITHM = "langchain-experimental-semantic-v1"
SEMANTIC_PACKAGE_VERSION = "0.4.2"


@dataclass(frozen=True)
class SentenceBaselinePolicy:
    max_tokens: int
    algorithm: str = "sentence-recursive-exact-token-baseline-v1"


def split_sentence_baseline(documents, *, policy, token_count):
    """Explicit nonsemantic baseline; distinct from historical custom grouping."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    return RecursiveCharacterTextSplitter(
        chunk_size=policy.max_tokens, chunk_overlap=0, length_function=token_count,
        separators=[r"(?<=[.?!])\s+", r"\s+", ""],
        is_separator_regex=True, keep_separator=True, strip_whitespace=False,
    ).split_documents(documents)


def development_policies():
    return (
        [('recursive_700_200', None)]
        + [(f'sentence_recursive_{size}', SentenceBaselinePolicy(size)) for size in (192, 256, 384)]
        + [(f'semantic_{size}_percentile_{percentile}', SemanticChunkPolicy(
            max_tokens=size, min_tokens=64, breakpoint_threshold_type='percentile',
            breakpoint_threshold_amount=percentile, buffer_size=1))
           for size in (192, 256, 384) for percentile in (90, 95, 97)]
    )


def load_selected_policy(path):
    selected = json.loads(path.read_text())
    if (not isinstance(selected, dict)
            or selected.get('algorithm') != SEMANTIC_ALGORITHM
            or selected.get('langchain_experimental_version') != SEMANTIC_PACKAGE_VERSION):
        raise ValueError('selected policy belongs to a different algorithm/version; re-evaluate without overwriting historical evidence')
    if not isinstance(selected.get('name'), str) or not selected['name'].startswith('semantic_'):
        raise ValueError('selected policy requires a semantic name')
    try:
        policy = SemanticChunkPolicy(**selected['policy'])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('selected policy schema is incompatible; re-evaluate') from error
    return selected, policy


def canonical(t): return ' '.join(t.split()).casefold()


_QUERY_MODES = ("historical_raw", "runtime_parity")


def replay_evaluation_status(*, contextual: bool, query_mode: str) -> str:
    """Name only the comparison boundary this cache replay actually reaches."""
    if contextual:
        return "exploratory_after_held_out_exposure"
    if query_mode == "historical_raw":
        return "historical_regression_replay"
    if query_mode == "runtime_parity":
        return "runtime_query_construction_replay"
    raise ValueError("evaluation query mode is invalid")


def evaluation_query(question, *, mode: str) -> str:
    """Build a documented historical or production-parity retrieval query.

    Historical cache keys used raw context content followed by the prompt. That
    remains reproducible but is not a production-quality comparison. The
    runtime-parity path delegates to the actual library builder; a missing
    corresponding vector cache entry fails closed.
    """
    if mode not in _QUERY_MODES:
        raise ValueError("evaluation query mode is invalid")
    prompt = question.get("prompt")
    context = question.get("context", [])
    if not isinstance(prompt, str) or not isinstance(context, list):
        raise ValueError("frozen evaluation question is invalid")
    if mode == "historical_raw":
        messages = []
        for message in context:
            if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                raise ValueError("frozen evaluation context is invalid")
            messages.append(message["content"])
        return "\n".join([*messages, prompt])
    prior_messages = []
    for message in context:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"} or not isinstance(message.get("content"), str):
            raise ValueError("frozen evaluation context is invalid")
        prior_messages.append((message["role"], message["content"]))
    # A frozen question with an earlier student turn is a follow-up by
    # construction (in production the turn analysis decides, plan C1).
    follow_up = any(role == "user" for role, _content in prior_messages)
    return build_native_retrieval_query(question=prompt, prior_messages=tuple(prior_messages), follow_up=follow_up)


def evaluation_rerank_query(question, *, mode: str) -> str:
    """Build the text the reranker scores for one frozen question.

    ``historical_raw`` returns exactly ``evaluation_query(historical_raw)``, so
    historical reranker cache keys are unchanged.  ``runtime_parity`` delegates
    to the production ``build_native_rerank_query`` (M9.7): the bare question,
    or the unlabelled follow-up anchor before it -- never the search labels.
    """
    if mode not in _QUERY_MODES:
        raise ValueError("evaluation query mode is invalid")
    if mode == "historical_raw":
        return evaluation_query(question, mode="historical_raw")
    prompt = question.get("prompt")
    context = question.get("context", [])
    if not isinstance(prompt, str) or not isinstance(context, list):
        raise ValueError("frozen evaluation question is invalid")
    prior_messages = []
    for message in context:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"} or not isinstance(message.get("content"), str):
            raise ValueError("frozen evaluation context is invalid")
        prior_messages.append((message["role"], message["content"]))
    follow_up = any(role == "user" for role, _content in prior_messages)
    return build_native_rerank_query(question=prompt, prior_messages=tuple(prior_messages), follow_up=follow_up)


_SIGNED_CAPTURE_FORMAT = "signed-retrieval-rerank-capture-v2"
_LEGACY_SIGNED_CAPTURE_FORMAT = "signed-retrieval-rerank-capture-v1"
_HEX64 = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class SignedRetrievalCandidate:
    point_id: UUID
    resource_id: UUID
    version_id: UUID
    chunk_index: int
    retrieval_rank: int
    extraction_manifest_sha256: str
    chunk_policy_sha256: str
    text_sha256: str


@dataclass(frozen=True)
class SignedRetrievalRerankCapture:
    query_sha256: str
    rerank_query_sha256: str
    embedding_revision: str
    reranker_revision: str
    candidates: tuple[SignedRetrievalCandidate, ...]
    raw_reranker_scores: tuple[tuple[UUID, float], ...]


def _hex_digest(value: object, *, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(character not in _HEX64 for character in value):
        raise ValueError(f"signed capture {field} is invalid")
    return value


def _capture_uuid(value: object, *, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValueError(f"signed capture {field} is invalid")
    try:
        return UUID(value)
    except ValueError:
        raise ValueError(f"signed capture {field} is invalid") from None


def load_signed_retrieval_rerank_capture(path: Path, *, query: str, rerank_query: str) -> SignedRetrievalRerankCapture:
    """Validate one future signed-route capture without treating it as attested.

    The capture deliberately contains hashes and opaque IDs only. Structural
    validation binds a replay to the actual production query construction and
    pinned revisions, but cannot prove how an external capture was obtained;
    callers must report it as untrusted metadata until a signed-route run is
    independently evidenced.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError("signed capture is unavailable") from error
    # v1 scores were taken on the labelled search query; the reranker now
    # reads the bare question (M9.7), so a v1 capture cannot be replayed.
    if isinstance(payload, dict) and payload.get("format") == _LEGACY_SIGNED_CAPTURE_FORMAT:
        raise ValueError("signed capture predates bare-question reranking; re-capture")
    if not isinstance(payload, dict) or set(payload) != {
        "format", "query_mode", "query_sha256", "rerank_query_sha256", "embedding_revision", "reranker_revision",
        "candidates", "reranker_scores",
    }:
        raise ValueError("signed capture shape is invalid")
    if payload["format"] != _SIGNED_CAPTURE_FORMAT or payload["query_mode"] != "runtime_parity":
        raise ValueError("signed capture provenance is invalid")
    query_digest = _hex_digest(payload["query_sha256"], field="query hash")
    if query_digest != sha256(query.encode("utf-8")).hexdigest():
        raise ValueError("signed capture query does not match runtime construction")
    rerank_query_digest = _hex_digest(payload["rerank_query_sha256"], field="rerank query hash")
    if rerank_query_digest != sha256(rerank_query.encode("utf-8")).hexdigest():
        raise ValueError("signed capture rerank query does not match runtime construction")
    if payload["embedding_revision"] != MODEL_REVISION or payload["reranker_revision"] != RERANKER_MODEL_REVISION:
        raise ValueError("signed capture model revision does not match runtime")
    candidates_raw = payload["candidates"]
    scores_raw = payload["reranker_scores"]
    if not isinstance(candidates_raw, list) or not 1 <= len(candidates_raw) <= 50 or not isinstance(scores_raw, list):
        raise ValueError("signed capture candidate set is invalid")
    candidates = []
    point_ids = set()
    semantic_identities = set()
    for expected_rank, candidate in enumerate(candidates_raw, start=1):
        if not isinstance(candidate, dict) or set(candidate) != {
            "point_id", "resource_id", "version_id", "chunk_index", "retrieval_rank", "extraction_manifest_sha256", "chunk_policy_sha256", "text_sha256",
        }:
            raise ValueError("signed capture candidate is invalid")
        point_id = _capture_uuid(candidate["point_id"], field="point ID")
        if point_id in point_ids:
            raise ValueError("signed capture contains duplicate candidate IDs")
        if (type(candidate["chunk_index"]) is not int or candidate["chunk_index"] < 0
                or type(candidate["retrieval_rank"]) is not int or candidate["retrieval_rank"] != expected_rank):
            raise ValueError("signed capture candidate rank is invalid")
        resource_id = _capture_uuid(candidate["resource_id"], field="resource ID")
        version_id = _capture_uuid(candidate["version_id"], field="version ID")
        identity = (resource_id, version_id, candidate["chunk_index"])
        if identity in semantic_identities:
            raise ValueError("signed capture contains duplicate candidate identity")
        point_ids.add(point_id)
        semantic_identities.add(identity)
        candidates.append(SignedRetrievalCandidate(
            point_id=point_id,
            resource_id=resource_id,
            version_id=version_id,
            chunk_index=candidate["chunk_index"], retrieval_rank=expected_rank,
            extraction_manifest_sha256=_hex_digest(candidate["extraction_manifest_sha256"], field="manifest hash"),
            chunk_policy_sha256=_hex_digest(candidate["chunk_policy_sha256"], field="chunk policy hash"),
            text_sha256=_hex_digest(candidate["text_sha256"], field="text hash"),
        ))
    scores = []
    score_ids = set()
    for score in scores_raw:
        if not isinstance(score, dict) or set(score) != {"point_id", "raw_score"}:
            raise ValueError("signed capture reranker score is invalid")
        point_id = _capture_uuid(score["point_id"], field="reranker point ID")
        raw_score = score["raw_score"]
        if point_id in score_ids or not isinstance(raw_score, (int, float)) or isinstance(raw_score, bool):
            raise ValueError("signed capture reranker score is invalid")
        try:
            normalized_score = float(raw_score)
        except (OverflowError, ValueError):
            raise ValueError("signed capture reranker score is invalid") from None
        if not math.isfinite(normalized_score):
            raise ValueError("signed capture reranker score is invalid")
        score_ids.add(point_id)
        scores.append((point_id, normalized_score))
    if score_ids != point_ids:
        raise ValueError("signed capture reranker IDs do not match selected candidates")
    return SignedRetrievalRerankCapture(
        query_sha256=query_digest, rerank_query_sha256=rerank_query_digest,
        embedding_revision=payload["embedding_revision"],
        reranker_revision=payload["reranker_revision"], candidates=tuple(candidates), raw_reranker_scores=tuple(scores),
    )


def signed_capture_summary(capture: SignedRetrievalRerankCapture) -> dict[str, object]:
    """Return non-sensitive validation metadata, never a signed-route claim."""
    return {
        "format": _SIGNED_CAPTURE_FORMAT,
        "attestation": "structurally_validated_untrusted_capture_metadata",
        "candidate_count": len(capture.candidates),
        "query_sha256": capture.query_sha256,
        "rerank_query_sha256": capture.rerank_query_sha256,
        "embedding_revision": capture.embedding_revision,
        "reranker_revision": capture.reranker_revision,
    }


def _metrics(rows):
    """Return explicit retrieval evidence metrics for a fixed case slice."""
    n = len(rows)
    if not n:
        return {"n": 0, "mrr": None, "recall_at_1": None, "recall_at_5": None, "anchor_coverage": None}
    return {
        "n": n,
        "mrr": sum(1 / row["evidence_rank"] if row["evidence_rank"] else 0 for row in rows) / n,
        "recall_at_1": sum(row["evidence_rank"] == 1 for row in rows) / n,
        "recall_at_5": sum(row["evidence_rank"] is not None and row["evidence_rank"] <= 5 for row in rows) / n,
        "anchor_coverage": sum(bool(row["anchor_present"]) for row in rows) / n,
    }


def case_slice_metrics(rows, questions_by_id):
    """Separate Arabic and follow-up evidence without changing case membership."""
    slices = {"all": list(rows), "arabic": [], "follow_up": [], "arabic_follow_up": []}
    for row in rows:
        question = questions_by_id[row["question_id"]]
        arabic = question.get("language") == "ar"
        follow_up = bool(question.get("context"))
        if arabic:
            slices["arabic"].append(row)
        if follow_up:
            slices["follow_up"].append(row)
        if arabic and follow_up:
            slices["arabic_follow_up"].append(row)
    return {name: _metrics(values) for name, values in slices.items()}


def held_out_comparison(*, baseline, selected):
    """Describe observed evidence only; it never promotes or activates a policy."""
    baseline_metrics = baseline["slices"]["all"]
    selected_metrics = selected["slices"]["all"]
    recall_regression = selected_metrics["recall_at_5"] < baseline_metrics["recall_at_5"]
    mrr_regression = selected_metrics["mrr"] < baseline_metrics["mrr"]
    return {
        "baseline": baseline["name"],
        "selected": selected["name"],
        "baseline_metrics": baseline_metrics,
        "selected_metrics": selected_metrics,
        "recall_at_5_regression": recall_regression,
        "mrr_regression": mrr_regression,
        "promotion_status": "not_supported_by_held_out_evidence" if recall_regression or mrr_regression else "no_regression_observed_in_this_replay",
        "activation": "never_changed_by_evaluator",
    }


def cosine(a,b):
    return sum(x*y for x,y in zip(a,b))/(math.sqrt(sum(x*x for x in a))*math.sqrt(sum(y*y for y in b)))


def hybrid_candidate_ranks(*, dense_scores, sparse_scores, limit: int = 50):
    """Mirror hybrid candidate membership before reciprocal-rank fusion.

    Dense Qdrant results may legitimately have zero or negative cosine scores;
    returned dense candidates remain eligible. Sparse zero-overlap rows are not
    returned by the sparse representation and stay outside that rank list.
    """
    if len(dense_scores) != len(sparse_scores) or not 1 <= limit <= 50:
        raise ValueError("hybrid candidate scores are invalid")
    if not all(isinstance(score, (int, float)) and math.isfinite(score) for score in [*dense_scores, *sparse_scores]):
        raise ValueError("hybrid candidate scores are invalid")
    dense_order = sorted(range(len(dense_scores)), key=lambda index: (-dense_scores[index], index))
    sparse_order = sorted(range(len(sparse_scores)), key=lambda index: (-sparse_scores[index], index))
    return (
        {index: rank for rank, index in enumerate(dense_order[:limit])},
        {index: rank for rank, index in enumerate(sparse_order[:limit]) if sparse_scores[index] > 0},
    )


class CachedBGE:
    def __init__(self):
        self.offline=True
        self.path=CACHE/'embeddings.json'
        self.data=json.loads(self.path.read_text()) if self.path.exists() else {}
        self.calls=0
        self.seconds=0.

    def entries(self,texts):
        keys=[sha256((MODEL_REVISION+'\n'+t).encode()).hexdigest() for t in texts]
        pending={k:t for k,t in zip(keys,texts) if k not in self.data}
        if pending:
            raise RuntimeError("offline cache is incomplete; evaluator does not dispatch an unsigned diagnostic model request")
        rows = [self.data[k] for k in keys]
        for row in rows:
            vector = row.get("embedding") if isinstance(row, dict) else None
            if not isinstance(vector, list) or len(vector) != 1024 or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector):
                raise ValueError("cached embedding is invalid")
        return rows

    def dense(self,texts): return [e['embedding'] for e in self.entries(texts)]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--offline', action='store_true', help='accepted for compatibility; cache-only replay is mandatory')
    parser.add_argument('--output',default='comparison-v1.json')
    parser.add_argument('--contextual',action='store_true',help='exploratory title-aware comparison after held-out exposure')
    parser.add_argument('--held-out',action='store_true',help='evaluate only frozen selected policy and baselines on held-out')
    parser.add_argument('--query-mode', choices=_QUERY_MODES, default='historical_raw', help='historical cache key format or actual runtime query construction')
    args=parser.parse_args()
    CACHE.mkdir(parents=True,exist_ok=True)
    out=CACHE/args.output
    if out.exists(): raise ValueError('evidence output exists; choose a new name')
    policies = development_policies()
    if args.held_out or args.contextual:
        selected, selected_policy = load_selected_policy(CACHE/'selected-policy.json')
        policies = [('recursive_700_200', None), (selected['name'], selected_policy)]
        if args.held_out and not args.contextual:
            policies[1:1] = [(f'sentence_recursive_{size}', SentenceBaselinePolicy(size)) for size in (192, 256, 384)]
    tokenizer=Tokenizer.from_file(str(CACHE/'tokenizer.json'))
    # Saved runtime truncation must never hide an oversized evaluation chunk.
    tokenizer.no_truncation()
    tokenizer.no_padding()
    count=lambda t: len(tokenizer.encode(t,add_special_tokens=False).ids)
    bge=CachedBGE()
    manifest=json.loads((ROOT/'test/evaluation/ophthalmology_sources_manifest.v2.json').read_text())
    datasets={}
    for s in manifest['sources']:
        if s['format']!='application/pdf': continue
        path=ROOT/s['local_path']
        if sha256(path.read_bytes()).hexdigest()!=s['sha256']: raise ValueError('fixture digest changed')
        docs=load_pdf_documents(str(path))
        for d in docs:
            d.page_content=d.page_content.replace('\x00','').strip()
            d.metadata.update(source=s['id'])
        datasets[s['id']]=docs
    questions=json.loads((ROOT/'test/evaluation/ophthalmology_questions.v1.json').read_text())['questions']
    split='held_out' if args.held_out else 'development'
    eligible=[q for q in questions if q['split']==split and q['gold_evidence'].get('source_page_anchor_id')]
    # History remains deterministic; query construction is explicitly labeled.
    queries=[evaluation_query(q, mode=args.query_mode) for q in eligible]
    query_entries=bge.entries(queries)
    report={'extraction_quality_policy':pdf_extraction_quality_policy_evidence(),'offline_replay':True,'contextual_titles':args.contextual,'evaluation_status':replay_evaluation_status(contextual=args.contextual, query_mode=args.query_mode),'split':split,'algorithm':SEMANTIC_ALGORITHM,'langchain_experimental_version':package_version('langchain-experimental'),'min_tokens_semantics':'advisory_only_not_enforced','sentence_baseline':'sentence-recursive-exact-token-baseline-v1; not historical sentence-window grouping','dense_score':'cosine','embedding_revision':MODEL_REVISION,'tokenizer_sha256':sha256((CACHE/'tokenizer.json').read_bytes()).hexdigest(),
            'scope':'offline hybrid-RRF retrieval and chunk integrity; no rerank/generation/Raven validation',
            'query_mode':args.query_mode,
            'query_construction_parity':args.query_mode == 'runtime_parity',
            'eligible_questions':len(eligible),'policies':[]}
    for name,policy in policies:
        started=time.monotonic();chunks=[];integrity=[]
        for sid,docs in datasets.items():
            if policy is None:
                result=LangChainDocumentChunker().split(docs)
            elif isinstance(policy, SentenceBaselinePolicy):
                result=split_sentence_baseline(docs, policy=policy, token_count=count)
            else:
                result=SemanticDocumentChunker(embed=bge.dense,token_count=count,embedding_revision=MODEL_REVISION,
                    tokenizer_revision=MODEL_REVISION,policy=policy).split(docs)
                assert ''.join(c.page_content for c in result)=='\n\n'.join(d.page_content for d in docs)
                assert all(count(c.page_content)<=policy.max_tokens for c in result)
                for c in result:
                    for span in c.metadata['source_spans']:
                        assert span['end']>span['start']
            integrity.append({'source':sid,'chunks':len(result),'lossless':True if isinstance(policy, SemanticChunkPolicy) else None,
                'max_bge_tokens':max(count(c.page_content) for c in result)})
            for c in result: c.metadata['source']=sid
            chunks.extend(result)
        titles={s['id']:s['title'] for s in manifest['sources']}
        inputs=[(titles[c.metadata['source']]+'\n\n'+c.page_content) if args.contextual else c.page_content for c in chunks]
        if args.contextual:
            for c,t in zip(chunks,inputs): c.metadata['retrieval_text']=t
        entries=bge.entries(inputs)
        rows=[]
        for q,qe in zip(eligible,query_entries):
            dense=[cosine(qe['embedding'],e['embedding']) for e in entries]
            qs=dict(zip(qe['sparse_embedding']['indices'],qe['sparse_embedding']['values']))
            sparse=[sum(qs.get(i,0)*v for i,v in zip(e['sparse_embedding']['indices'],e['sparse_embedding']['values'])) for e in entries]
            ranks = hybrid_candidate_ranks(dense_scores=dense, sparse_scores=sparse)
            # Existing production RRF convention k=2, zero-based rank.
            # Match production fusion: only hits returned by at least one
            # representation enter RRF. Zero-score corpus rows are not hidden
            # candidates with invented ranks.
            candidate_indices = set().union(*({index for index in rank} for rank in ranks))
            order=sorted(candidate_indices,key=lambda i:(-sum(1/(2+r[i]) for r in ranks if i in r),i))
            gold=q['gold_evidence']; source=gold['source_page_anchor_id'].split(':')[0]
            quote=canonical(gold['quote_anchor'])
            matching=[i for i,c in enumerate(chunks) if c.metadata['source']==source and quote in canonical(c.page_content)]
            rank=next((r+1 for r,i in enumerate(order) if i in matching),None)
            rows.append({'question_id':q['id'],'evidence_rank':rank,'anchor_present':bool(matching),
                         'top5':[{'source':chunks[i].metadata['source'],'chunk_index':i} for i in order[:5]]})
        slices = case_slice_metrics(rows, {question['id']: question for question in eligible})
        n=len(rows)
        age=[c for c in chunks if c.metadata['source']=='nei_myopia_2025' and 'diagnosed in children between 8 and 12' in canonical(c.page_content)]
        record={'name':name,'policy':asdict(policy) if policy else None,'chunk_count':len(chunks),
                'mrr':sum(1/r['evidence_rank'] if r['evidence_rank'] else 0 for r in rows)/n,
                'recall_at_1':sum(r['evidence_rank']==1 for r in rows)/n,
                'recall_at_5':sum(r['evidence_rank'] is not None and r['evidence_rank']<=5 for r in rows)/n,
                'anchor_coverage':sum(r['anchor_present'] for r in rows)/n,
                'slices':slices,'age_sentence_intact':bool(age),'integrity':integrity,'seconds':time.monotonic()-started,'questions':rows}
        report['policies'].append(record)
        (CACHE/(out.stem+'-'+name+'-chunks.json')).write_text(json.dumps([{'text':c.page_content,'metadata':c.metadata} for c in chunks],ensure_ascii=False,indent=2))
        print(json.dumps({k:record[k] for k in ['name','chunk_count','mrr','recall_at_1','recall_at_5','age_sentence_intact']}),flush=True)
        out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    if args.held_out:
        by_name = {record["name"]: record for record in report["policies"]}
        baseline = by_name.get("recursive_700_200")
        selected_record = by_name.get(selected["name"])
        if baseline is None or selected_record is None:
            raise ValueError("held-out comparison lacks baseline or selected policy")
        report["held_out_comparison"] = held_out_comparison(baseline=baseline, selected=selected_record)
    report.update(model_requests=bge.calls,model_request_seconds=bge.seconds)
    out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    if not args.held_out and not args.contextual:
        candidates=[p for p in report['policies'] if p['name'].startswith('semantic_') and p['age_sentence_intact']]
        best=max(candidates,key=lambda p:(p['recall_at_5'],p['mrr'],-p['chunk_count']))
        (CACHE/(out.stem+'-policy-proposal.json')).write_text(json.dumps({'name':best['name'],'policy':best['policy'],'algorithm':SEMANTIC_ALGORITHM,'langchain_experimental_version':SEMANTIC_PACKAGE_VERSION,
            'selection':'development recall@5 then MRR then fewer chunks; held-out not used','development_report':args.output},indent=2))
    print('Saved:',out,flush=True)

if __name__=='__main__':main()
