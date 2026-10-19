"""Offline, digest-verified BGE inference. No model code or pickle is trusted."""
from __future__ import annotations

import gc
import hashlib
import json
import math
import os
from pathlib import Path

REVIEWED_PINS = json.loads(Path(__file__).with_name('MODEL_PINS.json').read_bytes())
PINS = {name: (spec['repository'], spec['revision']) for name, spec in REVIEWED_PINS['models'].items()}
UNSAFE_SUFFIXES = {'.bin', '.pt', '.pth', '.pkl', '.pickle', '.py'}


def _sha256(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_models(root: Path, digest: str) -> dict:
    """The deployment's reviewed manifest pins every model and tokenizer byte.

    MODEL_PINS.json records the reviewed release. The environment digest is the
    release trust anchor; no artifact may be added outside that inventory.
    """
    if any(parent.is_symlink() for parent in (root, *root.parents)):
        raise ValueError('unsafe model artifact')
    artifacts = list(root.rglob('*'))
    if any(p.is_symlink() or p.suffix.lower() in UNSAFE_SUFFIXES for p in artifacts):
        raise ValueError('unsafe model artifact')
    raw = (root / 'manifest.json').read_bytes()
    if not isinstance(digest, str) or len(digest) != 64 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('model manifest digest mismatch')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or manifest.get('format') != 'rag-retrieval-models/1':
        raise ValueError('unknown model manifest')
    models = manifest.get('models')
    if not isinstance(models, dict) or set(models) != set(PINS):
        raise ValueError('model inventory mismatch')
    inventory = {'manifest.json'}
    directories = set(PINS)
    for name, (repo, revision) in PINS.items():
        spec = models[name]
        if not isinstance(spec, dict) or (spec.get('repository'), spec.get('revision')) != (repo, revision):
            raise ValueError('model revision mismatch')
        expected = spec.get('files')
        required = {'model.safetensors', 'config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json'}
        if name == 'bge-m3':
            required |= {'sparse_linear.safetensors', 'colbert_linear.safetensors'}
        if not isinstance(expected, dict) or not required <= set(expected):
            raise ValueError('model inventory mismatch')
        for relative, checksum in expected.items():
            if not isinstance(relative, str) or Path(relative).is_absolute() or '..' in Path(relative).parts or Path(relative).as_posix() != relative:
                raise ValueError('unsafe model path')
            path = root / name / relative
            if not isinstance(checksum, str) or len(checksum) != 64 or not path.is_file() or _sha256(path) != checksum:
                raise ValueError('model file digest mismatch')
            inventory.add(f'{name}/{relative}')
            directories.update(parent.as_posix() for parent in Path(name, relative).parents if parent != Path('.'))
    actual = {p.relative_to(root).as_posix() for p in artifacts if p.is_file()}
    if actual != inventory or any(not p.is_file() and (not p.is_dir() or p.relative_to(root).as_posix() not in directories) for p in artifacts):
        raise ValueError('model inventory mismatch')
    return manifest


class Engine:
    def __init__(self, root: Path, digest: str, dtype: str = 'int8', device: str = 'cpu', *, enable_colbert: bool = False):
        verify_models(root, digest)
        if dtype not in {'int8', 'fp32'} or device not in {'cpu', 'cuda:0'}:
            raise ValueError('unsupported inference configuration')
        if dtype == 'int8' and device != 'cpu':
            raise ValueError('dynamic int8 is CPU only')
        for key in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'):
            os.environ[key] = '1'
        # Verification and offline settings precede all optional ML imports.
        import torch  # noqa: PLC0415 - verified offline runtime is optional
        from safetensors.torch import load_file  # noqa: PLC0415 - optional runtime
        from transformers import AutoTokenizer, XLMRobertaModel  # noqa: PLC0415 - optional runtime

        self.torch, self.device = torch, device
        torch.set_num_threads(int(os.environ.get('OMP_NUM_THREADS', '1')))
        embedding_dir, reranker_dir = root / 'bge-m3', root / 'bge-reranker-v2-m3'
        safe = {'use_safetensors': True, 'trust_remote_code': False, 'local_files_only': True, 'output_loading_info': True}
        self.embedding, embedding_info = XLMRobertaModel.from_pretrained(str(embedding_dir), **safe)
        if any(embedding_info.get(key) for key in ('missing_keys', 'unexpected_keys', 'mismatched_keys', 'error_msgs')):
            raise ValueError('incomplete model weights')
        self._reranker = None
        self._reranker_dir, self._safe, self._dtype = reranker_dir, safe, dtype
        self.rerank_max_length = int(os.getenv('RETRIEVAL_RERANK_MAX_LENGTH', '256'))
        if not 16 <= self.rerank_max_length <= 512:
            raise ValueError('reranker max length must be 16..512')
        self.dimension = self.embedding.config.hidden_size
        self.tokenizer = AutoTokenizer.from_pretrained(str(embedding_dir), local_files_only=True, trust_remote_code=False)
        self.rerank_tokenizer = AutoTokenizer.from_pretrained(str(reranker_dir), local_files_only=True, trust_remote_code=False)
        self.special_ids = set(self.tokenizer.all_special_ids)

        def head(filename, size):
            weights = load_file(str(embedding_dir / filename), device='cpu')
            if set(weights) != {'weight', 'bias'} or weights['weight'].shape != (size, self.dimension) or weights['bias'].shape != (size,):
                raise ValueError('invalid model head')
            # Converted heads are fp16. Runtime computation defaults to fp32.
            linear = torch.nn.Linear(self.dimension, size)
            linear.load_state_dict(weights, strict=True)
            return linear.float().eval()

        self.sparse_linear = head('sparse_linear.safetensors', 1)
        self.colbert_linear = head('colbert_linear.safetensors', self.dimension) if enable_colbert else None
        self.embedding.float().eval()
        if dtype == 'int8':
            self.embedding = torch.ao.quantization.quantize_dynamic(self.embedding, {torch.nn.Linear}, dtype=torch.qint8)
        for model in (self.embedding, self.sparse_linear, self.colbert_linear):
            if model is not None:
                model.to(device)
        gc.collect()

    @property
    def reranker(self):
        if self._reranker is None:
            from transformers import AutoModelForSequenceClassification  # noqa: PLC0415 - lazy offline runtime

            model, info = AutoModelForSequenceClassification.from_pretrained(str(self._reranker_dir), **self._safe)
            if any(info.get(key) for key in ('missing_keys', 'unexpected_keys', 'mismatched_keys', 'error_msgs')):
                raise ValueError('incomplete model weights')
            if model.config.num_labels != 1:
                raise ValueError('invalid reranker configuration')
            model.float().eval()
            if self._dtype == 'int8':
                model = self.torch.ao.quantization.quantize_dynamic(model, {self.torch.nn.Linear}, dtype=self.torch.qint8)
            self._reranker = model.to(self.device)
            gc.collect()
        return self._reranker

    def _rerank_tokens(self, query, documents):
        tokenizer = self.rerank_tokenizer
        budget = self.rerank_max_length - tokenizer.num_special_tokens_to_add(pair=True)
        query_ids = tokenizer.encode(query, add_special_tokens=False)
        # Reserve passage space, keeping both ends of long queries/passages.
        def head_tail(ids, size):
            if len(ids) <= size:
                return ids
            head = (size + 1) // 2
            return ids[:head] + ids[-(size - head):] if size > head else ids[:head]
        pairs = []
        for document in documents:
            passage = tokenizer.encode(document, add_special_tokens=False)
            query_budget = min(len(query_ids), max(budget - len(passage), budget // 4))
            first = head_tail(query_ids, query_budget)
            second = head_tail(passage, budget - len(first))
            # Use the pinned fast tokenizer's postprocessor template, including
            # XLM-R's double separator (generic Fast tokenizers need this too).
            template = tokenizer('x', 'x', add_special_tokens=True)
            ids = []
            inserted = set()
            for token, sequence in zip(template['input_ids'], template.sequence_ids(), strict=True):
                if sequence is None:
                    ids.append(token)
                elif sequence not in inserted:
                    ids.extend(first if sequence == 0 else second)
                    inserted.add(sequence)
            pairs.append({'input_ids': ids, 'attention_mask': [1] * len(ids)})
        return tokenizer.pad(pairs, padding=True, return_tensors='pt').to(self.device)

    def infer(self, operation: str, inputs: list[str], query: str = '', *, return_colbert: bool = False) -> list[dict]:
        if operation not in {'embedding', 'rerank'}:
            raise ValueError('unsupported inference operation')
        if return_colbert and (self.colbert_linear is None or operation != 'embedding'):
            raise ValueError('colbert unavailable')
        torch = self.torch
        with torch.inference_mode():
            if operation == 'rerank':
                rows = []
                model = self.reranker
                for offset in range(0, len(inputs), 8):
                    batch = inputs[offset:offset + 8]
                    tokens = self._rerank_tokens(query, batch)
                    logits = model(**tokens).logits.reshape(-1).float()
                    if logits.numel() != len(batch) or not torch.isfinite(logits).all():
                        raise ValueError('invalid reranker output')
                    rows.extend({'index': offset + i, 'relevance_score': float(v)} for i, v in enumerate(torch.sigmoid(logits).cpu().tolist()))
                    del tokens, logits
                if self.device != 'cpu':
                    torch.cuda.empty_cache()
                return rows
            rows = []
            # Keep document activation memory bounded independently of request size.
            for index, text in enumerate(inputs):
                tokens = self.tokenizer([text], padding=True, truncation=True, max_length=512, return_tensors='pt').to(self.device)
                hidden = self.embedding(**tokens).last_hidden_state
                dense = torch.nn.functional.normalize(hidden[:, 0].float(), p=2, dim=-1)[0].cpu().tolist()
                token_weights = torch.relu(self.sparse_linear(hidden)).squeeze(-1)[0].cpu().tolist()
                sparse = {}
                for token_id, weight, active in zip(tokens['input_ids'][0].tolist(), token_weights, tokens['attention_mask'][0].tolist(), strict=True):
                    if active and token_id not in self.special_ids and weight > 0:
                        sparse[token_id] = max(sparse.get(token_id, 0.0), weight)
                weights = sorted(sparse.items())
                if len(dense) != self.dimension or not all(math.isfinite(v) for v in dense + token_weights):
                    raise ValueError('invalid embedding output')
                row = {'object': 'embedding', 'index': index, 'embedding': dense,
                       'sparse_embedding': {'indices': [k for k, _ in weights], 'values': [v for _, v in weights]}}
                if return_colbert:
                    # BGE drops CLS, projects and normalizes each remaining token;
                    # padding is masked. EOS is retained, matching BGE-M3.
                    vectors = torch.nn.functional.normalize(self.colbert_linear(hidden[:, 1:]).float(), p=2, dim=-1)
                    vectors *= tokens['attention_mask'][:, 1:, None]
                    if not torch.isfinite(vectors).all():
                        raise ValueError('invalid colbert output')
                    row['colbert_vectors'] = vectors[0].cpu().tolist()
                rows.append(row)
                del tokens, hidden, token_weights
            return rows
