#!/usr/bin/env python3
"""Synthetic CPU int8/fp32 benchmark; metadata-only JSON, no downloads.

Run from the release root on the dedicated VM. Exit 1 if an acceptance SLO
fails. Run each dtype separately; --url measures the existing service without
loading extra model workers. CPU defaults to dynamic int8.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import ssl
import time
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from infrastructure.retrieval.scheduler import Busy, ProcessLane, Scheduler, cpu_cores, interactive_concurrency, single_process


def percentile(values, quantile=.95):
    return sorted(values)[max(0, math.ceil(len(values) * quantile) - 1)]


class AdmissionExhausted(Exception):
    pass


class AdmissionHTTPError(Exception):
    def __init__(self, status, retry_after='0'):
        self.status, self.retry_after = status, retry_after
        super().__init__('retrieval HTTP failure')


async def admitted(submit, priority, operation, texts, query, *, stats, max_retries=8, sleep=asyncio.sleep):
    """Bounded backoff for local admission and live HTTP 429/503 alike."""
    for attempt in range(max_retries + 1):
        stats[priority + '_attempts'] += 1
        retry_after = 0.0
        try:
            value = await submit(priority, operation, texts, query)
            stats[priority + '_completed'] += 1
            return value
        except Busy:
            status = 429
        except AdmissionHTTPError as error:
            status = error.status
            if status not in {429, 503}:
                raise
            try:
                retry_after = float(error.retry_after)
            except ValueError:
                pass
        except RuntimeError:
            status = 503
        stats[priority + '_' + str(status)] += 1
        if attempt == max_retries:
            stats[priority + '_exhausted'] += 1
            raise AdmissionExhausted() from None
        stats[priority + '_retries'] += 1
        await sleep(min(30.0, max(retry_after, .1 * 2 ** attempt)))


async def benchmark(args):
    lanes, scheduler = [], None
    concurrency = getattr(args, 'concurrency', None) or interactive_concurrency()
    shared = single_process()
    pairs = getattr(args, 'rerank_pairs', 10)
    if shared:
        concurrency = 1
    stats = Counter()
    timings = {'query_ms': [], 'rerank_ms': []}
    complete = True
    try:
        if getattr(args, 'url', None):
            configuration = json.loads(args.retrieval_manifest.read_bytes()) if args.retrieval_manifest else None
            credential = args.token_file.read_text().strip() if args.token_file else None
            # Standard library HTTPS keeps this tool runnable in the locked
            # retrieval image without adding a runtime dependency or proxies.
            class NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, *_args, **_kwargs):
                    raise RuntimeError('retrieval redirect refused')
            opener = build_opener(NoRedirect(), ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context(cafile=args.ca_file)))
            def post(route, body, headers):
                request = Request(args.url.rstrip('/') + '/v1/' + route,
                                  data=json.dumps(body).encode(), headers={**headers, 'content-type': 'application/json'})
                try:
                    with opener.open(request, timeout=300) as response:
                        if response.url != request.full_url:
                            raise RuntimeError('retrieval redirect refused')
                        raw = response.read(4 * 1024 * 1024 + 1)
                        if len(raw) > 4 * 1024 * 1024:
                            raise RuntimeError('retrieval response too large')
                        return json.loads(raw)['data']
                except HTTPError as error:
                    status, retry_after = error.code, error.headers.get('retry-after', '0')
                    error.close()
                    raise AdmissionHTTPError(status, retry_after) from None
            async def submit(priority, operation, texts, query=''):
                route = 'rerank' if operation == 'rerank' else 'embeddings'
                body = {'model': 'bge-reranker-v2-m3' if operation == 'rerank' else 'bge-m3',
                        **({'query': query, 'documents': texts} if operation == 'rerank' else {'input': texts})}
                if configuration:
                    body.update(configuration['reranker' if operation == 'rerank' else 'embedding'], priority=priority)
                headers = {'x-retrieval-priority': priority}
                if credential:
                    headers['authorization'] = 'Bearer ' + credential
                return await asyncio.to_thread(post, route, body, headers)
        else:
            os.environ['OMP_NUM_THREADS'] = str(max(1, cpu_cores() // concurrency))
            for _ in range(1 if shared else concurrency + 1):
                lane = ProcessLane(args.models, args.manifest_sha256, args.dtype, 'cpu')
                lanes.append(lane)
                await lane.receive(timeout=900)
            scheduler = Scheduler(lanes if shared else lanes[:-1], lanes[-1])
            await scheduler.start()
            submit = scheduler.submit
        async def dispatch(priority, operation, texts, query=''):
            return await admitted(submit, priority, operation, texts, query, stats=stats,
                                  max_retries=getattr(args, 'max_retries', 8))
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
                try:
                    await dispatch('batch', 'embedding', [document])
                except AdmissionExhausted:
                    return
        try:
            await dispatch('interactive', 'embedding', [query])
            await dispatch('interactive', 'rerank', [document] * pairs, query)
        except AdmissionExhausted:
            complete = False
        if args.with_batch:
            batch_task = asyncio.create_task(batch_load())
        try:
            for _ in range(args.iterations):
                if not complete:
                    break
                for key, operation, texts in (('query_ms', 'embedding', [query]), ('rerank_ms', 'rerank', [document] * pairs)):
                    start = time.perf_counter()
                    try:
                        await dispatch('interactive', operation, texts, query)
                    except AdmissionExhausted:
                        complete = False
                        break
                    timings[key].append((time.perf_counter() - start) * 1000)
        finally:
            if batch_task:
                batch_task.cancel()
                await asyncio.gather(batch_task, return_exceptions=True)
        p95 = {key: percentile(value) if value else None for key, value in timings.items()}
        return {'format': 'rag-retrieval-benchmark/1', 'dtype': args.dtype, 'device': 'cpu',
                'iterations': args.iterations, 'completed_samples': {key: len(value) for key, value in timings.items()},
                'complete': complete, 'with_batch': args.with_batch, 'batch_quantum_ms': 50,
                'interactive_concurrency': concurrency, 'model_manifest_sha256': args.manifest_sha256,
                'worker_mode': 'service-controlled' if getattr(args, 'url', None) else 'shared' if shared else 'separate',
                'rerank_pairs': pairs, 'rerank_max_length': 'service-controlled' if getattr(args, 'url', None) else int(os.getenv('RETRIEVAL_RERANK_MAX_LENGTH', '256')),
                'p95': p95, 'latency_includes_admission_backoff': True, 'admission': dict(stats),
                'threshold_ms': {'query_ms': 150, 'rerank_ms': 1000},
                'passed': complete and not stats['batch_exhausted'] and p95['query_ms'] is not None and p95['rerank_ms'] is not None
                          and p95['query_ms'] <= 150 and p95['rerank_ms'] <= 1000}
    finally:
        if scheduler:
            await scheduler.close()
        else:
            for lane in lanes:
                lane.close()



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--models', required=True, type=Path)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--dtype', choices=['int8', 'fp32'], default='int8')
    parser.add_argument('--iterations', type=int, default=50)
    parser.add_argument('--with-batch', action='store_true')
    parser.add_argument('--url', help='Existing private retrieval HTTPS origin; no extra model copies')
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--ca-file', type=Path)
    parser.add_argument('--retrieval-manifest', type=Path)
    parser.add_argument('--concurrency', type=int)
    parser.add_argument('--rerank-pairs', type=int, default=10)
    parser.add_argument('--max-retries', type=int, default=8)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.iterations < 20:
        parser.error('at least 20 iterations required')
    if args.url:
        origin = urlsplit(args.url)
        if origin.scheme != 'https' or not origin.hostname or origin.path not in {'', '/'} or origin.username or origin.password or origin.query or origin.fragment:
            parser.error('--url must be a private HTTPS origin')
    if args.concurrency is not None and not 1 <= args.concurrency <= 32:
        parser.error('--concurrency must be 1..32')
    if not 1 <= args.rerank_pairs <= 20:
        parser.error('--rerank-pairs must be 1..20')
    if not 0 <= args.max_retries <= 20:
        parser.error('--max-retries must be 0..20')
    os.umask(0o077)
    result = asyncio.run(benchmark(args))
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
