"""Rerank-only, offline safetensors inference with the local head/tail policy."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from scr.gpu_modal.retrieval_server.config import reranker_spec


def verify_weights(root: Path) -> None:
    if any(path.is_symlink() for path in (root, *root.parents)):
        raise ValueError('unsafe reranker artifact')
    files = reranker_spec()['files']
    artifacts = list(root.rglob('*'))
    if not root.is_dir() or {p.relative_to(root).as_posix() for p in artifacts} != set(files):
        raise ValueError('reranker artifact inventory mismatch')
    for path in artifacts:
        if path.is_symlink() or not path.is_file():
            raise ValueError('unsafe reranker artifact')
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != files[path.name]:
                raise ValueError('reranker artifact digest mismatch')


class Engine:
    def __init__(self, root: Path, max_length: int):
        verify_weights(root)
        if type(max_length) is not int or not 16 <= max_length <= 512:
            raise ValueError('reranker max length must be 16..512')
        for key in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY', 'DO_NOT_TRACK'):
            os.environ[key] = '1'
        # Optional GPU dependencies are reached only after artifact verification.
        import torch  # noqa: PLC0415
        from transformers import AutoModelForSequenceClassification, AutoTokenizer  # noqa: PLC0415
        from transformers.utils import logging as transformers_logging  # noqa: PLC0415

        transformers_logging.set_verbosity_error()
        if not torch.cuda.is_available():
            raise ValueError('reranker CUDA device unavailable')
        self.torch, self.max_length = torch, max_length
        self.tokenizer = AutoTokenizer.from_pretrained(str(root), local_files_only=True, trust_remote_code=False)
        model, info = AutoModelForSequenceClassification.from_pretrained(
            str(root), local_files_only=True, trust_remote_code=False, use_safetensors=True, output_loading_info=True)
        if model.config.num_labels != 1 or any(info.get(key) for key in ('missing_keys', 'unexpected_keys', 'mismatched_keys', 'error_msgs')):
            raise ValueError('incomplete reranker weights')
        # Same fp32 arithmetic and sigmoid as the local GPU implementation.
        self.model = model.float().eval().to('cuda:0')

    def tokens(self, query: str, documents: list[str]):
        tokenizer = self.tokenizer
        budget = self.max_length - tokenizer.num_special_tokens_to_add(pair=True)
        query_ids = tokenizer.encode(query, add_special_tokens=False)

        def head_tail(ids, size):
            if len(ids) <= size:
                return ids
            head = (size + 1) // 2
            return ids[:head] + ids[-(size - head):] if size > head else ids[:head]

        # Use the pinned fast tokenizer's postprocessor template, including
        # XLM-R's double separator, exactly as the local retrieval service.
        template = tokenizer('x', 'x', add_special_tokens=True)
        pairs = []
        for document in documents:
            passage = tokenizer.encode(document, add_special_tokens=False)
            query_budget = min(len(query_ids), max(budget - len(passage), budget // 4))
            first = head_tail(query_ids, query_budget)
            second = head_tail(passage, budget - len(first))
            ids, inserted = [], set()
            for token, sequence in zip(template['input_ids'], template.sequence_ids(), strict=True):
                if sequence is None:
                    ids.append(token)
                elif sequence not in inserted:
                    ids.extend(first if sequence == 0 else second)
                    inserted.add(sequence)
            pairs.append({'input_ids': ids, 'attention_mask': [1] * len(ids)})
        return tokenizer.pad(pairs, padding=True, return_tensors='pt').to('cuda:0')

    def infer(self, query: str, documents: list[str]) -> list[dict]:
        rows = []
        with self.torch.inference_mode():
            for offset in range(0, len(documents), 8):
                batch = documents[offset:offset + 8]
                tokens = self.tokens(query, batch)
                logits = self.model(**tokens).logits.reshape(-1).float()
                if logits.numel() != len(batch) or not self.torch.isfinite(logits).all():
                    raise ValueError('invalid reranker output')
                rows.extend({'index': offset + i, 'relevance_score': float(v)}
                            for i, v in enumerate(self.torch.sigmoid(logits).cpu().tolist()))
                del tokens, logits
        return rows
