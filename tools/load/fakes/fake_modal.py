"""A fake of the Modal GPU server (``query_path_inference/http_server.py``) for the local load test.

Same routes and response shapes as the real server; no model.  Latency is
``FAKE_LATENCY=zero`` (our own CPU ceiling) or ``prod`` (the measured Modal
times, plan 2026-11-11 and the 11-08/11-11 logs).  ``GET /stats`` returns
per-route counters.  Synthetic and local only (load test 2026-11-17).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

VECTOR_SIZE = 1024
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
@dataclass(frozen=True)
class CapacitySettings:
    mode: str = "zero"
    max_running: int = 45
    queue_limit: int = 400
    prefill_tps: float = 10000
    decode_tps: float = 2304
    sequence_decode_tps: float = 48
    cold_seconds: float = 0
    output_tokens: int = 512
    default_input_tokens: int = 2222

    def __post_init__(self):
        if any(not math.isfinite(n) for n in (self.prefill_tps, self.decode_tps, self.sequence_decode_tps, self.cold_seconds)) or self.default_input_tokens < 0 or self.mode not in {"zero", "prod", "modelled"} or min(self.max_running, self.prefill_tps, self.decode_tps, self.sequence_decode_tps, self.output_tokens) <= 0 or self.queue_limit < 0 or self.cold_seconds < 0:
            raise ValueError("invalid fake GPU capacity settings")

    @classmethod
    def environment(cls):
        return cls(mode=os.getenv("FAKE_LATENCY", "zero"), max_running=int(os.getenv("FAKE_MAX_RUNNING", "45")),
                   queue_limit=int(os.getenv("FAKE_QUEUE_LIMIT", "400")), prefill_tps=float(os.getenv("FAKE_PREFILL_TPS", "10000")),
                   decode_tps=float(os.getenv("FAKE_DECODE_TPS", "2304")), sequence_decode_tps=float(os.getenv("FAKE_SEQUENCE_DECODE_TPS", "48")),
                   cold_seconds=float(os.getenv("FAKE_COLD_SECONDS", "0")), output_tokens=int(os.getenv("FAKE_OUTPUT_TOKENS", "512")),
                   default_input_tokens=int(os.getenv("FAKE_INPUT_TOKENS", "2222")))


class Full(Exception):
    pass


class Capacity:
    """Bounded FIFO admission and shared prefill/decode budgets, one process only."""
    def __init__(self, settings):
        self.settings = settings
        self.running = 0
        self.waiters = []
        self.rejected = 0
        self.completed = 0
        self.prefill_until = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cold_until = time.monotonic() + settings.cold_seconds

    @asynccontextmanager
    async def slot(self):
        waiter = None
        admitted = False
        if self.running >= self.settings.max_running:
            if len(self.waiters) >= self.settings.queue_limit:
                self.rejected += 1
                raise Full()
            waiter = asyncio.get_running_loop().create_future()
            self.waiters.append(waiter)
        else:
            self.running += 1
            admitted = True
        try:
            if waiter is not None:
                await waiter
                admitted = True
            yield
            self.completed += 1
        finally:
            if waiter in self.waiters:
                self.waiters.remove(waiter)
            # Cancellation after a slot handoff must release that slot too.
            handed = waiter is not None and waiter.done() and not waiter.cancelled()
            if admitted or handed:
                while self.waiters:
                    next_waiter = self.waiters.pop(0)
                    if not next_waiter.done():
                        next_waiter.set_result(True)
                        break
                else:
                    self.running -= 1

    async def infer(self, input_tokens, output_tokens):
        if self.settings.mode != "modelled":
            return
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        now = time.monotonic()
        self.prefill_until = max(now, self.prefill_until) + input_tokens / self.settings.prefill_tps
        await asyncio.sleep(self.prefill_until - now)
        remaining = output_tokens
        while remaining > 1e-6:
            now = time.monotonic()
            rate = min(self.settings.sequence_decode_tps, self.settings.decode_tps / max(1, self.running))
            await asyncio.sleep(min(0.05, remaining / rate))
            remaining -= (time.monotonic() - now) * rate

    def stats(self):
        return {"mode": self.settings.mode, "running": self.running, "queue_depth": len(self.waiters),
                "max_running": self.settings.max_running, "queue_limit": self.settings.queue_limit,
                "rejected": self.rejected, "completed": self.completed, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens, "cold": time.monotonic() < self.cold_until}


SETTINGS = CapacitySettings.environment()
LATENCY = SETTINGS.mode
CAPACITY = Capacity(SETTINGS)
_WORD = re.compile(r"[A-Za-z؀-ۿ]{3,}")
STATS: Counter = Counter()
app = FastAPI()


@app.middleware("http")
async def _capacity(request, call_next):
    if request.url.path in ("/health", "/stats"):
        return await call_next(request)
    if time.monotonic() < CAPACITY.cold_until:
        STATS["cold_503"] += 1
        return JSONResponse({"status": "cold"}, status_code=503, headers={"Retry-After": "1"})
    if request.method != "POST" or LATENCY != "modelled":
        return await call_next(request)
    try:
        async with CAPACITY.slot():
            return await call_next(request)
    except Full:
        return JSONResponse({"error": "queue_full"}, status_code=503, headers={"Retry-After": "1"})


def _tokens(text: str) -> list[str]:
    return [token.lower() for token in _WORD.findall(text)][:512]


def _dense(text: str) -> list[float]:
    vector = [0.0] * VECTOR_SIZE
    for token in _tokens(text) or ["empty"]:
        digest = hashlib.blake2b(token.encode(), digest_size=8).digest()
        vector[int.from_bytes(digest[:4], "big") % VECTOR_SIZE] += 1.0 if digest[4] % 2 == 0 else -1.0
    vector[0] += 0.5
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [round(v / norm, 6) for v in vector]


def _sparse(text: str) -> dict:
    indices = sorted({int.from_bytes(hashlib.blake2b(t.encode(), digest_size=4).digest(), "big") % 250_002 for t in _tokens(text)}) or [1]
    return {"indices": indices, "values": [round(0.1 + (i % 7) / 10, 3) for i in indices]}


async def _sleep(seconds: float) -> None:
    if LATENCY == "prod" and seconds > 0:
        await asyncio.sleep(seconds)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    STATS["readyz"] += 1
    return {"status": "ready", **CAPACITY.stats()}


@app.get("/stats")
async def stats():
    return {**CAPACITY.stats(), "calls": dict(STATS)}


@app.post("/v1/hybrid/embeddings")
async def hybrid(request: Request):
    body = await request.json()
    texts = list(body.get("input") or [])
    STATS["hybrid_embeddings"] += 1
    STATS["hybrid_texts"] += len(texts)
    await CAPACITY.infer(sum(max(1, len(t) // 4) for t in texts), 0)
    await _sleep(0.07 + 0.01 * len(texts))
    return {"object": "list", "model": "bge-m3-hybrid-v1", "model_revision": REVISION,
            "data": [{"object": "embedding", "index": i, "embedding": _dense(t), "sparse_embedding": _sparse(t)}
                     for i, t in enumerate(texts)]}


@app.post("/v1/embeddings")
async def dense(request: Request):
    body = await request.json()
    texts = list(body.get("input") or [])
    STATS["embeddings"] += 1
    await CAPACITY.infer(sum(max(1, len(t) // 4) for t in texts), 0)
    await _sleep(0.07)
    return {"object": "list", "model": "bge-m3", "data": [{"object": "embedding", "index": i, "embedding": _dense(t)} for i, t in enumerate(texts)]}


def _scores(query: str, documents: list[str]) -> list[dict]:
    q = set(_tokens(query))
    out = []
    for index, document in enumerate(documents):
        overlap = len(q & set(_tokens(document))) / (len(q) or 1)
        out.append({"index": index, "relevance_score": round(6.0 * overlap - 2.0 + random.uniform(-0.3, 0.3), 5)})
    return out


@app.post("/v1/rerank")
async def rerank(request: Request):
    body = await request.json()
    STATS["rerank"] += 1
    await CAPACITY.infer(max(1, len(json.dumps(body)) // 4), 0)
    if "groups" in body:
        groups = body["groups"]
        STATS["rerank_pairs"] += sum(len(g["documents"]) for g in groups)
        await _sleep(0.12 + 0.004 * sum(len(g["documents"]) for g in groups))
        return {"object": "list", "model": "bge-reranker-v2-m3", "model_revision": REVISION,
                "groups": [{"data": _scores(g["query"], list(g["documents"]))} for g in groups]}
    documents = list(body.get("documents") or [])
    STATS["rerank_pairs"] += len(documents)
    await _sleep(0.12 + 0.004 * len(documents))
    return {"object": "list", "model": "bge-reranker-v2-m3", "model_revision": REVISION, "data": _scores(body.get("query", ""), documents)}


def _fill(schema: dict, prompt: str):
    kind = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return _fill(schema["anyOf"][0], prompt)
    if kind == "object":
        props = schema.get("properties") or {}
        return {name: _fill(sub, prompt) for name, sub in props.items()}
    if kind == "array":
        return []
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        return 0
    words = [w for w in re.findall(r"[A-Za-z]{4,}", prompt) if w.lower() not in {"student", "message", "answer", "course"}]
    return " ".join(words[-6:])[: schema.get("maxLength", 200)] or "eye anatomy"


ANSWER = ("The cornea is the transparent front part of the eye that refracts light {cite}. "
          "It works with the lens to focus light on the retina, and its regular curvature forms a sharp image {cite}. "
          "القرنية هي الجزء الشفاف في مقدمة العين، وبتكسر الضوء وبتساعد العدسة في تركيز الصورة على الشبكية {cite}. "
          "In clinical practice, corneal disease such as keratitis or keratoconus lowers visual acuity.")


def _labels(messages: list) -> list[str]:
    text = json.dumps(messages, ensure_ascii=False)
    return sorted(set(re.findall(r"\[(S[1-9][0-9]?)\]", text)), key=lambda s: int(s[1:]))


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages") or []
    prompt = json.dumps(messages, ensure_ascii=False)
    usage = {"prompt_tokens": len(prompt) // 4, "completion_tokens": 0, "total_tokens": 0}
    fmt = body.get("response_format")
    input_tokens = max(usage["prompt_tokens"], SETTINGS.default_input_tokens)
    output_tokens = min(int(body.get("max_tokens", SETTINGS.output_tokens)), SETTINGS.output_tokens)
    await CAPACITY.infer(input_tokens, max(1, output_tokens))
    if body.get("logprobs"):
        STATS["chat_attachment"] += 1
        await _sleep(0.15)
        top = [{"token": "No", "logprob": -0.1}, {"token": "Yes", "logprob": -2.5}]
        return {"id": "fake", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "No"}, "finish_reason": "length",
                             "logprobs": {"content": [{"token": "No", "logprob": -0.1, "top_logprobs": top}]}}],
                "usage": {**usage, "completion_tokens": 1}}
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        STATS["chat_structured"] += 1
        schema = (fmt.get("json_schema") or {}).get("schema") or {}
        content = json.dumps(_fill(schema, prompt), ensure_ascii=False)
        await _sleep(random.uniform(0.5, 1.2))
    else:
        STATS["chat_answer"] += 1
        labels = _labels(messages)
        cite = f"[{labels[0]}]" if labels else ""
        content = ANSWER.format(cite=cite).replace(" .", ".")
        await _sleep(random.uniform(3.0, 6.0))
    usage["completion_tokens"] = max(1, len(content) // 4)
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    if body.get("stream"):
        STATS["chat_stream"] += 1
        from fastapi.responses import StreamingResponse

        def frames():
            for i in range(0, len(content), 24):
                chunk = {"id": "fake", "model": body.get("model"), "choices": [{"index": 0, "delta": {"content": content[i:i + 24]}, "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'id': 'fake', 'model': body.get('model'), 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
            yield f"data: {json.dumps({'id': 'fake', 'model': body.get('model'), 'choices': [], 'usage': usage})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(frames(), media_type="text/event-stream")
    return {"id": "fake", "object": "chat.completion", "created": int(time.time()), "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": usage}


@app.post("/gpu_scale")
@app.post("/")
async def scale(request: Request):
    STATS["gpu_scale"] += 1
    return {"status": "ok"}
