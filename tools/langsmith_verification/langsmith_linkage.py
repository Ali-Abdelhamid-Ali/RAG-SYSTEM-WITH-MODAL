"""Explicit, fail-closed LangSmith readback; no client construction or generation.

Live callers must supply a client with bounded request timeouts and an outer
wall deadline. The retry budget does not cancel an in-flight SDK operation.
Only ``verify_linkage`` performs SDK calls. Only ``write_verification_receipt``
writes a file. Errors expose fixed codes, never SDK messages or model text.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
from uuid import UUID

from tools.student_simulation.questions import load_question_file

SCOPE = "final_answer_with_prompt_context"
CONTRACT = "raven-bridge-reply-text/1"
MAX_RUNS = 1024
MAX_INVOCATIONS = 16
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_KINDS = {"answer", "query_rewrite", "title", "summary"}
_NAMES = {
    "rag_answer_job", "queue_wait", "retrieval", "embedding", "qdrant_search",
    "rerank", "neighbor_lookup", "prompt_build", "delivery", "feedback",
    "generation", "query_rewrite", "model_run:title", "model_run:summary",
}
_ROW_KEYS = {"id", "trace_id", "parent_run_id", "name", "dotted_order",
             "invocation_id", "invocation_kind", "inputs_sha256", "outputs_sha256"}


class LinkageRefused(ValueError):
    """A fixed refusal code; no captured exception or SDK response is attached."""


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise LinkageRefused(code)


def _keys(value: object, keys: set[str]) -> dict:
    _require(type(value) is dict and set(value) == keys, "shape_invalid")
    return value


def _get(value: object, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _uuid(value: object, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if type(value) is UUID:
        return str(value)
    _require(type(value) is str, "uuid_invalid")
    try:
        result = str(UUID(value))
    except (ValueError, AttributeError):
        raise LinkageRefused("uuid_invalid") from None
    _require(result == value, "uuid_invalid")
    return result


def _digest(value: object) -> str:
    _require(type(value) is str and _HASH.fullmatch(value) is not None, "digest_invalid")
    return value


def _uint(value: object) -> int:
    _require(type(value) is int and 0 <= value <= 2**63 - 1, "count_invalid")
    return value


def _primitive(value: object, depth: int = 0, budget: list[int] | None = None) -> None:
    budget = [0] if budget is None else budget
    budget[0] += 1
    _require(depth <= 32 and budget[0] <= 100_000, "payload_bound")
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float:
        _require(math.isfinite(value), "payload_invalid")
        return
    if type(value) is str:
        _require(len(value) <= MAX_ARTIFACT_BYTES, "payload_bound")
        value.encode("utf-8")
        return
    _require(type(value) in (dict, list), "payload_invalid")
    _require(len(value) <= 100_000, "payload_bound")
    for key, item in (value.items() if type(value) is dict else enumerate(value)):
        if type(value) is dict:
            _require(type(key) is str, "payload_invalid")
        _primitive(item, depth + 1, budget)


def canonical_bytes(value: object) -> bytes:
    _primitive(value)
    data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    _require(len(data) <= MAX_ARTIFACT_BYTES, "payload_bound")
    return data


def canonical_sha256(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _text(value: object) -> dict:
    _require(type(value) is str, "text_missing")
    _require(len(value) <= MAX_ARTIFACT_BYTES, "payload_bound")
    encoded = value.encode("utf-8")
    return {"characters": len(value), "utf8_bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}


def _text_matches(value: object, expected: object) -> None:
    expected = _keys(expected, {"characters", "utf8_bytes", "sha256"})
    _uint(expected["characters"])
    _uint(expected["utf8_bytes"])
    _digest(expected["sha256"])
    _require(_text(value) == expected, "text_mismatch")


def _no_symlink_path(path: Path) -> None:
    _require(path.is_absolute() and ".." not in path.parts, "path_refused")
    for part in (*reversed(path.parents), path):
        _require(not stat.S_ISLNK(part.lstat().st_mode), "path_refused")


def _read_artifact(path: Path, expected_sha256: str) -> bytes:
    _digest(expected_sha256)
    _no_symlink_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_ARTIFACT_BYTES, "artifact_refused")
        data = stream.read(MAX_ARTIFACT_BYTES + 1)
        after = os.fstat(stream.fileno())
    _require(len(data) <= MAX_ARTIFACT_BYTES and (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
             == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), "artifact_changed")
    _require(hashlib.sha256(data).hexdigest() == expected_sha256, "artifact_digest_mismatch")
    return data


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_key")
        result[key] = value
    return result


@dataclass(frozen=True, repr=False)
class VerificationRequest:
    dataset_path: Path
    dataset_sha256: str
    case_id: str
    commit: str
    rubric_path: Path
    rubric_id: str
    rubric_sha256: str
    score: float
    verdict: str
    observation: Mapping[str, object] = field(repr=False)
    export_receipt_path: Path = field(repr=False)
    export_receipt_sha256: str


@dataclass(frozen=True)
class ReadPolicy:
    attempts: int = 3
    seconds: float = 5.0
    interval: float = 0.1

    def validate(self) -> None:
        _require(type(self.attempts) is int and 1 <= self.attempts <= 10, "read_policy_invalid")
        _require(type(self.seconds) in (float, int) and math.isfinite(self.seconds) and 0 < self.seconds <= 60,
                 "read_policy_invalid")
        _require(type(self.interval) in (float, int) and math.isfinite(self.interval) and 0 <= self.interval <= 1,
                 "read_policy_invalid")


def _dataset_question(request: VerificationRequest, loader: Callable | None) -> str:
    _read_artifact(request.dataset_path, request.dataset_sha256)
    if loader is None:
        loader = load_question_file
    loaded = loader(request.dataset_path)
    _require(_get(loaded, "sha256") == request.dataset_sha256, "dataset_binding_mismatch")
    question_file = _get(loaded, "file")
    _require(_get(question_file, "schema_id") == "student-simulation-questions/1", "dataset_schema_invalid")
    questions = _get(question_file, "questions")
    _require(type(questions) in (tuple, list) and 1 <= len(questions) <= 20, "dataset_shape_invalid")
    matches = [row for row in questions if _get(row, "id") == request.case_id]
    _require(len(matches) == 1, "case_missing_or_ambiguous")
    question = _get(matches[0], "text")
    _require(type(question) is str and bool(question) and question == question.strip()
             and not any(char in question for char in ("\u00a0", "\r", "<", ">")), "question_shape_unsupported")
    _text(question)
    _read_artifact(request.dataset_path, request.dataset_sha256)
    return question


def _receipt(request: VerificationRequest) -> dict:
    raw = _read_artifact(request.export_receipt_path, request.export_receipt_sha256)
    data = json.loads(raw, object_pairs_hook=_unique_pairs)
    _keys(data, {"schema", "verification_scope", "state", "root_run_id", "job_id", "payloads_sha256",
                 "redaction_mode", "completeness", "runs"})
    _require(data["schema"] == "raven-langsmith-export-attempt/1" and data["verification_scope"] == SCOPE,
             "receipt_contract_invalid")
    _require(data["state"] in ("prepared", "export_attempted") and data["redaction_mode"] == "full",
             "receipt_mode_invalid")
    complete = _keys(data["completeness"], {"complete", "reasons", "expected"})
    _require(complete["complete"] is True and complete["reasons"] == [], "receipt_incomplete")
    root = _uuid(data["root_run_id"])
    _uuid(data["job_id"])
    rows = data["runs"]
    _require(type(rows) is list and 1 <= len(rows) <= MAX_RUNS, "run_bound")
    _require(canonical_sha256(rows) == _digest(data["payloads_sha256"]), "payload_digest_mismatch")
    _require(request.export_receipt_path.name == f"{root}.{data['payloads_sha256']}.json", "receipt_filename_invalid")
    seen: dict[str, dict] = {}
    for index, row in enumerate(rows):
        _keys(row, _ROW_KEYS)
        rid = _uuid(row["id"])
        parent = _uuid(row["parent_run_id"], nullable=True)
        _require(rid not in seen and row["trace_id"] == root, "run_graph_invalid")
        _require((index == 0 and rid == root and parent is None and row["name"] == "rag_answer_job")
                 or (index > 0 and parent in seen), "run_graph_invalid")
        dotted = row["dotted_order"]
        _require(type(dotted) is str and len(dotted) <= 4096, "run_graph_invalid")
        prefix = "" if parent is None else seen[parent]["dotted_order"] + "."
        suffix = dotted[len(prefix):] if dotted.startswith(prefix) else ""
        _require(re.fullmatch(r"[0-9]{8}T[0-9]{12}Z" + re.escape(rid), suffix) is not None, "run_graph_invalid")
        _require(row["name"] in _NAMES, "run_name_unknown")
        inv = _uuid(row["invocation_id"], nullable=True)
        kind = row["invocation_kind"]
        _require((inv is None and kind is None) or (inv is not None and kind in _KINDS), "invocation_binding_invalid")
        model_names = {"answer": "generation", "query_rewrite": "query_rewrite", "title": "model_run:title", "summary": "model_run:summary"}
        _require((inv is not None and model_names[kind] == row["name"])
                 or (inv is None and row["name"] not in model_names.values()), "invocation_binding_invalid")
        _digest(row["inputs_sha256"])
        _digest(row["outputs_sha256"])
        seen[rid] = row
    return data


def _collect_runs(root: object) -> dict[str, object]:
    result: dict[str, object] = {}
    pending = [root]
    while pending:
        run = pending.pop()
        rid = _uuid(_get(run, "id"))
        _require(rid not in result and len(result) < MAX_RUNS, "actual_run_graph_invalid")
        result[rid] = run
        children = _get(run, "child_runs")
        if children is not None:
            _require(type(children) in (list, tuple) and len(children) <= MAX_RUNS, "actual_run_graph_invalid")
            _require(len(pending) + len(children) + len(result) <= MAX_RUNS, "run_bound")
            pending.extend(children)
    return result


def _context_expectation(context: object) -> dict:
    _require(type(context) is list and len(context) <= 20, "context_invalid")
    items = []
    for rank, source in enumerate(context, 1):
        _require(type(source) is dict and source.get("rank") == rank and source.get("label") == f"S{rank}", "context_invalid")
        text = source.get("text")
        summary = _text(text)
        _require(summary["characters"] <= 32768, "context_bound")
        _require(all(source.get(key) == value for key, value in summary.items()), "context_invalid")
        metadata = source.get("metadata")
        _require(type(metadata) is dict, "context_invalid")
        parts = source.get("parts")
        _require(type(parts) is list and 1 <= len(parts) <= 3, "context_invalid")
        part_rows = []
        last_end = 0
        last_chunk = -1
        seed_count = 0
        for part in parts:
            _require(type(part) is dict, "context_invalid")
            start, end, chunk = (_uint(part.get(key)) for key in ("start", "end", "chunk_index"))
            _require(last_end <= start < end <= len(text) and chunk > last_chunk, "context_invalid")
            _require(type(part.get("seed")) is bool, "context_invalid")
            seed_count += part["seed"]
            part_text = text[start:end]
            _require(part.get("text") == part_text, "context_invalid")
            part_summary = _text(part_text)
            _require(all(part.get(key) == value for key, value in part_summary.items()), "context_invalid")
            for key in ("pages", "source_spans"):
                _require(type(part.get(key)) is list and len(part[key]) <= 256, "context_bound")
            part_rows.append({"chunk_index": chunk, "start": start, "end": end, **part_summary})
            last_end, last_chunk = end, chunk
        _require(seed_count == 1, "context_invalid")
        for key in ("pages", "source_spans"):
            _require(type(metadata.get(key)) is list and len(metadata[key]) <= 256, "context_bound")
        items.append({"rank": rank, "label": f"S{rank}", **summary, "parts": part_rows,
                      "pages_count": len(metadata["pages"]), "source_spans_count": len(metadata["source_spans"])})
    total_parts = sum(len(item["parts"]) for item in items)
    total_bytes = sum(item["utf8_bytes"] for item in items)
    _require(total_parts <= 60 and total_bytes <= 65535, "context_bound")
    return {"source_count": len(items), "part_count": total_parts, "text_utf8_bytes": total_bytes,
            "ordered_text_sha256": canonical_sha256(items), "items": items}


def _prompt_expectation(messages: object) -> list[dict]:
    _require(type(messages) is list and len(messages) <= 64, "prompt_invalid")
    rows = []
    for message in messages:
        _keys(message, {"role", "content"})
        _require(message["role"] in {"system", "user", "assistant"}, "prompt_invalid")
        summary = _text(message["content"])
        _require(summary["characters"] <= 32768, "prompt_bound")
        rows.append({"role": message["role"], **summary})
    return rows


def _expectations(receipt: dict, actual: dict[str, object], question: str) -> None:
    raw_expected = receipt["completeness"]["expected"]
    base_keys = {"lifecycle_started", "loss_detected", "expected_final_invocation_id", "final_binding_id",
                 "no_answer_reason", "question", "final_answer", "starts", "completions"}
    # ``rejected_answer_ids`` (2026-11-08) is optional so older receipts verify.
    optional = {"rejected_answer_ids"} if type(raw_expected) is dict and "rejected_answer_ids" in raw_expected else set()
    expected = _keys(raw_expected, base_keys | optional)
    _require(expected["lifecycle_started"] is True and expected["loss_detected"] is False, "lifecycle_incomplete")
    root = actual[receipt["root_run_id"]]
    inputs, outputs = _get(root, "inputs"), _get(root, "outputs")
    _require(inputs.get("question") == question, "question_mismatch")
    _text_matches(question, expected["question"])
    _text_matches(outputs.get("final_answer"), expected["final_answer"])
    starts, completions = expected["starts"], expected["completions"]
    _require(type(starts) is list and type(completions) is list and len(starts) <= MAX_INVOCATIONS
             and len(completions) <= MAX_INVOCATIONS, "invocation_bound")
    by_start, by_finish, by_run = {}, {}, {}
    for row in starts:
        _keys(row, {"run_id", "kind", "prompt_snapshot_complete", "prompt", "context"})
        rid = _uuid(row["run_id"])
        _require(rid not in by_start and row["kind"] in _KINDS and type(row["prompt_snapshot_complete"]) is bool,
                 "invocation_expectation_invalid")
        by_start[rid] = row
    for row in completions:
        _keys(row, {"run_id", "kind", "outcome", "raw_completion"})
        rid = _uuid(row["run_id"])
        _require(rid not in by_finish and row["kind"] in _KINDS
                 and row["outcome"] in {"succeeded", "failed", "cancelled", "uncertain"}, "invocation_expectation_invalid")
        by_finish[rid] = row
    for row in receipt["runs"]:
        if row["invocation_id"] is not None:
            rid = row["invocation_id"]
            _require(rid not in by_run, "invocation_binding_invalid")
            by_run[rid] = row
    _require(set(by_start) == set(by_finish) == set(by_run), "invocations_missing")
    for rid, start in by_start.items():
        finish, row = by_finish[rid], by_run[rid]
        run = actual[row["id"]]
        run_inputs, run_outputs = _get(run, "inputs"), _get(run, "outputs")
        _require(start["kind"] == finish["kind"] == row["invocation_kind"], "invocation_binding_invalid")
        _require(_get(run, "extra")["metadata"].get("run_outcome") == finish["outcome"], "invocation_outcome_mismatch")
        if start["prompt"] is not None:
            _require(start["prompt_snapshot_complete"] is True
                     and canonical_bytes(_prompt_expectation(run_inputs.get("messages"))) == canonical_bytes(start["prompt"]), "prompt_mismatch")
        if start["context"] is not None:
            _require(canonical_bytes(_context_expectation(run_inputs.get("context"))) == canonical_bytes(start["context"]), "context_mismatch")
        if finish["raw_completion"] is not None:
            _require(start["kind"] == "answer", "raw_scope_invalid")
            choices = run_outputs.get("choices")
            _require(type(choices) is list and len(choices) == 1, "raw_missing")
            message = choices[0].get("message")
            _require(type(message) is dict and message.get("role") == "assistant", "raw_missing")
            _text_matches(message.get("content"), finish["raw_completion"])
    final = _uuid(expected["expected_final_invocation_id"], nullable=True)
    binding = _uuid(expected["final_binding_id"], nullable=True)
    answer_ids = {rid for rid, row in by_start.items() if row["kind"] == "answer"}
    if final is None:
        _require(binding is None and expected["no_answer_reason"] in {"clarification", "course_choice"}
                 and not answer_ids, "no_answer_unproven")
    else:
        _require(binding == final and expected["no_answer_reason"] is None and final in answer_ids, "final_binding_mismatch")
        rejected = {_uuid(rid) for rid in expected.get("rejected_answer_ids") or ()}
        _require(all(by_finish[rid]["outcome"] == "failed" or rid in rejected for rid in answer_ids - {final}),
                 "prior_answer_outcome_invalid")
        start, finish = by_start[final], by_finish[final]
        _require(start["prompt_snapshot_complete"] is True and start["prompt"] is not None
                 and start["context"] is not None and finish["raw_completion"] is not None
                 and finish["outcome"] == "succeeded", "final_invocation_incomplete")


def _private_trace_url(root: object, root_id: str) -> str:
    # SDK Run.url is _host_url + app_path; no SDK URL builder/network fallback.
    url = _get(root, "url")
    _require(type(url) is str and len(url) <= 512, "trace_url_missing")
    parsed = urlsplit(url)
    _require(parsed.scheme == "https" and parsed.hostname in {"smith.langchain.com", "eu.smith.langchain.com"}
             and parsed.netloc == parsed.hostname and not parsed.fragment
             and parsed.query in ("", "poll=true"), "trace_url_invalid")
    uuid_pattern = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    _require(re.fullmatch(r"/o/" + uuid_pattern + r"/projects/p/" + uuid_pattern + r"/r/" + re.escape(root_id), parsed.path)
             is not None, "trace_url_invalid")
    return url


def _verify_trace(root: object, receipt: dict, question: str, observation: Mapping) -> tuple[str, int]:
    actual = _collect_runs(root)
    _require(set(actual) == {row["id"] for row in receipt["runs"]}, "runs_missing_or_extra")
    _require(_uuid(_get(root, "id")) == receipt["root_run_id"], "root_mismatch")
    for row in receipt["runs"]:
        run = actual[row["id"]]
        # SDK Run.end_time is Optional[datetime]; absent completion is not proof.
        _require(isinstance(_get(run, "end_time"), datetime), "run_end_unobserved")
        _require(_uuid(_get(run, "trace_id")) == row["trace_id"]
                 and _uuid(_get(run, "parent_run_id"), nullable=True) == row["parent_run_id"]
                 and _get(run, "name") == row["name"] and _get(run, "dotted_order") == row["dotted_order"], "run_binding_mismatch")
        inputs, outputs = _get(run, "inputs"), _get(run, "outputs")
        _require(type(inputs) is dict and type(outputs) is dict, "run_payload_missing")
        _require(canonical_sha256(inputs) == row["inputs_sha256"] and canonical_sha256(outputs) == row["outputs_sha256"], "run_payload_mismatch")
        metadata = _get(run, "extra")
        _require(type(metadata) is dict and type(metadata.get("metadata")) is dict, "run_metadata_missing")
        metadata = metadata["metadata"]
        _require(_uuid(metadata.get("run_id"), nullable=True) == row["invocation_id"]
                 and metadata.get("invocation_kind") == row["invocation_kind"], "invocation_binding_mismatch")
        if row["invocation_id"] is not None:
            outcome = metadata.get("run_outcome")
            error = _get(run, "error")
            _require((outcome == "succeeded" and error is None)
                     or (outcome in {"failed", "cancelled", "uncertain"}
                         and type(error) is str and bool(error)), "model_state_inconsistent")
    root_metadata = _get(root, "extra")["metadata"]
    _require(_uuid(root_metadata.get("job_id")) == receipt["job_id"] and root_metadata.get("redaction_mode") == "full", "root_job_mismatch")
    _require(root_metadata.get("job_state") == "delivered" and _get(root, "error") is None, "root_state_inconsistent")
    _expectations(receipt, actual, question)
    final = _get(root, "outputs")["final_answer"]
    rendered = "<p>" + html.escape(final).replace("\n", "<br>") + "</p>"
    body = re.sub(r"<br\s*/?>", "\n", rendered[3:-4])
    _require("<" not in body and ">" not in body, "delivery_shape_unsupported")
    delivered = _text(html.unescape(body))
    _require(delivered["sha256"] == observation["reply_text_sha256"]
             and delivered["utf8_bytes"] == observation["reply_text_utf8_bytes"], "delivery_mismatch")
    return _private_trace_url(root, receipt["root_run_id"]), len(actual)


def _bounded_read(read: Callable, verify: Callable, policy: ReadPolicy, clock: Callable, sleep: Callable) -> Any:
    deadline = clock() + policy.seconds
    for attempt in range(policy.attempts):
        if clock() >= deadline:
            break
        try:
            value = read()
            verified = verify(value)
            _require(clock() <= deadline, "readback_deadline")
            return verified
        except Exception:
            # SDK failures may contain SQL, prompts or credentials; never retain them.
            pass
        if attempt + 1 < policy.attempts:
            remaining = deadline - clock()
            if remaining > 0:
                sleep(min(policy.interval, remaining))
    raise LinkageRefused("readback_unverified") from None


def verify_linkage(request: VerificationRequest, *, client: object, dataset_loader: Callable | None = None,
                   policy: ReadPolicy = ReadPolicy(), clock: Callable = time.monotonic,
                   sleep: Callable = time.sleep) -> dict:
    """Read the actual root, verify delivery, create feedback once, read it back.

