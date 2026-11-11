"""Direct cross-encoder scoring for the rerank lane (plan 2026-11-11, wave 1A).

Why: ``FlagReranker.compute_score`` (FlagEmbedding 1.4.2) runs one extra
"adjust batch size" forward pass on its longest batch on *every* call and
throws the result away, and our lane tokenized each pair a second time just
to check its length.  Measured on production (2026-11-10/11): the rerank lane
was 75-81% busy while SGLang used 7-12% of its KV cache, so it capped one
container at ~7.5 questions/s.

What it does, and why the scores stay the same:

* every pair is tokenized **once** as ``tokenizer(query, passage)``: the same
  special tokens FlagEmbedding's ``prepare_for_model`` adds for a pair;
* the token length from that one pass is the length check (a pair over
  ``max_length`` refuses its whole request, exactly as before);
* FlagEmbedding truncates only a pair longer than ``max_length``, and those
  never reach the model here, so no pair is truncated in either path;
* pairs are sorted longest first, padded per batch and scored with one forward
  pass per batch under ``torch.inference_mode`` on the model as FlagEmbedding
  prepares it (fp16 on ``cuda:0``, eval);
* the raw logits come back in the input order (FlagEmbedding's default,
  ``normalize=False``).

The container checks this at start-up against ``compute_score`` on fixed
pairs; a difference above ``rerank_direct_parity_max_delta`` keeps the old
scorer (``parity_check``).  ``torch`` is imported only inside the calls, so
the ordering and validation logic is testable without a GPU.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

__all__ = ["DirectPairScorer", "EncodedPairs", "ParityResult", "PARITY_PAIRS", "parity_check"]

#: Fixed pairs of varied length for the start-up parity check (no student text).
PARITY_PAIRS: tuple[tuple[str, str], ...] = (
    ("what is myopia", "Myopia is a refractive error in which parallel rays focus in front of the retina."),
    ("what is myopia", "The cornea is the transparent front part of the eye covering the iris and pupil."),
    ("ما هو الجلوكوما", "Glaucoma is a group of eye diseases that damage the optic nerve, often with raised pressure."),
    ("treatment of diabetic retinopathy", "Panretinal photocoagulation and anti-VEGF injections treat "
     "proliferative diabetic retinopathy; " * 6),
    ("contact lens care", "Daily disposable lenses need no cleaning; reusable lenses need a disinfecting solution."),
    ("visual acuity", "Snellen charts measure visual acuity at six metres. " * 12),
    ("amblyopia", "Amblyopia is reduced vision in one eye from abnormal visual development in childhood."),
    ("pleural effusion", "The photoreceptors are rods and cones in the outer retina."),
)


class PairTokenizer(Protocol):
    def __call__(self, text: Sequence[str], text_pair: Sequence[str], **kwargs: Any) -> Any: ...

    def pad(self, encoded: Any, **kwargs: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class EncodedPairs:
    input_ids: list[list[int]]
    attention_mask: list[list[int]]

    @property
    def lengths(self) -> list[int]:
        return [len(ids) for ids in self.input_ids]


@dataclass(frozen=True, slots=True)
class ParityResult:
    max_delta: float
    passed: bool
    reason: str


class DirectPairScorer:
    """Score (query, passage) pairs with one forward pass per batch."""

    def __init__(self, *, model: Any, tokenizer: PairTokenizer, batch_size: int, max_length: int,
                 device: str = "cuda:0", use_fp16: bool = True) -> None:
        if batch_size < 1 or max_length < 1:
            raise ValueError("batch_size and max_length must be positive")
        self._model = model
        self._tokenizer = tokenizer
        self._batch_size = batch_size
        self._max_length = max_length
        self._device = device
        self._prepared = False
        self._use_fp16 = use_fp16

    @property
    def max_length(self) -> int:
        return self._max_length

    def encode(self, pairs: Sequence[Sequence[str]]) -> EncodedPairs:
        """Tokenize every pair once, with the pair's special tokens and no truncation."""

        if not pairs:
            return EncodedPairs([], [])
        encoded = self._tokenizer([p[0] for p in pairs], [p[1] for p in pairs], padding=False, truncation=False,
                                  add_special_tokens=True)
        input_ids = [list(ids) for ids in encoded["input_ids"]]
        attention = encoded.get("attention_mask") if hasattr(encoded, "get") else None
        attention_mask = [list(m) for m in attention] if attention is not None else [[1] * len(ids) for ids in input_ids]
        return EncodedPairs(input_ids=input_ids, attention_mask=attention_mask)

    def _prepare_model(self) -> None:
        # FlagEmbedding prepares the model inside each compute_score call;
        # here it is done once.  Same device, dtype and eval mode.
        if self._prepared:
            return
        if self._use_fp16 and hasattr(self._model, "half"):
            self._model.half()
        if hasattr(self._model, "to"):
            self._model.to(self._device)
        if hasattr(self._model, "eval"):
            self._model.eval()
        self._prepared = True

    def batches(self, encoded: EncodedPairs) -> list[list[int]]:
        """Indices grouped into batches, longest first (as FlagEmbedding sorts)."""

        order = sorted(range(len(encoded.input_ids)), key=lambda i: -encoded.lengths[i])
        return [order[start:start + self._batch_size] for start in range(0, len(order), self._batch_size)]

    def score_encoded(self, encoded: EncodedPairs, forward: Callable[[EncodedPairs, list[int]], list[float]] | None = None
                      ) -> list[float]:
        """Logits in input order; ``forward`` is injectable for tests."""

        scores: list[float | None] = [None] * len(encoded.input_ids)
        run = forward or self._forward
        for batch in self.batches(encoded):
            for index, value in zip(batch, run(encoded, batch)):
                scores[index] = float(value)
        if any(value is None or not math.isfinite(value) for value in scores):
            raise RuntimeError("direct reranker returned an invalid score")
        return [float(value) for value in scores]  # type: ignore[arg-type]

    def _forward(self, encoded: EncodedPairs, batch: list[int]) -> list[float]:
        import torch  # the GPU image only

        self._prepare_model()
        padded = self._tokenizer.pad(
            {"input_ids": [encoded.input_ids[i] for i in batch],
             "attention_mask": [encoded.attention_mask[i] for i in batch]},
            padding=True, return_tensors="pt",
        )
        inputs = {key: value.to(self._device) for key, value in padded.items()}
        with torch.inference_mode():
            logits = self._model(**inputs, return_dict=True).logits.view(-1).float()
        return logits.cpu().tolist()


def parity_check(*, direct: DirectPairScorer, reference: Callable[[list[list[str]]], Sequence[float]],
                 max_delta: float, pairs: Sequence[tuple[str, str]] = PARITY_PAIRS) -> ParityResult:
    """Compare the direct logits with ``compute_score`` on fixed pairs; never raises."""

    try:
        as_lists = [[q, p] for q, p in pairs]
        expected = [float(v) for v in reference(as_lists)]
        got = direct.score_encoded(direct.encode(as_lists))
        if len(expected) != len(got):
            return ParityResult(math.inf, False, "count_mismatch")
        delta = max(abs(a - b) for a, b in zip(expected, got))
        return ParityResult(delta, delta <= max_delta, "within" if delta <= max_delta else "delta_too_large")
    except Exception as error:  # noqa: BLE001 - any failure keeps the old scorer
        return ParityResult(math.inf, False, f"error_{type(error).__name__}".lower()[:60])
