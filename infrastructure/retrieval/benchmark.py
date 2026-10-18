#!/usr/bin/env python3
"""Synthetic CPU int8/fp32 benchmark; metadata-only JSON, no downloads.

Run from the release root on the dedicated VM. Exit 1 if an acceptance SLO
fails. Run each dtype separately so two extra model copies do not bias memory.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import time
from pathlib import Path

from infrastructure.retrieval.scheduler import ProcessLane, Scheduler


def percentile(values, quantile=.95):
    return sorted(values)[max(0, math.ceil(len(values) * quantile) - 1)]


async def benchmark(args):
    lanes = [ProcessLane(args.models, args.manifest_sha256, args.dtype, 'cpu') for _ in range(2)]
    scheduler = Scheduler(*lanes)
    try:
        for lane in lanes:
            await lane.receive(timeout=900)
        await scheduler.start()
        # Build a real 512-token pair using the pinned tokenizer in a temporary
        # engine, then release it before measuring. No student text is used.
        from transformers import AutoTokenizer  # noqa: PLC0415 - optional benchmark runtime
        tokenizer = AutoTokenizer.from_pretrained(str(args.models / 'bge-reranker-v2-m3'), local_files_only=True, trust_remote_code=False)
        query = 'اشرح مفهوم التعلم'
        tokens = tokenizer.encode('معلومات أكاديمية للاختبار فقط ' * 1024, add_special_tokens=False)
        document = tokenizer.decode(tokens[:512], skip_special_tokens=True)
        del tokenizer
        batch_task = None
        async def batch_load():
            while True:
                await scheduler.submit('batch', 'embedding', [document])
        await scheduler.submit('interactive', 'embedding', [query])
        await scheduler.submit('interactive', 'rerank', [document] * 20, query)
        if args.with_batch:
            batch_task = asyncio.create_task(batch_load())
        timings = {'query_ms': [], 'rerank_ms': []}
        try:
            for _ in range(args.iterations):
                for key, operation, texts in (('query_ms', 'embedding', [query]), ('rerank_ms', 'rerank', [document] * 20)):
                    start = time.perf_counter()
                    await scheduler.submit('interactive', operation, texts, query)
                    timings[key].append((time.perf_counter() - start) * 1000)
        finally:
            if batch_task:
                batch_task.cancel()
                await asyncio.gather(batch_task, return_exceptions=True)
        p95 = {key: percentile(value) for key, value in timings.items()}
        return {'format': 'rag-retrieval-benchmark/1', 'dtype': args.dtype, 'device': 'cpu', 'iterations': args.iterations, 'with_batch': args.with_batch, 'batch_quantum_ms': 50, 'model_manifest_sha256': args.manifest_sha256, 'p95': p95, 'threshold_ms': {'query_ms': 150, 'rerank_ms': 1000}, 'passed': p95['query_ms'] <= 150 and p95['rerank_ms'] <= 1000}
    finally:
        await scheduler.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--models', required=True, type=Path)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--dtype', choices=['int8', 'fp32'], required=True)
    parser.add_argument('--iterations', type=int, default=50)
    parser.add_argument('--with-batch', action='store_true')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.iterations < 20:
        parser.error('at least 20 iterations required')
    os.umask(0o077)
    result = asyncio.run(benchmark(args))
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