This function does not write its result. Publication failure must not be called
verification success. Never retry the entire operation after ambiguous create.
"""
    try:
        policy.validate()
        _require(_ID.fullmatch(request.case_id) is not None and _ID.fullmatch(request.rubric_id) is not None, "identifier_invalid")
        _require(re.fullmatch(r"[0-9a-f]{40}", request.commit) is not None, "commit_invalid")
        _require(type(request.score) in (int, float) and math.isfinite(request.score) and 0 <= request.score <= 1
                 and request.verdict in {"pass", "fail"}, "evaluation_invalid")
        question = _dataset_question(request, dataset_loader)
        _read_artifact(request.rubric_path, request.rubric_sha256)
        receipt = _receipt(request)
        observation = request.observation
        _require(observation.get("question_id") == request.case_id and observation.get("job_status") == "delivered"
                 and _uuid(observation.get("job_id")) == receipt["job_id"], "observation_binding_invalid")
        reply_id = observation.get("reply_message_id")
        _require(type(reply_id) is str and re.fullmatch(r"[A-Za-z0-9._@:-]{1,140}", reply_id) is not None, "reply_id_invalid")
        _require(observation.get("reply_text_contract") == CONTRACT and observation.get("reply_text_complete") is True, "delivery_incomplete")
        _digest(observation.get("reply_text_sha256"))
        _uint(observation.get("reply_text_utf8_bytes"))
        root_id = receipt["root_run_id"]
        url, count = _bounded_read(lambda: client.read_run(root_id, load_child_runs=True),
            lambda run: _verify_trace(run, receipt, question, observation), policy, clock, sleep)
        value = {"case_id": request.case_id, "dataset_sha256": request.dataset_sha256, "commit": request.commit,
                 "rubric_id": request.rubric_id, "rubric_sha256": request.rubric_sha256,
                 "verification_scope": SCOPE, "verdict": request.verdict}
        # No automatic retry, background queue or alternate root. A create error
        # is ambiguous: refuse; a caller must not interpret it as absent feedback.
        try:
            created = client.create_feedback(run_id=root_id, key="raven_answer_evaluation", score=request.score,
                value=value, stop_after_attempt=1)
            feedback_id = _uuid(_get(created, "id"))
        except Exception:
            raise LinkageRefused("feedback_create_ambiguous") from None

        def verify_feedback(feedback: object) -> bool:
            _require(_uuid(_get(feedback, "id")) == feedback_id and _uuid(_get(feedback, "run_id")) == root_id
                     and _get(feedback, "key") == "raven_answer_evaluation"
                     and type(_get(feedback, "score")) in (int, float) and _get(feedback, "score") == request.score
                     and canonical_bytes(_get(feedback, "value")) == canonical_bytes(value), "feedback_mismatch")
            return True

        _bounded_read(lambda: client.read_feedback(feedback_id), verify_feedback, policy, clock, sleep)
        return {"schema": "raven-langsmith-linkage-verification/1", "complete": True,
                "verification_scope": SCOPE, "root_run_id": root_id, "job_id": receipt["job_id"],
                "reply_message_id": reply_id, "reply_text_contract": CONTRACT,
                "reply_text_sha256": observation["reply_text_sha256"], "reply_text_utf8_bytes": observation["reply_text_utf8_bytes"],
                **value, "score": request.score, "feedback_id": feedback_id, "run_count": count,
                "export_receipt_sha256": request.export_receipt_sha256, "payloads_sha256": receipt["payloads_sha256"],
                "private_trace_url": url}
    except LinkageRefused:
        raise
    except Exception:
        raise LinkageRefused("verification_refused") from None


def write_verification_receipt(directory: Path, result: dict) -> Path:
    """Publish a verifier result exclusively; the caller must not log text here."""
    temporary: str | None = None
    try:
        _no_symlink_path(directory)
        info = directory.stat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077, "output_directory_refused")
        # A closed projection prevents accidental addition of question/context text.
        _keys(result, {"schema", "complete", "verification_scope", "root_run_id", "job_id", "reply_message_id",
            "reply_text_contract", "reply_text_sha256", "reply_text_utf8_bytes", "case_id", "dataset_sha256", "commit",
            "rubric_id", "rubric_sha256", "verdict", "score", "feedback_id", "run_count", "export_receipt_sha256",
            "payloads_sha256", "private_trace_url"})
        _require(result["schema"] == "raven-langsmith-linkage-verification/1" and result["complete"] is True, "result_invalid")
        root_id, feedback_id = _uuid(result["root_run_id"]), _uuid(result["feedback_id"])
        _uuid(result["job_id"])
        _require(result["verification_scope"] == SCOPE and result["reply_text_contract"] == CONTRACT, "result_invalid")
        _require(type(result["reply_message_id"]) is str
                 and re.fullmatch(r"[A-Za-z0-9._@:-]{1,140}", result["reply_message_id"]) is not None, "result_invalid")
        for key in ("case_id", "rubric_id"):
            _require(type(result[key]) is str and _ID.fullmatch(result[key]) is not None, "result_invalid")
        for key in ("dataset_sha256", "rubric_sha256", "export_receipt_sha256", "payloads_sha256", "reply_text_sha256"):
            _digest(result[key])
        _require(type(result["commit"]) is str and re.fullmatch(r"[0-9a-f]{40}", result["commit"]) is not None, "result_invalid")
        _require(result["verdict"] in {"pass", "fail"} and type(result["score"]) in (int, float)
                 and math.isfinite(result["score"]) and 0 <= result["score"] <= 1, "result_invalid")
        _uint(result["reply_text_utf8_bytes"])
        _require(1 <= _uint(result["run_count"]) <= MAX_RUNS, "result_invalid")
        _private_trace_url({"url": result["private_trace_url"]}, root_id)
        target = directory / f"{root_id}.{feedback_id}.verified.json"
        fd, temporary = tempfile.mkstemp(prefix=".linkage-", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(canonical_bytes(result) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target, follow_symlinks=False)
        return target
    except Exception:
        raise LinkageRefused("receipt_publication_refused") from None
    finally:
        if temporary is not None:
            os.unlink(temporary)
