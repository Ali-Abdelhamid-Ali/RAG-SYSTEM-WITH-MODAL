"""Synthetic SDK objects only: no Client, application, tracing or network."""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from tools.langsmith_verification import langsmith_linkage as m


def uid(number):
    return str(UUID(int=number))


def run(number, *, parent=None, name="retrieval", invocation=None, kind=None, inputs=None, outputs=None):
    rid = uid(number)
    segment = "20261013T120000000000Z" + rid
    return {"id": rid, "trace_id": uid(1), "parent_run_id": None if parent is None else parent["id"],
            "name": name, "dotted_order": segment if parent is None else parent["dotted_order"] + "." + segment,
            "inputs": inputs or {}, "outputs": outputs or {}, "child_runs": [],
            "end_time": datetime(2026, 10, 13, 12, 1, tzinfo=timezone.utc), "error": None,
            "extra": {"metadata": {} if invocation is None else {
                "run_id": invocation, "invocation_kind": kind, "run_outcome": "succeeded"}}}


def source(rank, text):
    return {"rank": rank, "label": f"S{rank}", "text": text, **m._text(text),
            "metadata": {"pages": [rank], "source_spans": [], "owner_key": "d" * 64},
            "parts": [{"chunk_index": rank, "seed": True, "start": 0, "end": len(text),
                       "text": text, **m._text(text), "pages": [rank], "source_spans": []}]}


class FakeClient:
    def __init__(self, root):
        self.root = root
        self.calls = []
        self.feedback = None
        self.feedback_reads_missing = 0
        self.create_error = False
        self.feedback_mutate = lambda value: value

    def read_run(self, rid, *, load_child_runs):
        self.calls.append(("read_run", rid, load_child_runs))
        return copy.deepcopy(self.root)

    def create_feedback(self, **kwargs):
        self.calls.append(("create_feedback", kwargs))
        assert kwargs["stop_after_attempt"] == 1
        assert "trace_id" not in kwargs
        if self.create_error:
            raise RuntimeError("PRIVATE-CANARY question SQL password")
        self.feedback = {"id": uid(5000), "run_id": kwargs["run_id"], "key": kwargs["key"],
                         "value": copy.deepcopy(kwargs["value"]), "score": kwargs["score"]}
        return SimpleNamespace(id=UUID(uid(5000)))

    def read_feedback(self, fid):
        self.calls.append(("read_feedback", fid))
        if self.feedback_reads_missing:
            self.feedback_reads_missing -= 1
            raise RuntimeError("PRIVATE-CANARY response unavailable")
        return self.feedback_mutate(copy.deepcopy(self.feedback))


