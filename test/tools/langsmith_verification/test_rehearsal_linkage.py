"""Actual capture/publisher/observer/collector/SDK contracts; injected IO only."""
import asyncio
import copy
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from scr.trace_langsmith import build_langsmith_runs, build_verification_receipt, publish_verification_receipt
from tools.langsmith_verification import langsmith_live as live
from tools.langsmith_verification import langsmith_linkage as linkage
from tools.langsmith_verification import receipt_collection as collection
from test.scr import test_trace_linkage as capture
from test.tools.langsmith_verification import test_langsmith_live as sdk_tests
from test.tools.langsmith_verification import test_rehearsal_evidence as observer_tests
from test.tools.langsmith_verification import test_receipt_collection as collector_tests

sdk_factory = sdk_tests.sdk_factory
REFUSED = (live.LiveRefused, linkage.LinkageRefused, collection.EvidenceRefused)
SOURCES = ("tools/langsmith_verification/rehearsal_evidence.py",
           "tools/langsmith_verification/receipt_collection.py")


def produce(job, *, prior=None, no_answer=None, mode="full", kind="answer", raw="  RAW_PROVIDER_CANARY\n{}"):
    """The real fact lifecycle and mapper produce the receipt; never handcraft it."""
    buffer = capture.JobTraceFactBuffer()
    token = buffer.verification_event(job, "claim", attempts=1, lease_fence=10)
    recorder = capture.TraceModelRunRecorder(capture.sink(buffer), clock=lambda: observer_tests.NOW)
    context = capture.capture_prompt_context((capture.live_source(capture.source()),))

    async def invoke(number, outcome, completion):
        buffer.verification_event(job, "plan", token=token, run_id=UUID(int=number))
        invocation = capture.ModelInvocation(run_id=UUID(int=number), chat_id=UUID(int=2), kind="answer",
            owner=object(), configured_model="rag-query-medmo", logical_request_id=str(job), verification_token=token,
            prompt_snapshot_complete=True, prompt_context=context,
            prompt_messages=(capture.PromptMessageSnapshot("system", "Use context A\nB\nC"),
                             capture.PromptMessageSnapshot("user", observer_tests.QUESTION)))
        await recorder.start(invocation)
        await recorder.finish(invocation, capture.ModelInvocationFinish(outcome=outcome, latency_ms=1,
                                                                         raw_completion=completion))

    if kind == "answer":
        if no_answer:
            buffer.verification_event(job, "no_answer", token=token, reason=no_answer)
        else:
            if prior:
                asyncio.run(invoke(1, prior, None if prior == "failed" else "PRIOR_RAW"))
                buffer.verification_event(job, "requeue", lease_fence=10)
                buffer.verification_event(job, "claim", attempts=2, lease_fence=11)
            asyncio.run(invoke(3, "succeeded", raw))
            buffer.verification_event(job, "bind", token=token, run_id=UUID(int=3))
    record = capture.JobTraceRecord(job_id=job, kind=kind, state="delivered", owner_user_id="student-1@example.invalid",
        site="raven.localhost", channel_id="thread1", question_message_id="question1",
        question_text=observer_tests.QUESTION, answer_text=observer_tests.ANSWER,
        accepted_at=observer_tests.NOW - timedelta(seconds=1), completed_at=observer_tests.NOW)
    record = buffer.take(job).apply(record)
    trace = capture.TraceRedactor(mode=mode, pseudonym_key=b"k" * 32).redact_trace(capture.build_job_trace(record))
    payloads = build_langsmith_runs(trace, project_name="synthetic-project")
    return payloads, build_verification_receipt(payloads, mode=mode)


