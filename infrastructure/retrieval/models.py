"""Offline, digest-verified BGE inference. No model code or pickle is trusted."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

PINS = {
    'bge-m3': ('BAAI/bge-m3', '5617a9f61b028005a4858fdac845db406aefb181'),
    'bge-reranker-v2-m3': ('BAAI/bge-reranker-v2-m3', '953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e'),
}


def verify_models(root: Path, digest: str) -> dict:
    """The separately reviewed manifest pins *every* runtime file, including tokenizer/code."""
    raw = (root / 'manifest.json').read_bytes()
    if len(digest) != 64 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('model manifest digest mismatch')
    manifest = json.loads(raw)
    if manifest.get('format') != 'rag-retrieval-models/1':
        raise ValueError('unknown model manifest')
    for name, (repo, revision) in PINS.items():
        spec = manifest['models'][name]
        if (spec['repository'], spec['revision']) != (repo, revision):
            raise ValueError('model revision mismatch')
        directory = root / name
        expected = spec['files']
        actual = {p.relative_to(directory).as_posix() for p in directory.rglob('*') if p.is_file()}
        if not expected or actual != set(expected):
            raise ValueError('model inventory mismatch')
        for relative, checksum in expected.items():
            path = directory / relative
            if Path(relative).is_absolute() or '..' in Path(relative).parts:
                raise ValueError('unsafe model path')
            if any(p.is_symlink() for p in [directory, path, *path.parents]) or path.suffix in {'.bin', '.pt', '.pth', '.pkl', '.pickle', '.py'}:
                raise ValueError('unsafe model artifact')
            h = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    h.update(block)
            if h.hexdigest() != checksum:
                raise ValueError('model file digest mismatch')
    return manifest


class Engine:
    def __init__(self, root: Path, digest: str, dtype: str = 'int8', device: str = 'cpu'):
        # Imports are deliberately after verification and offline environment setup.
        verify_models(root, digest)
        for key in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'):
            os.environ[key] = '1'
        import torch  # noqa: PLC0415 - verified offline runtime is optional
        from FlagEmbedding import BGEM3FlagModel, FlagReranker  # noqa: PLC0415 - heavyweight optional runtime

        if dtype not in {'int8', 'fp32'} or device not in {'cpu', 'cuda:0'}:
            raise ValueError('unsupported inference configuration')
        if dtype == 'int8' and device != 'cpu':
            raise ValueError('dynamic int8 is CPU only')
        torch.set_num_threads(int(os.environ.get('OMP_NUM_THREADS', '3')))
        self.embedding = BGEM3FlagModel(str(root / 'bge-m3'), use_fp16=False, devices=device, trust_remote_code=False)
        self.reranker = FlagReranker(str(root / 'bge-reranker-v2-m3'), use_fp16=False, devices=device, trust_remote_code=False)
        if dtype == 'int8':
            self.embedding.model = torch.ao.quantization.quantize_dynamic(self.embedding.model, {torch.nn.Linear}, dtype=torch.qint8)
            self.reranker.model = torch.ao.quantization.quantize_dynamic(self.reranker.model, {torch.nn.Linear}, dtype=torch.qint8)

    def infer(self, operation: str, inputs: list[str], query: str = '') -> list[dict]:
        if operation == 'rerank':
            values = self.reranker.compute_score([[query, text] for text in inputs], batch_size=20, max_length=512, normalize=False)
            if hasattr(values, 'tolist'):
                values = values.tolist()
            if isinstance(values, (int, float)):
                values = [values]
            if len(values) != len(inputs) or not all(math.isfinite(float(v)) for v in values):
                raise ValueError('invalid reranker output')
            return [{'index': i, 'relevance_score': float(v)} for i, v in enumerate(values)]
        encoded = self.embedding.encode(inputs, batch_size=1, max_length=512, return_dense=True, return_sparse=True, return_colbert_vecs=False)
        rows = []
        for i, (dense, sparse) in enumerate(zip(encoded['dense_vecs'], encoded['lexical_weights'], strict=True)):
            vector = [float(v) for v in dense]
            weights = sorted((int(k), float(v)) for k, v in sparse.items() if float(v) > 0)
            if len(vector) != 1024 or not all(math.isfinite(v) for v in vector) or not all(math.isfinite(v) for _, v in weights):
                raise ValueError('invalid embedding output')
            rows.append({'object': 'embedding', 'index': i, 'embedding': vector, 'sparse_embedding': {'indices': [k for k, _ in weights], 'values': [v for _, v in weights]}})
        if len(rows) != len(inputs):
            raise ValueError('invalid embedding count')
        return rows