@pytest.fixture
def case(tmp_path):
    question = "Synthetic question canary?"
    final = "Final canary & <literal>\nالسطر الثاني\r"
    raw = "Provider canary before postprocessing"
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps({"questions": [{"id": "case-one", "text": question}]}))
    rubric = tmp_path / "rubric.json"
    rubric.write_text('{"id":"rubric-one","version":1}')
    root = run(1, name="rag_answer_job", inputs={"question": question}, outputs={"final_answer": final})
    root["extra"]["metadata"] = {"job_id": uid(10), "redaction_mode": "full", "job_state": "delivered"}
    root["url"] = f"https://smith.langchain.com/o/{uid(11)}/projects/p/{uid(12)}/r/{uid(1)}"
    model = run(2, parent=root, name="generation", invocation=uid(20), kind="answer",
                inputs={"messages": [{"role": "user", "content": question}],
                        "context": [source(1, "First chunk canary"), source(2, "Second chunk canary")]},
                outputs={"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": raw}}]})
    root["child_runs"] = [model]
    expected = {"lifecycle_started": True, "loss_detected": False,
                "expected_final_invocation_id": uid(20), "final_binding_id": uid(20), "no_answer_reason": None,
                "question": m._text(question), "final_answer": m._text(final),
                "starts": [{"run_id": uid(20), "kind": "answer", "prompt_snapshot_complete": True,
                            "prompt": m._prompt_expectation(model["inputs"]["messages"]),
                            "context": m._context_expectation(model["inputs"]["context"])}],
                "completions": [{"run_id": uid(20), "kind": "answer", "outcome": "succeeded", "raw_completion": m._text(raw)}]}
    receipt = {"schema": "raven-langsmith-export-attempt/1", "verification_scope": m.SCOPE, "state": "prepared",
               "root_run_id": uid(1), "job_id": uid(10), "payloads_sha256": "0" * 64, "redaction_mode": "full",
               "completeness": {"complete": True, "reasons": [], "expected": expected}, "runs": []}
    observation = {"question_id": "case-one", "job_id": uid(10), "job_status": "delivered", "reply_message_id": "reply-actual-1",
                   "reply_text_contract": m.CONTRACT, "reply_text_complete": True,
                   "reply_text_sha256": m._text(final)["sha256"], "reply_text_utf8_bytes": m._text(final)["utf8_bytes"]}
    request = m.VerificationRequest(dataset, hashlib.sha256(dataset.read_bytes()).hexdigest(), "case-one", "a" * 40,
        rubric, "rubric-one", hashlib.sha256(rubric.read_bytes()).hexdigest(), 1.0, "pass", observation, tmp_path / "pending", "0" * 64)

    def save(*, rehash_runs=True):
        nonlocal request
        if rehash_runs:
            ordered = [root, *root["child_runs"]]
            receipt["runs"] = [{"id": row["id"], "trace_id": row["trace_id"], "parent_run_id": row["parent_run_id"],
                                "name": row["name"], "dotted_order": row["dotted_order"],
                                "invocation_id": row["extra"]["metadata"].get("run_id"),
                                "invocation_kind": row["extra"]["metadata"].get("invocation_kind"),
                                "inputs_sha256": m.canonical_sha256(row["inputs"]),
                                "outputs_sha256": m.canonical_sha256(row["outputs"])} for row in ordered]
        receipt["payloads_sha256"] = m.canonical_sha256(receipt["runs"])
        path = tmp_path / f"{uid(1)}.{receipt['payloads_sha256']}.json"
        path.write_bytes(m.canonical_bytes(receipt))
        request = replace(request, export_receipt_path=path, export_receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        return request

    def loader(path):
        payload = json.loads(path.read_bytes())
        return SimpleNamespace(sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                               file=SimpleNamespace(schema_id="student-simulation-questions/1",
                                                    questions=[SimpleNamespace(**row) for row in payload["questions"]]))

    client = FakeClient(root)
    def verify(request_override=None):
        return m.verify_linkage(request_override or request, client=client, dataset_loader=loader,
                                policy=m.ReadPolicy(interval=0), sleep=lambda _: None)
    save()
    return SimpleNamespace(root=root, model=model, expected=expected, receipt=receipt, observation=observation,
                           client=client, save=save, verify=verify, request=lambda: request, directory=tmp_path,
                           question=question, final=final, raw=raw, loader=loader)


def refused(case, request=None):
    with pytest.raises(m.LinkageRefused) as error:
        case.verify(request)
    assert "canary" not in str(error.value).lower()
    assert "canary" not in repr(error.value).lower()
    return error.value


def test_success_separates_raw_final_and_persists_feedback(case):
    result = case.verify()
    assert result["complete"] is True and result["run_count"] == 2
    assert result["root_run_id"] == uid(1) and result["job_id"] == uid(10)
    assert len([call for call in case.client.calls if call[0] == "create_feedback"]) == 1
    serialized = json.dumps(result)
    assert not any(text in serialized for text in (case.question, case.final, case.raw, "chunk canary"))
    assert "canary" not in repr(case.request()).lower()
    out = case.directory / "private"
    out.mkdir(mode=0o700)
    path = m.write_verification_receipt(out, result)
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_bytes()) == result
    with pytest.raises(m.LinkageRefused):
        m.write_verification_receipt(out, result)