def make_case(tmp_path, *, prior=None, no_answer=None, unrelated=False, raw="  RAW_PROVIDER_CANARY\n{}"):
    directory = tmp_path.resolve() / "private"
    directory.mkdir(mode=0o700)
    fixture_dir = directory / "fixture"
    fixture_dir.mkdir(mode=0o700)
    harness = observer_tests.Harness(fixture_dir)
    observation = harness.observe()
    job = UUID(observation["job_id"])
    payloads, receipt = produce(job, prior=prior, no_answer=no_answer, raw=raw)
    source_dir, collected_dir = directory / "dispatcher-receipts", directory / "collected"
    source_dir.mkdir(mode=0o700); collected_dir.mkdir(mode=0o700)
    publish_verification_receipt(str(source_dir), receipt)
    if unrelated:
        for number, kind, mode in ((101, "answer", "identifiers_only"), (102, "title", "identifiers_only"),
                                   (103, "summary", "full")):
            _, other = produce(UUID(int=number), kind=kind, mode=mode)
            publish_verification_receipt(str(source_dir), other)
    observation_artifact = collection.write_private(directory, "observation.json", collection.canonical(observation))
    source = collector_tests.Source(observation["containers"]["dispatcher"],
        [(path.name, path.read_bytes()) for path in sorted(source_dir.iterdir())])
    collected = collection.collect_receipt(source=source, observation=observation_artifact,
        destination=collected_dir, utcnow=lambda: observer_tests.NOW)

    def save(name, value):
        path = directory / name
        path.write_bytes(sdk_tests.wire_json(value))
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def ref(value):
        return {"path": str(value.path), "sha256": value.sha256}

    grade = {key: observation[key] for key in ("case_id", "dataset_sha256", "job_id", "reply_message_id",
        "reply_text_sha256", "commit", "rubric_sha256")}
    grade.update(schema="raven-answer-case-evaluation/1", rubric_id="rubric-one", score=1.0, verdict="pass")
    root = Path(live.__file__).resolve().parents[2]
    spec = {"schema": "raven-langsmith-rehearsal-inputs/1", "commit": observer_tests.COMMIT, "case_id": "q1",
        "dataset": ref(harness.dataset), "rubric": ref(harness.rubric), "observation": ref(observation_artifact),
        "collection": save("collection.json", collected), "evaluation": save("grade.json", grade),
        "export_receipt": collected["export_receipt"],
        "evidence_sources": {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in SOURCES}}
    manifest = save("inputs.json", spec)
    inputs = live.load_inputs(Path(manifest["path"]), manifest["sha256"], observer_tests.COMMIT)
    rows = json.loads(sdk_tests.wire_json(payloads))
    for row in rows:
        row["session_id"] = str(UUID(int=12))
    rows[0]["app_path"] = f"/o/{UUID(int=11)}/projects/p/{UUID(int=12)}/r/{receipt['root_run_id']}"
    return SimpleNamespace(directory=directory, inputs=inputs, rows=rows, spec=spec, manifest=manifest, save=save,
        observation=observation, collected=collected, grade=grade, source=source, receipt=receipt,
        source_dir=source_dir, collected_dir=collected_dir)


@pytest.fixture
def case(tmp_path):
    return make_case(tmp_path)


def reload_case(case):
    manifest = case.save("changed-inputs.json", case.spec)
    return live.load_inputs(Path(manifest["path"]), manifest["sha256"], observer_tests.COMMIT)


@pytest.mark.parametrize("options", [{}, {"prior": "failed"}, {"no_answer": "clarification"},
    {"no_answer": "course_choice"}, {"unrelated": True}])
def test_actual_publisher_collector_loader_and_sdk_readback(tmp_path, sdk_factory, options):
    case = make_case(tmp_path, **options)
    client, session, transport = sdk_factory(case)
    result = linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert result["complete"] and result["job_id"] == case.observation["job_id"]
    assert result["reply_message_id"] == case.observation["reply_message_id"]
    assert result["export_receipt_sha256"] == case.collected["export_receipt"]["sha256"]
    assert sum(method == "POST" and path == "/feedback" for method, path, _, _ in transport.calls) == 1
    assert sum(method == "GET" and path.startswith("/feedback/") for method, path, _, _ in transport.calls) == 1
    assert session.feedback_id == result["feedback_id"]
    assert len(list(case.collected_dir.iterdir())) == 1
    assert not case.collected["remote_persistence_verified"]  # Collection is not readback proof.
    expected = case.receipt["completeness"]["expected"]
    if options.get("no_answer"):
        assert expected["no_answer_reason"] == options["no_answer"] and expected["starts"] == []
    else:
        model = [row for row in case.rows if row["name"] == "generation"][-1]
        context = model["inputs"]["context"][0]
        assert context["text"] == "A\nB\nC" and [part["text"] for part in context["parts"]] == ["A", "B", "C"]
        assert context["metadata"]["pages"] == [1, 2, 3]
        assert model["outputs"]["choices"][0]["message"]["content"] == "  RAW_PROVIDER_CANARY\n{}"
        assert case.rows[0]["outputs"]["final_answer"] == observer_tests.ANSWER
        if options.get("prior"):
            assert [row["outcome"] for row in expected["completions"]] == ["failed", "succeeded"]
    assert observer_tests.QUESTION not in json.dumps(result) and observer_tests.ANSWER not in json.dumps(result)


@pytest.mark.parametrize("field,value", [("case_id", "wrong"), ("commit", "b" * 40),
    ("site", "university.invalid"), ("owner_user_id", "other@example.invalid"),
    ("question_sha256", "b" * 64), ("job_id", str(UUID(int=999))), ("source_revision", 8),
    ("reply_message_id", "wrong-reply"), ("reply_text_complete", False), ("reply_text_contract", "unknown/1"),
    ("job_status", "answered"), ("bridge_runtime_execution_proven", True), ("remote_persistence_verified", True)])
def test_rehashed_observation_and_collection_cannot_change_binding(case, field, value):
    observed = copy.deepcopy(case.observation); observed[field] = value
    case.spec["observation"] = case.save("changed-observation.json", observed)
    collected = copy.deepcopy(case.collected)
    collected["observer_sha256"] = case.spec["observation"]["sha256"]
    if field == "job_id": collected["job_id"] = value
    case.spec["collection"] = case.save("changed-collection.json", collected)
    grade = copy.deepcopy(case.grade)
    if field in grade: grade[field] = value
    case.spec["evaluation"] = case.save("changed-grade.json", grade)
    with pytest.raises(REFUSED): reload_case(case)


