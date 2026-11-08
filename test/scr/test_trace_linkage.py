"""Actual application capture → redaction → export → readback contract, offline."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from scr.integrations.model_telemetry import ModelInvocation, ModelInvocationFinish, PromptMessageSnapshot, TraceModelRunRecorder
from scr.trace_export import JobTraceFactBuffer, JobTraceRecord, build_job_trace
from scr.trace_redaction import (ContextSource, ContextPart, ContextSpan, PromptContextCapture as Capture,
    TraceRedactor, capture_prompt_context, copy_context_source, context_text_expectation, verification_expectation_payload)
from scr import trace_langsmith as langsmith
from scr.trace_langsmith import build_langsmith_runs, build_verification_receipt, LangSmithTraceExporter
from tools.langsmith_verification import langsmith_linkage as verifier


def sink(buffer):
    return SimpleNamespace(captures_full_text=True, record_verification_event=buffer.verification_event,
        record_model_run=buffer.record_model_run, submit_job_completed=lambda job: None)


def source(**changes):
    value = ContextSource(rank=1, label="S1", resource_id=UUID(int=1), version_id=UUID(int=2),
        seed_point_id=UUID(int=3), seed_chunk_index=1, collection_name="library", scope="course",
        course_ref="course", chapter_ref=None, owner_user_id="OWNER_CANARY", text="A\nB\nC",
        parts=tuple(ContextPart(i, i * 2, i * 2 + 1, i + 1, (i + 1,),
                               (ContextSpan(i + 1, i * 10, i * 10 + 1),)) for i in range(3)),
        page=1, pages=(1, 2, 3), source_spans=(ContextSpan(1, 0, 1),),
        source_name="TITLE_CANARY", resource_title="TITLE_CANARY", lesson_title="TITLE_CANARY",
        course_title="TITLE_CANARY", component=None, seed_text_digest="a" * 64, vector_score=0.7,
        reranker_score=None, reranker_relevance=None, reranker_relevance_transform=None,
        sparse_score=None, fused_rank_score=None, score_basis="vector", collection_policy_version="v1")
    return replace(value, **changes)

def capture(*sources, **changes):
    return replace(Capture(sources=tuple(sources), original_source_count=len(sources),
        original_part_count=sum(len(item.parts) for item in sources),
        original_text_bytes=sum(len(item.text.encode("utf-8")) for item in sources), complete=True), **changes)

def payload(value):
    return value.payload(owner_pseudonym=TraceRedactor(mode="full", pseudonym_key=b"k" * 32).student_pseudonym)

def live_source(value):
    fields = dict(vars(value))
    for old, new in (("seed_point_id", "point_id"), ("seed_chunk_index", "chunk_index"),
                     ("parts", "merged_parts"), ("seed_text_digest", "text_digest"),
                     ("vector_score", "score")):
        fields[new] = fields.pop(old)
    fields["merged_parts"] = tuple(SimpleNamespace(**vars(part)) for part in value.parts)
    fields["source_spans"] = tuple(SimpleNamespace(**vars(span)) for span in value.source_spans)
    return SimpleNamespace(**fields)

class ContextContract(unittest.TestCase):
    def test_owner_key_uses_existing_pseudonym_contract_and_rejects_raw_or_wrong_lengths(self):
        for malformed in ("OWNER_CANARY", "f" * 64, "f" * 31, "G" * 32, None):
            with self.subTest(value_type=type(malformed).__name__), self.assertRaises(ValueError):
                capture(source()).payload(owner_pseudonym=lambda owner: malformed)

    def test_merged_constituents_and_separators_are_exact(self):
        actual = payload(capture(source()))[0]
        self.assertEqual(actual["text"], "A\nB\nC")
        self.assertEqual([part["text"] for part in actual["parts"]], ["A", "B", "C"])
        self.assertEqual([part["seed"] for part in actual["parts"]], [False, True, False])
        self.assertEqual([part["start"] for part in actual["parts"]], [0, 2, 4])
        self.assertEqual(actual["metadata"]["pages"], [1, 2, 3])
        self.assertEqual(actual["metadata"]["owner_key"], TraceRedactor(mode="full", pseudonym_key=b"k" * 32).student_pseudonym("OWNER_CANARY"))
        self.assertEqual(len(actual["metadata"]["owner_key"]), 32)
        self.assertNotIn("OWNER_CANARY", json.dumps(actual))

    def test_post_budget_window_is_captured_without_reconstructing_omitted_neighbor(self):
        value = source(text="B\nC", parts=(ContextPart(1, 0, 1, 2, (2,), ()),
                                          ContextPart(2, 2, 3, 3, (3,), ())), pages=(2, 3))
        actual = payload(capture(value))[0]
        self.assertEqual(actual["text"], "B\nC")
        self.assertEqual([part["chunk_index"] for part in actual["parts"]], [1, 2])

    def test_all_nested_representations_hide_text_owner_and_titles(self):
        value = source(text="TEXT_CANARY", parts=(ContextPart(1, 0, 11, 1, (), ()),))
        for item in (value, (value,), value.parts, value.parts[0], value.source_spans,
                     value.source_spans[0], capture(value), (capture(value),)):
            for canary in ("TEXT_CANARY", "OWNER_CANARY", "TITLE_CANARY"):
                self.assertNotIn(canary, repr(item))

    def test_snapshot_does_not_retain_mutable_original_containers(self):
        original = live_source(source())
        copied = copy_context_source(original, 1)
        before = payload(capture(copied))
        original.text = "CHANGED_CANARY"
        original.pages = (99,)
        original.merged_parts[0].start = 77
        original.source_spans[0].end = 88
        original.resource_title = "CHANGED_TITLE"
        self.assertEqual(payload(capture(copied)), before)

    def test_original_provenance_overflow_is_rejected_not_empty(self):
        for changes in ({"pages": tuple(range(257))},
                        {"source_spans": tuple(ContextSpan(1, i * 2, i * 2 + 1) for i in range(257))}):
            with self.subTest(changes=list(changes)):
                value = source(**changes)
                with self.assertRaises(ValueError):
                    payload(capture(value))
                original = live_source(value)
                try:
                    copied = copy_context_source(original, 1)
                except ValueError:
                    pass
                else:
                    with self.assertRaises(ValueError):
                        payload(capture(copied))
                summary = context_text_expectation((value,))
                key = "pages_count" if "pages" in changes else "source_spans_count"
                self.assertEqual(summary["items"][0][key], 257)

    def test_uuid_and_numeric_shapes_reject_bool_or_strings(self):
        for changes in ({"resource_id": str(UUID(int=1))}, {"version_id": True}, {"seed_point_id": "bad"},
                        {"seed_chunk_index": True}, {"page": True}, {"pages": ("1",)},
                        {"rank": True}, {"vector_score": float("inf")},
                        {"parts": (ContextPart(1, False, 1, 1, (), ()),)},
                        {"parts": (ContextPart("1", 0, 1, 1, (), ()),)}):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                payload(capture(source(**changes)))
        with self.assertRaises(ValueError):
            payload(capture(source(), original_source_count=True))

    def test_all_context_caps_fail_instead_of_silently_clipping(self):
        cases = [capture(*(source(rank=i, label=f"S{i}") for i in range(1, 22))),
                 capture(source(parts=source().parts + (ContextPart(3, 0, 1, 1, (), ()),))),
                 capture(source(text="x" * 32769)),
                 capture(source(text="€" * 23000, parts=(ContextPart(1, 0, 23000, 1, (), ()),)))]
        for value in cases:
            with self.subTest(count=value.original_source_count), self.assertRaises(ValueError):
                payload(value)

    def test_pre_bound_text_hash_retains_original_length(self):
        value = source(text="X" * 32769)
        summary = context_text_expectation((value,))
        self.assertEqual(summary["items"][0]["characters"], 32769)
        self.assertEqual(summary["items"][0]["sha256"], hashlib.sha256(value.text.encode()).hexdigest())
        with self.assertRaises(ValueError):
            payload(capture(value))

    def test_empty_capture_is_typed_data_not_no_model_evidence(self):
        self.assertEqual(payload(capture()), [])
        self.assertNotIn("expected_model_runs", vars(capture()))
        with self.assertRaises(ValueError):
            payload(capture(complete=False, failure_code="capture_missing"))

    def test_actual_redactor_is_full_only_and_drops_invalid_context(self):
        full = TraceRedactor(mode="full", pseudonym_key=b"k" * 32)
        private = TraceRedactor(mode="identifiers_only", pseudonym_key=b"k" * 32)
        self.assertIn("prompt_context", full.redact_attributes({"prompt_context": capture(source())}))
        self.assertEqual(private.redact_attributes({"prompt_context": capture(source())}), {})
        self.assertEqual(full.redact_attributes({"prompt_context": capture(source(pages=tuple(range(257))))}), {})
        self.assertEqual(full.redact_attributes({"prompt_context": {"text": "CANARY"}}), {})


def pipeline(*, prior=None, no_answer=False, mode="full", raw="RAW JSON CANARY", question="Exact question?", final="Final <answer> [S1]",
             regenerated=False):
    job = UUID(int=91)
    buffer = JobTraceFactBuffer()
    token = buffer.verification_event(job, "claim", attempts=1, lease_fence=10)
    recorder = TraceModelRunRecorder(sink(buffer), clock=lambda: datetime(2026, 10, 13, tzinfo=timezone.utc))
    context = capture_prompt_context((live_source(source()),))
    async def invoke(run_number, outcome, completion):
        buffer.verification_event(job, "plan", token=token, run_id=UUID(int=run_number))
        invocation = ModelInvocation(run_id=UUID(int=run_number), chat_id=UUID(int=2), kind="answer", owner=object(),
            configured_model="rag-query-medmo", logical_request_id=str(job), verification_token=token,
            prompt_snapshot_complete=True, prompt_context=context,
            prompt_messages=(PromptMessageSnapshot("system", "Use context A\nB\nC"), PromptMessageSnapshot("user", question)))
        await recorder.start(invocation)
        await recorder.finish(invocation, ModelInvocationFinish(outcome=outcome, latency_ms=1, raw_completion=completion))
    if no_answer:
        buffer.verification_event(job, "no_answer", token=token, reason="clarification")
    else:
        if prior is not None:
            asyncio.run(invoke(1, prior, None if prior == "failed" else "PRIOR RAW"))
            buffer.verification_event(job, "requeue", lease_fence=10)
            buffer.verification_event(job, "claim", attempts=2, lease_fence=11)
        if regenerated:
            # 2026-11-08: a degenerate first answer, rejected and regenerated
            # once in the same claim (no requeue).
            asyncio.run(invoke(2, "succeeded", "DEGENERATE RAW"))
            buffer.verification_event(job, "reject", token=token, run_id=UUID(int=2))
        asyncio.run(invoke(3, "succeeded", raw))
        buffer.verification_event(job, "bind", token=token, run_id=UUID(int=3))
    facts = buffer.take(job)
    record = JobTraceRecord(job_id=job, kind="answer", state="delivered", owner_user_id="fixture",
        site="fixture", channel_id="fixture", question_message_id="fixture", question_text=question, answer_text=final,
        accepted_at=datetime(2026, 10, 13, tzinfo=timezone.utc), completed_at=datetime(2026, 10, 13, tzinfo=timezone.utc))
    record = facts.apply(record)
    redactor = TraceRedactor(mode=mode, pseudonym_key=b"k" * 32)
    redacted = redactor.redact_trace(build_job_trace(record))
    payloads = build_langsmith_runs(redacted, project_name="synthetic-project")
    receipt = build_verification_receipt(payloads, mode=mode)
    return payloads, receipt, redacted

def readback(payloads, receipt):
    runs = {str(item["id"]): deepcopy(item) for item in payloads}
    for run in runs.values():
        run["child_runs"] = []
    root = runs[receipt["root_run_id"]]
    for run in reversed(list(runs.values())):
        if run["parent_run_id"] is not None:
            runs[str(run["parent_run_id"])]["child_runs"].append(run)
    root["url"] = f"https://smith.langchain.com/o/{UUID(int=11)}/projects/p/{UUID(int=12)}/r/{receipt['root_run_id']}"
    final = root["outputs"]["final_answer"]
    observation = {"reply_text_sha256": hashlib.sha256(final.encode()).hexdigest(), "reply_text_utf8_bytes": len(final.encode())}
    return root, observation

class ReceiptPipeline(unittest.TestCase):
    def test_actual_fact_redactor_mapper_receipt_and_verifier_agree(self):
        payloads, receipt, _ = pipeline()
        self.assertTrue(receipt["completeness"]["complete"], receipt["completeness"]["reasons"])
        root, observation = readback(payloads, receipt)
        _, count = verifier._verify_trace(root, receipt, "Exact question?", observation)
        self.assertEqual(count, len(payloads))
        self.assertNotIn("RAW JSON CANARY", langsmith._receipt_canonical(receipt).decode())
        self.assertNotIn("OWNER_CANARY", json.dumps(payloads, default=str))
        self.assertNotIn("Final <answer>", langsmith._receipt_canonical(receipt).decode())

    def test_prior_failed_then_success_agrees_with_verifier(self):
        payloads, receipt, _ = pipeline(prior="failed")
        self.assertTrue(receipt["completeness"]["complete"], receipt["completeness"]["reasons"])
        root, observation = readback(payloads, receipt)
        verifier._verify_trace(root, receipt, "Exact question?", observation)

    def test_prior_nonfailed_is_rejected_by_both(self):
        for prior in ("succeeded", "uncertain", "cancelled"):
            payloads, receipt, _ = pipeline(prior=prior)
            self.assertFalse(receipt["completeness"]["complete"])
            self.assertIn("prior_answer_outcome_invalid", receipt["completeness"]["reasons"])
            root, observation = readback(payloads, receipt)
            with self.assertRaises(verifier.LinkageRefused):
                verifier._verify_trace(root, receipt, "Exact question?", observation)

    def test_a_rejected_then_regenerated_answer_agrees_with_verifier(self):
        payloads, receipt, _ = pipeline(regenerated=True)
        self.assertTrue(receipt["completeness"]["complete"], receipt["completeness"]["reasons"])
        self.assertEqual(receipt["completeness"]["expected"]["rejected_answer_ids"], [str(UUID(int=2))])
        root, observation = readback(payloads, receipt)
        verifier._verify_trace(root, receipt, "Exact question?", observation)

    def test_an_unrejected_prior_success_in_the_same_claim_is_still_refused(self):
        payloads, receipt, _ = pipeline(prior="succeeded")
        self.assertIn("prior_answer_outcome_invalid", receipt["completeness"]["reasons"])

    def test_explicit_no_answer_does_not_fabricate_model_invocation(self):
        payloads, receipt, _ = pipeline(no_answer=True)
        self.assertTrue(receipt["completeness"]["complete"])
        self.assertEqual(receipt["completeness"]["expected"]["starts"], [])
        root, observation = readback(payloads, receipt)
        verifier._verify_trace(root, receipt, "Exact question?", observation)

    def test_text_truncation_and_identifiers_only_cannot_be_complete(self):
        _, receipt, _ = pipeline(raw="X" * 32769)
        self.assertIn("raw_completion_incomplete", receipt["completeness"]["reasons"])
        _, receipt, _ = pipeline(question="X" * 32769)
        self.assertIn("root_text_incomplete", receipt["completeness"]["reasons"])
        _, receipt, _ = pipeline(mode="identifiers_only")
        self.assertFalse(receipt["completeness"]["complete"])

    def test_missing_context_raw_or_expectation_fails_closed(self):
        for remove in ("context", "raw", "expectation"):
            payloads, _, _ = pipeline()
            generation = next(item for item in payloads if item["name"] == "generation")
            if remove == "context":
                generation["inputs"].pop("context")
            elif remove == "raw":
                generation["outputs"]["choices"][0].pop("message")
            else:
                payloads[0]["extra"]["metadata"].pop("verification_expectation")
            self.assertFalse(build_verification_receipt(payloads, mode="full")["completeness"]["complete"])

    def test_expectation_allowlist_rejects_text_unknown_keys_and_bool_counts(self):
        _, receipt, _ = pipeline()
        original = receipt["completeness"]["expected"]
        variants = [dict(original, error="SQL CANARY"), dict(original, question={"characters": True, "utf8_bytes": 1, "sha256": "a" * 64}),
                    dict(original, no_answer_reason="PRIVATE CANARY")]
        for value in variants:
            with self.assertRaises(ValueError):
                verification_expectation_payload(value)

    def test_receipt_failure_does_not_skip_create_run(self):
        payloads, _, trace = pipeline()
        calls = []
        client = SimpleNamespace(create_run=lambda **run: calls.append(run))
        exporter = LangSmithTraceExporter(SimpleNamespace(project="synthetic-project"), client_factory=lambda settings: client,
            receipt_directory="/synthetic/private")
        def fail(*args):
            raise OSError("DO_NOT_PRINT_CANARY")
        with patch.object(langsmith, "publish_verification_receipt", fail):
            exporter.export_sync(trace)
        self.assertEqual(len(calls), len(payloads))
        self.assertEqual([str(item["id"]) for item in calls], [str(item["id"]) for item in payloads])

    def test_default_exporter_does_not_attempt_receipt_io(self):
        payloads, _, trace = pipeline()
        calls = []
        exporter = LangSmithTraceExporter(SimpleNamespace(project="synthetic-project"),
            client_factory=lambda settings: SimpleNamespace(create_run=lambda **run: calls.append(run)))
        with patch.object(langsmith, "publish_verification_receipt", lambda *args: self.fail("receipt write must be inert")):
            exporter.export_sync(trace)
        self.assertEqual(len(calls), len(payloads))

class ReceiptPublisher(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory(prefix="receipt-publisher-fixture-")
        self.addCleanup(self.fixture.cleanup)
        self.root = Path(self.fixture.name).resolve()
        self.directory = self.root / "private"
        self.directory.mkdir(mode=0o700)
        self.receipt = pipeline()[1]
        self.name = self.receipt["root_run_id"] + "." + self.receipt["payloads_sha256"] + ".json"

    def test_success_is_private_exact_and_contains_no_text(self):
        langsmith.publish_verification_receipt(str(self.directory), self.receipt)
        target = self.directory / self.name
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(target.read_bytes(), langsmith._receipt_canonical(self.receipt))
        self.assertEqual(json.loads(target.read_bytes()), self.receipt)
        self.assertNotIn(b"RAW JSON CANARY", target.read_bytes())
        self.assertEqual([entry.name for entry in self.directory.iterdir()], [self.name])

    def test_existing_target_is_not_replaced_and_created_temp_is_removed(self):
        target = self.directory / self.name
        target.write_bytes(b"EXISTING_TEST_SENTINEL")
        original = target.stat()
        with self.assertRaises(FileExistsError):
            langsmith.publish_verification_receipt(str(self.directory), self.receipt)
        self.assertEqual(target.read_bytes(), b"EXISTING_TEST_SENTINEL")
        self.assertEqual(target.stat().st_ino, original.st_ino)
        self.assertEqual([entry.name for entry in self.directory.iterdir()], [self.name])

    def test_symlink_component_and_final_leaf_are_refused(self):
        link = self.root / "linked-directory"
        link.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(OSError):
            langsmith.publish_verification_receipt(str(link), self.receipt)
        self.assertEqual(list(self.directory.iterdir()), [])
        sentinel = self.root / "leaf-sentinel"
        sentinel.write_bytes(b"UNTOUCHED_TEST_SENTINEL")
        target = self.directory / self.name
        target.symlink_to(sentinel)
        with self.assertRaises(FileExistsError):
            langsmith.publish_verification_receipt(str(self.directory), self.receipt)
        self.assertTrue(target.is_symlink())
        self.assertEqual(sentinel.read_bytes(), b"UNTOUCHED_TEST_SENTINEL")
        self.assertEqual([entry.name for entry in self.directory.iterdir()], [self.name])

    def test_preexisting_temp_is_not_removed_but_owned_temp_cleans_after_link_failure(self):
        fixed = UUID(int=999)
        temporary = self.directory / ("." + self.receipt["root_run_id"] + "." + fixed.hex + ".tmp")
        temporary.write_bytes(b"PREEXISTING_TEMP_SENTINEL")
        before = temporary.stat()
        with patch.object(langsmith, "uuid4", lambda: fixed):
            with self.assertRaises(FileExistsError):
                langsmith.publish_verification_receipt(str(self.directory), self.receipt)
        self.assertEqual(temporary.read_bytes(), b"PREEXISTING_TEMP_SENTINEL")
        self.assertEqual(temporary.stat().st_ino, before.st_ino)
        other = UUID(int=1000)
        with patch.object(langsmith, "uuid4", lambda: other), patch.object(os, "link", side_effect=OSError("SYNTHETIC_FAILURE")):
            with self.assertRaises(OSError):
                langsmith.publish_verification_receipt(str(self.directory), self.receipt)
        self.assertEqual([entry.name for entry in self.directory.iterdir()], [temporary.name])

from scr.trace_export import VerificationLifecycle as State, ModelStartFact as Start

class LifecycleContract(unittest.TestCase):
    def test_cold_deferral_before_handler_retains_token_then_success(self):
        state = State()
        first = state.claim(attempts=1, lease_fence=10)
        state.requeue(10)
        second = state.claim(attempts=2, lease_fence=11)
        self.assertEqual(first, second)
        self.assertEqual(second, state.current_token(11))
        run = UUID(int=1)
        state.plan_answer(second, run)
        state.start(second, Start(run, "answer", True))
        state.bind(second, run)
        self.assertFalse(state.loss_detected)
        self.assertEqual(state.final_binding_id, run)

    def test_owner_and_channel_requeues_are_sequential_not_new_lifecycles(self):
        state = State()
        token = state.claim(attempts=1, lease_fence=1)
        for attempt in (2, 3):
            state.requeue(attempt - 1)
            self.assertEqual(state.claim(attempts=attempt, lease_fence=attempt), token)
        state.no_answer(token, "course_choice")
        self.assertFalse(state.loss_detected)
        self.assertEqual(state.no_answer_reason, "course_choice")

    def test_known_provider_rejection_preserves_previous_starts_and_finishes(self):
        state = State()
        token = state.claim(attempts=1, lease_fence=1)
        state.plan_answer(token, UUID(int=1))
        state.start(token, Start(UUID(int=1), "answer", True))
        failed = SimpleNamespace(run_id=UUID(int=1), invocation_kind="answer", outcome="failed", raw_completion=None)
        state.requeue(1)
        state.claim(attempts=2, lease_fence=2)
        state.plan_answer(token, UUID(int=2))
        state.start(token, Start(UUID(int=2), "answer", True))
        state.bind(token, UUID(int=2))
        succeeded = SimpleNamespace(run_id=UUID(int=2), invocation_kind="answer", outcome="succeeded", raw_completion="RAW")
        summary = state.expectation(question="Q", final_answer="A", completions=(failed, succeeded), digest=lambda _: {"sha256": "a" * 64})
        self.assertEqual(len(summary["starts"]), 2)
        self.assertEqual([row["outcome"] for row in summary["completions"]], ["failed", "succeeded"])
        self.assertFalse(summary["loss_detected"])

    def test_restart_or_evicted_record_does_not_infer_prior_zero_calls(self):
        state = State()
        state.claim(attempts=2, lease_fence=5)
        self.assertFalse(state.lifecycle_started)
        self.assertTrue(state.loss_detected)
        self.assertIsNone(state.current_token(5))

    def test_eviction_between_claim_and_start_rejects_old_token(self):
        original = State()
        token = original.claim(attempts=1, lease_fence=1)
        recreated = State()
        recreated.start(token, Start(UUID(int=1), "answer", True))
        self.assertTrue(recreated.loss_detected)
        self.assertEqual(recreated.starts, [])

    def test_claim_gap_duplicate_missing_requeue_or_wrong_fence_mark_loss(self):
        for attempt, fence, requeue in ((3, 3, True), (1, 1, True), (2, 2, False), (2, 1, True)):
            with self.subTest(attempt=attempt, fence=fence, requeue=requeue):
                state = State()
                state.claim(attempts=1, lease_fence=1)
                if requeue:
                    state.requeue(1)
                state.claim(attempts=attempt, lease_fence=fence)
                self.assertTrue(state.loss_detected)

    def test_requeue_requires_exact_current_fence_and_is_not_duplicated(self):
        for fence in (False, "1", 0, 2):
            state = State()
            state.claim(attempts=1, lease_fence=1)
            state.requeue(fence)
            self.assertTrue(state.loss_detected)
        state = State()
        state.claim(attempts=1, lease_fence=1)
        state.requeue(1)
        state.requeue(1)
        self.assertTrue(state.loss_detected)

    def test_no_model_reason_is_explicit_and_rewrite_is_preserved(self):
        state = State()
        token = state.claim(attempts=1, lease_fence=1)
        state.start(token, Start(UUID(int=1), "query_rewrite", False))
        state.no_answer(token, "clarification")
        self.assertEqual(len(state.starts), 1)
        self.assertEqual(state.starts[0].kind, "query_rewrite")
        self.assertIsNone(state.expected_final_invocation_id)
        self.assertIsNone(state.final_binding_id)
        self.assertFalse(state.loss_detected)
        self.assertIsNone(State().no_answer_reason)

    def test_duplicate_or_overflow_start_is_visible_and_bounded(self):
        state = State()
        token = state.claim(attempts=1, lease_fence=1)
        for value in range(1, 18):
            state.start(token, Start(UUID(int=value), "query_rewrite", False))
        self.assertEqual(len(state.starts), 16)
        self.assertTrue(state.loss_detected)
        state = State()
        token = state.claim(attempts=1, lease_fence=1)
        fact = Start(UUID(int=1), "query_rewrite", False)
        state.start(token, fact)
        state.start(token, fact)
        self.assertTrue(state.loss_detected)
        self.assertEqual(len(state.starts), 1)

    def test_metadata_representations_do_not_reveal_supplied_containers(self):
        fact = Start(UUID(int=1), "answer", True, ("CANARY",), {"CANARY": "CANARY"})
        state = State(starts=[fact])
        self.assertNotIn("CANARY", repr(fact))
        self.assertNotIn("CANARY", repr(state))
        self.assertNotIn("CANARY", repr(state.starts))