@pytest.mark.parametrize("field,value", [
    ("question_id", "wrong-case"), ("job_id", uid(99)), ("job_status", "failed"),
    ("reply_message_id", ""), ("reply_text_contract", "unknown/1"), ("reply_text_complete", False),
    ("reply_text_sha256", "0" * 64), ("reply_text_utf8_bytes", True), ("reply_text_utf8_bytes", 999),
])
def test_observation_refusals_before_feedback(case, field, value):
    case.observation[field] = value
    refused(case)
    assert all(call[0] != "create_feedback" for call in case.client.calls)


@pytest.mark.parametrize("field,value", [
    ("lifecycle_started", False), ("loss_detected", True), ("starts", []), ("completions", []),
    ("final_binding_id", None), ("expected_final_invocation_id", uid(99)), ("no_answer_reason", "clarification"),
])
def test_missing_expectation_cannot_pass(case, field, value):
    case.expected[field] = value
    case.save()
    refused(case)


@pytest.mark.parametrize("change", ["missing", "truncated", "reordered", "part", "bool_count"])
def test_context_loss_fails_even_when_outbound_hashes_match(case, change):
    context = case.model["inputs"]["context"]
    if change == "missing":
        del case.model["inputs"]["context"]
    elif change == "truncated":
        context[0] = source(1, "First")
    elif change == "reordered":
        context.reverse()
    elif change == "part":
        context[0]["parts"][0]["text"] = "changed"
    else:
        case.expected["starts"][0]["context"]["source_count"] = True
    case.save()
    refused(case)


@pytest.mark.parametrize("change", ["raw", "prompt", "question", "final", "outbound", "invocation", "job", "parent", "dotted", "name"])
def test_readback_mismatches(case, change):
    if change == "raw":
        case.model["outputs"]["choices"][0]["message"]["content"] = case.final
    elif change == "prompt":
        case.model["inputs"]["messages"][0]["content"] += "changed"
    elif change == "question":
        case.root["inputs"]["question"] += "changed"
    elif change == "final":
        case.root["outputs"]["final_answer"] = case.raw
    elif change == "outbound":
        case.root["outputs"]["new"] = 1
    elif change == "invocation":
        case.model["extra"]["metadata"]["run_id"] = uid(99)
    elif change == "job":
        case.root["extra"]["metadata"]["job_id"] = uid(99)
    elif change == "parent":
        case.model["parent_run_id"] = uid(99)
    elif change == "dotted":
        case.model["dotted_order"] += ".wrong"
    else:
        case.model["name"] = "unknown"
    # Preserve receipt hashes for outbound test; otherwise prove pre-bound checks.
    if change in {"raw", "prompt", "question", "final"}:
        case.save()
    refused(case)


@pytest.mark.parametrize("rewrite", [False, True])
def test_proven_no_answer_branch_including_auxiliary_rewrite(case, rewrite):
    case.root["child_runs"] = []
    case.expected.update(expected_final_invocation_id=None, final_binding_id=None, no_answer_reason="clarification", starts=[], completions=[])
    if rewrite:
        rewrite_run = run(3, parent=case.root, name="query_rewrite", invocation=uid(21), kind="query_rewrite")
        case.root["child_runs"].append(rewrite_run)
        case.expected["starts"] = [{"run_id": uid(21), "kind": "query_rewrite", "prompt_snapshot_complete": False, "prompt": None, "context": None}]
        case.expected["completions"] = [{"run_id": uid(21), "kind": "query_rewrite", "outcome": "succeeded", "raw_completion": None}]
    case.save()
    assert case.verify()["complete"] is True
    case.expected["no_answer_reason"] = None
    case.save()
    refused(case)


def test_shuffled_sdk_children_are_not_context_order(case):
    case.root["child_runs"].append(run(3, parent=case.root))
    case.save()
    case.root["child_runs"].reverse()
    assert case.verify()["run_count"] == 3


@pytest.mark.parametrize("size,accepted", [(1024, True), (1025, False)])
def test_run_count_boundary(case, size, accepted):
    case.root["child_runs"].extend(run(number, parent=case.root) for number in range(3, size + 1))
    case.save()
    if accepted:
        assert case.verify()["run_count"] == size
    else:
        refused(case)