@pytest.mark.parametrize("field", ["observer_sha256", "root_run_id", "payloads_sha256", "dispatcher",
    "matching_receipts", "state", "remote_persistence_verified", "export_receipt", "unknown"])
def test_rehashed_collection_refuses_crossed_runtime_or_receipt(case, field):
    value = copy.deepcopy(case.collected)
    if field == "dispatcher": value[field]["id"] = "0" * 64
    elif field == "matching_receipts": value[field] = True
    elif field == "state": value[field] = "persisted"
    elif field == "remote_persistence_verified": value[field] = True
    elif field == "root_run_id": value[field] = str(UUID(int=999))
    elif field == "export_receipt": value[field]["sha256"] = "0" * 64
    else: value[field] = "0" * 64
    case.spec["collection"] = case.save("changed-collection.json", value)
    with pytest.raises(REFUSED): reload_case(case)


@pytest.mark.parametrize("change", ["missing", "extra", "wrong_hash", "wrong_name", "simulator_schema", "driver_fields"])
def test_new_profile_requires_exact_evidence_sources_and_schema(case, change):
    if change == "missing": case.spec["evidence_sources"].pop(SOURCES[0])
    elif change == "extra": case.spec["evidence_sources"]["unexpected.py"] = "0" * 64
    elif change == "wrong_hash": case.spec["evidence_sources"][SOURCES[0]] = "0" * 64
    elif change == "wrong_name": case.spec["evidence_sources"]["../" + SOURCES[0]] = case.spec["evidence_sources"].pop(SOURCES[0])
    elif change == "simulator_schema": case.spec["schema"] = "raven-langsmith-live-inputs/1"
    else: case.spec["driver_manifest"] = case.spec["observation"]
    with pytest.raises(REFUSED): reload_case(case)


@pytest.mark.parametrize("field", ["case_id", "dataset_sha256", "job_id", "reply_message_id", "reply_text_sha256", "commit", "rubric_sha256"])
def test_rehashed_evaluation_remains_bound_to_observed_reply(case, field):
    grade = copy.deepcopy(case.grade); grade[field] = "wrong"
    case.spec["evaluation"] = case.save("changed-grade.json", grade)
    with pytest.raises(REFUSED): reload_case(case)


def test_same_question_from_another_job_cannot_borrow_receipt(case):
    _, receipt = produce(UUID(int=777))
    publish_verification_receipt(str(case.source_dir), receipt)
    path = case.source_dir / f"{receipt['root_run_id']}.{receipt['payloads_sha256']}.json"
    case.spec["export_receipt"] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    collected = copy.deepcopy(case.collected)
    collected.update(root_run_id=receipt["root_run_id"], payloads_sha256=receipt["payloads_sha256"],
                     export_receipt=case.spec["export_receipt"])
    case.spec["collection"] = case.save("other-job-collection.json", collected)
    with pytest.raises(live.LiveRefused, match="rehearsal_receipt_binding"): reload_case(case)


def test_changed_question_or_rubric_bytes_refuse_before_client(case):
    for key in ("dataset", "rubric"):
        path = Path(case.spec[key]["path"])
        original = path.read_bytes(); path.write_bytes(original + b" ")
        with pytest.raises(REFUSED): reload_case(case)
        path.write_bytes(original)


@pytest.mark.parametrize("change", ["context_order", "part_order", "raw", "final", "job", "unfinished"])
def test_actual_sdk_remote_changes_never_create_feedback(case, sdk_factory, change):
    def mutate(path, value):
        if path == "/runs/query":
            model = next(row for row in value["runs"] if row["name"] == "generation")
            if change == "context_order": model["inputs"]["context"][0]["text"] = "C\nB\nA"
            elif change == "part_order": model["inputs"]["context"][0]["parts"].reverse()
            elif change == "raw": model["outputs"]["choices"][0]["message"]["content"] = observer_tests.ANSWER
            elif change == "unfinished": model["end_time"] = None
        elif path.startswith("/runs/"):
            if change == "final": value["outputs"]["final_answer"] = "raw-is-not-final"
            elif change == "job": value["extra"]["metadata"]["job_id"] = str(UUID(int=777))
        return value
    client, _, transport = sdk_factory(case, mutate=mutate)
    with pytest.raises(linkage.LinkageRefused):
        linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert not any(path == "/feedback" for _, path, _, _ in transport.calls)


def test_sdk_child_order_does_not_replace_graph_order(case, sdk_factory):
    def mutate(path, value):
        if path == "/runs/query": value["runs"].reverse()
        return value
    client, _, _ = sdk_factory(case, mutate=mutate)
    assert linkage.verify_linkage(case.inputs.request, client=client,
                                  policy=linkage.ReadPolicy(attempts=1))["complete"]


def test_incomplete_actual_publisher_receipt_is_not_collectable(tmp_path):
    with pytest.raises(collection.EvidenceRefused, match="receipt_incomplete"):
        make_case(tmp_path, raw="x" * 32769)