@pytest.mark.parametrize("field,value", [("redaction_mode", "identifiers_only"), ("state", "persisted"),
                                          ("schema", "wrong/1"), ("verification_scope", "identifiers")])
def test_wrong_receipt_envelope(case, field, value):
    case.receipt[field] = value
    case.save()
    refused(case)


def test_incomplete_unknown_or_extra_envelope(case):
    case.receipt["completeness"]["complete"] = False
    case.receipt["completeness"]["expected"] = None
    case.save()
    refused(case)
    case.receipt["secret"] = "PRIVATE-CANARY"
    case.save()
    refused(case)


@pytest.mark.parametrize("field", ["dataset_sha256", "rubric_sha256", "export_receipt_sha256"])
def test_independent_artifact_sha_required(case, field):
    refused(case, replace(case.request(), **{field: "0" * 64}))
    assert case.client.calls == []


@pytest.mark.parametrize("question", [" bad", "bad ", "a\u00a0b", "a\rb", "a<b", "a>b"])
def test_unsupported_question_refused_before_sdk(case, question):
    path = case.request().dataset_path
    path.write_text(json.dumps({"questions": [{"id": "case-one", "text": question}]}))
    refused(case, replace(case.request(), dataset_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    assert case.client.calls == []


@pytest.mark.parametrize("missing", [1, 2, 3])
def test_feedback_eventual_consistency_is_bounded_and_never_recreates(case, missing):
    case.client.feedback_reads_missing = missing
    if missing < 3:
        assert case.verify()["complete"] is True
    else:
        refused(case)
    assert len([call for call in case.client.calls if call[0] == "create_feedback"]) == 1
    assert len([call for call in case.client.calls if call[0] == "read_feedback"]) <= 3


@pytest.mark.parametrize("field,value", [("run_id", uid(99)), ("key", "wrong"), ("score", False),
                                          ("value", {"verdict": "pass"}), ("id", uid(99))])
def test_feedback_readback_must_match_every_binding(case, field, value):
    case.client.feedback_mutate = lambda row: {**row, field: value}
    refused(case)


def test_ambiguous_create_is_once_and_errors_are_not_logged(case, capsys, caplog):
    case.client.create_error = True
    error = refused(case)
    assert str(error) == "feedback_create_ambiguous"
    assert error.__suppress_context__ is True
    assert len([call for call in case.client.calls if call[0] == "create_feedback"]) == 1
    assert all(call[0] != "read_feedback" for call in case.client.calls)
    assert capsys.readouterr() == ("", "")
    assert "PRIVATE-CANARY" not in caplog.text


@pytest.mark.parametrize("url", [None, "https://smith.langchain.com/public/shared/r", "https://evil.invalid/a",
                                 "https://token@smith.langchain.com/a"])
def test_only_actual_private_url(case, url):
    case.root["url"] = url
    refused(case)


def test_duplicate_json_symlink_and_writer_plaintext_refused(case):
    path = case.request().export_receipt_path
    raw = path.read_bytes()
    path.write_bytes(b'{"schema":"one","schema":"two"}')
    refused(case, replace(case.request(), export_receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    path.write_bytes(raw)
    result = case.verify()
    out = case.directory / "out"
    out.mkdir(mode=0o700)
    result["case_id"] = "PRIVATE-CANARY question text"
    with pytest.raises(m.LinkageRefused):
        m.write_verification_receipt(out, result)
    assert list(out.iterdir()) == []
    link = case.directory / "linked-dataset.json"
    link.symlink_to(case.request().dataset_path)
    refused(case, replace(case.request(), dataset_path=link))


@pytest.mark.parametrize("outcome,accepted", [("failed", True), ("succeeded", False), ("uncertain", False), ("cancelled", False)])
def test_known_rejection_retry_preserves_all_attempts(case, outcome, accepted):
    prior = run(4, parent=case.root, name="generation", invocation=uid(22), kind="answer",
                inputs={"messages": [{"role": "user", "content": case.question}]})
    prior["extra"]["metadata"]["run_outcome"] = outcome
    prior["error"] = None if outcome == "succeeded" else "provider-rejected-canary"
    case.root["child_runs"].insert(0, prior)
    case.expected["starts"].insert(0, {"run_id": uid(22), "kind": "answer", "prompt_snapshot_complete": True,
                                     "prompt": m._prompt_expectation(prior["inputs"]["messages"]), "context": None})
    case.expected["completions"].insert(0, {"run_id": uid(22), "kind": "answer", "outcome": outcome, "raw_completion": None})
    case.save()
    if accepted:
        assert case.verify()["run_count"] == 3
        # A prior raw completion, if recorded, still has to survive readback.
        case.expected["completions"][0]["raw_completion"] = m._text("prior canary")
        case.save()
        refused(case)
    else:
        refused(case)


def test_default_loader_is_exact_driver_loader_not_parent_evalset(case, monkeypatch):
    from tools.student_simulation.questions import load_question_file
    assert m.load_question_file is load_question_file
    calls = []
    def loader(path):
        calls.append(path)
        return case.loader(path)
    monkeypatch.setattr(m, "load_question_file", loader)
    result = m.verify_linkage(case.request(), client=case.client, policy=m.ReadPolicy(interval=0), sleep=lambda _: None)
    assert result["complete"] is True
    assert calls == [case.request().dataset_path]


def test_parent_evaluation_schema_is_not_implicitly_supported(case):
    def loader(path):
        loaded = case.loader(path)
        loaded.file.schema_id = "answer-evaluation-set/1"
        return loaded
    with pytest.raises(m.LinkageRefused, match="dataset_schema_invalid"):
        m.verify_linkage(case.request(), client=case.client, dataset_loader=loader)
    assert case.client.calls == []


@pytest.mark.parametrize("target", ["root", "model", "other"])
def test_every_run_needs_observed_end_time(case, target):
    if target == "other":
        other = run(5, parent=case.root)
        case.root["child_runs"].append(other)
        case.save()
    else:
        other = case.root if target == "root" else case.model
    other["end_time"] = None
    refused(case)
    assert all(call[0] != "create_feedback" for call in case.client.calls)


@pytest.mark.parametrize("state", [None, "answered", "delivering", "failed"])
def test_root_requires_delivered_state_not_optional_status(case, state):
    case.root["extra"]["metadata"]["job_state"] = state
    case.root["status"] = "success"
    refused(case)


@pytest.mark.parametrize("target", ["root", "model"])
def test_success_with_error_is_refused_without_logging_error(case, target, capsys, caplog):
    row = case.root if target == "root" else case.model
    row["error"] = "PRIVATE-CANARY full response and credentials"
    refused(case)
    assert capsys.readouterr() == ("", "")
    assert "PRIVATE-CANARY" not in caplog.text


@pytest.mark.parametrize("error", [None, "", False])
def test_prior_failed_requires_nonempty_error_evidence(case, error):
    prior = run(4, parent=case.root, name="generation", invocation=uid(22), kind="answer")
    prior["extra"]["metadata"]["run_outcome"] = "failed"
    prior["error"] = error
    case.root["child_runs"].insert(0, prior)
    case.expected["starts"].insert(0, {"run_id": uid(22), "kind": "answer", "prompt_snapshot_complete": False,
                                     "prompt": None, "context": None})
    case.expected["completions"].insert(0, {"run_id": uid(22), "kind": "answer", "outcome": "failed", "raw_completion": None})
    case.save()
    refused(case)


def test_actual_sdk_style_attributes_uuid_and_datetime_happy_path(case):
    def as_object(row):
        value = copy.deepcopy(row)
        value["id"] = UUID(value["id"])
        value["trace_id"] = UUID(value["trace_id"])
        if value["parent_run_id"] is not None:
            value["parent_run_id"] = UUID(value["parent_run_id"])
        value["child_runs"] = [as_object(child) for child in value["child_runs"]]
        return SimpleNamespace(**value)
    case.client.root = as_object(case.root)
    # No optional status field is required or consulted.
    assert case.verify()["complete"] is True
