"""The v2 runner drives the real ``_generate_answer`` with in-memory edges (no GPU, no database).

    .venv/bin/python -m pytest tools/dev/harness_eval/tests -q
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.integrations import raven_job_service as jobs

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"harness_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("runner")
COURSE_REF = "course/" + "a" * 64


class FakeLibrary:
    """The assembler port: one excerpt ``S1`` (or none) for every question."""

    _serving_context_tokens = 32_768
    _max_answer_tokens = 2_048
    search_deadline_seconds = 60.0

    def __init__(self, *, excerpt: str | None = "The retina converts light into neural signals.") -> None:
        self.excerpt = excerpt
        self.calls: list[dict] = []

    def preflight(self, **_kwargs):
        return True

    def prepare(self, **kwargs):
        from scr.stores.library.retrieval_context import (
            LibrarySelection, LibrarySource, PreparedNativeLibraryContext, RetrievalDecision, SourceGroundedPrompt,
            build_outside_sources_prompt, no_context_response,
        )

        self.calls.append(kwargs)
        question = kwargs["question"]
        language = "ar" if any("؀" <= ch <= "ۿ" for ch in question) else "en"
        if self.excerpt is None:
            empty = RetrievalDecision(LibrarySelection(COURSE_REF), (), "not_configured", True)
            return PreparedNativeLibraryContext(
                empty, None, no_context_response(language=language), question,
                general_prompt=build_outside_sources_prompt(
                    question=question, prior_messages=kwargs["prior_messages"], max_answer_tokens=512,
                    additional_system_instruction=kwargs["additional_system_instruction"]),
            )
        source = LibrarySource(
            label="S1", resource_id=uuid4(), version_id=uuid4(), course_ref=COURSE_REF, chapter_ref=None,
            scope="public", owner_user_id=None, point_id=uuid4(), collection_name="university_materials",
            chunk_index=0, page=3, score=0.9, text=self.excerpt,
        )
        prompt = SourceGroundedPrompt(messages=(("system", "source policy"), ("user", question)), sources=(source,),
                                      max_answer_tokens=512, language=language)
        decision = RetrievalDecision(LibrarySelection(COURSE_REF), (source,), "not_configured", False)
        return PreparedNativeLibraryContext(decision, prompt, None, question)


class FakeModel:
    """``generate_with_telemetry`` answers from a script; the turn analysis returns ``turn``."""

    def __init__(self, answers, *, turn: dict | None = None) -> None:
        self.answers = list(answers)
        self.turn = turn
        self.calls: list[dict] = []

    async def generate_with_telemetry(self, **kwargs):
        from scr.integrations.raven_chat_service import ModelAnswer

        self.calls.append(kwargs)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return ModelAnswer(text=answer, finish_reason="stop", output_tokens=len(answer.split()))

    def __getattr__(self, name):
        if name == "complete_turn_analysis" and self.turn is not None:
            async def analyse(**_kwargs):
                from scr.integrations.raven_chat_service import ModelAnswer

                return ModelAnswer(text=json.dumps(self.turn), finish_reason="stop")
            return analyse
        raise AttributeError(name)


class ProviderDown(RuntimeError):
    """Named like the gateway's unavailable errors."""


ProviderDown.__name__ = "ModelGatewayUnavailable"


def make_runtime(model, library=None, *, bundle_extra=None, runtime_settings=None):
    chat_settings = SimpleNamespace(
        history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test", max_new_tokens=512,
        retry_sampling=None, answer_min_tokens=48, memory_token_budget=6_000, site="raven.localhost",
    )
    bundle = {"variant": {"name": "test"}, "owner": "student-a", "site": "raven.localhost", "run_id": "t",
              "harness_commit": "abc123", "server_release": "rel", "images": {}, **(bundle_extra or {})}
    return runner.EvaluationRuntime(
        bundle=bundle, assembler=library if library is not None else FakeLibrary(), llm=model,
        chat_settings=chat_settings, runtime_settings=runtime_settings, chapters_of=lambda _ref: (),
    )


def case(**values):
    base = {"id": "c1", "split": "dev", "kind": "fact", "lang": "en", "reply_lang": "en",
            "question": "What does the retina do?", "history": [],
            "material": {"type": "course", "course_id": "refraction"}, "gold": ["converts light into neural"],
            "images": [], "files": []}
    return {**base, **values}


@pytest.fixture(autouse=True)
def _restore_generate(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    import scr.integrations.raven_job_service as jobs

    original = jobs._generate_with_telemetry
    yield
    jobs._generate_with_telemetry = original


def test_a_sourced_answer_runs_the_real_handler_and_records_everything() -> None:
    model = FakeModel(["The retina turns light into neural signals [S1]."])
    library = FakeLibrary()
    row = asyncio.run(make_runtime(model, library).run_case(case()))
    assert row["status"] == "answered" and not row["provider_error"]
    assert row["persist"] == "persist_native_answer_if_fenced"
    assert "neural signals" in row["answer"]
    assert row["raw_answer"].endswith("[S1].")
    assert row["retrieval"]["gold_in_kept"] == [True]
    assert row["retrieval"]["sources"][0]["label"] == "S1"
    assert row["harness_commit"] == "abc123" and row["started_at"] and row["rep"] == 0
    assert row["decision"]["outcome"]
    assert library.calls and library.calls[0]["selection_json"]


def test_history_with_an_earlier_answer_reaches_the_library() -> None:
    model = FakeModel(["Treatment is with drops [S1]."])
    library = FakeLibrary()
    follow = case(question="And how is it treated?", history=[["user", "What is glaucoma?"],
                                                              ["assistant", "Glaucoma damages the optic nerve."]])
    row = asyncio.run(make_runtime(model, library).run_case(follow))
    assert row["status"] == "answered"
    assert library.calls[0]["prior_messages"] == (("user", "What is glaucoma?"),
                                                  ("assistant", "Glaucoma damages the optic nerve."))


def test_a_provider_failure_is_an_error_never_an_empty_answer() -> None:
    model = FakeModel([ProviderDown("503 from the gateway")])
    row = asyncio.run(make_runtime(model).run_case(case()))
    assert row["status"] == "error"
    assert row["provider_error"] is True
    assert not row.get("answer")


def test_a_degenerate_answer_is_regenerated_on_the_real_path() -> None:
    from scr.integrations.raven_chat_service import SamplingProfile
    from scr.shared.answer_quality import AnswerQualitySettings

    model = FakeModel(["", "The retina converts light into signals for the brain [S1]."])
    runtime = make_runtime(model, runtime_settings=SimpleNamespace(
        answer_quality=AnswerQualitySettings(regeneration_timeout_seconds=5)))
    runtime.handler._chat._settings.retry_sampling = SamplingProfile(name="retry", temperature=0.7)
    row = asyncio.run(runtime.run_case(case()))
    assert row["status"] == "answered"
    assert row["regenerated"] is True
    assert len([g for g in row["generations"] if not g["response_format"]]) == 2
    assert "signals for the brain" in row["answer"]


def test_an_image_question_with_no_material_goes_to_the_model_with_its_image() -> None:
    model = FakeModel(["The diagram shows the cornea, lens and retina."])
    path = "test/evaluation/sources/nei_eye_diagram_sagittal_public_domain.jpg"
    images = {path: base64.b64encode((ROOT / path).read_bytes()).decode()}
    library = FakeLibrary()
    row = asyncio.run(make_runtime(model, library, bundle_extra={"images": images}).run_case(
        case(question="", material={"type": "none"}, images=[path], gold=[])))
    assert row["status"] == "answered", row
    assert row["generations"][0]["messages"][-1]["images"] == 1
    assert not library.calls  # an image question never searches


def test_unstaged_student_files_are_skipped_not_failed() -> None:
    row = asyncio.run(make_runtime(FakeModel(["x"])).run_case(case(
        material={"type": "files", "course_id": "assistant-canary"},
        files=[{"path": ".cache/harness/files/en-glaucoma.pdf", "mode": "selected"}])))
    assert row["status"] == "skipped" and row["reason"] == "file_not_staged"


def test_a_sent_file_is_answered_from_exactly_that_file() -> None:
    resource = str(uuid4())
    library = FakeLibrary()
    file_map = {".cache/harness/files/en-glaucoma.pdf": {"resource_id": resource, "idempotency_key": "k" * 32}}
    row = asyncio.run(make_runtime(FakeModel(["From your file [S1]."]), library,
                                   bundle_extra={"file_map": file_map}).run_case(case(
        material={"type": "files", "course_id": "assistant-canary"},
        files=[{"path": ".cache/harness/files/en-glaucoma.pdf", "mode": "sent"}])))
    assert row["status"] == "answered", row
    assert resource in library.calls[0]["selection_json"]


def test_a_retrieval_only_run_calls_no_answer_model() -> None:
    model = FakeModel([AssertionError("the answer model must not be called")])
    row = asyncio.run(make_runtime(model, bundle_extra={"retrieval_only": True}).run_case(case()))
    assert row["status"] == "answered"
    assert row["generations"][0]["stub"] is True
    assert row["retrieval"]["gold_in_kept"] == [True]


def test_the_abort_rule_trips_on_provider_errors_in_the_window() -> None:
    tracker = runner.AbortTracker(window=10, rate=0.02)
    assert not any(tracker.record(False) for _ in range(20))
    assert tracker.record(True) is True
    loose = runner.AbortTracker(window=10, rate=0.2)
    assert not loose.record(True) and not loose.record(True)
    assert loose.record(True) is True


def test_run_all_stops_when_the_rule_trips_and_marks_the_run_invalid() -> None:
    model = FakeModel([ProviderDown("down")])
    rows = []
    summary = asyncio.run(runner.run_all(make_runtime(model), [case(id=f"c{i}") for i in range(5)],
                                         emit=rows.append, repeat=2, concurrency=1))
    assert summary["invalid"] is True and summary["planned"] == 10
    assert summary["rows"] < 10 and all(r["status"] == "error" for r in rows)


def test_repeat_runs_every_case_again() -> None:
    rows = []
    summary = asyncio.run(runner.run_all(make_runtime(FakeModel(["Answer [S1]."])), [case()], emit=rows.append,
                                         repeat=3, concurrency=2))
    assert summary == {"rows": 3, "provider_errors": 0, "invalid": False, "planned": 3}
    assert sorted(r["rep"] for r in rows) == [0, 1, 2]


def test_env_overrides_are_checked_and_applied() -> None:
    environ: dict[str, str] = {}
    previous = runner.apply_env_overrides({"RAVEN_LIBRARY_RERANK_KEEP": 8, "RAVEN_X_ENABLED": True}, environ)
    assert environ == {"RAVEN_LIBRARY_RERANK_KEEP": "8", "RAVEN_X_ENABLED": "true"}
    assert previous == {"RAVEN_LIBRARY_RERANK_KEEP": None, "RAVEN_X_ENABLED": None}
    with pytest.raises(ValueError):
        runner.apply_env_overrides({"PATH": "/tmp"}, environ)
    with pytest.raises(ValueError):
        runner.apply_env_overrides({"RAVEN_A": ["list"]}, environ)


def test_prompt_overrides_only_touch_prompt_string_constants() -> None:
    from scr.shared.prompts import social

    original = social.SOCIAL
    try:
        previous = runner.apply_prompt_overrides({"scr.shared.prompts.social.SOCIAL": "Be brief."})
        assert social.SOCIAL == "Be brief." and previous == {"scr.shared.prompts.social.SOCIAL": original}
    finally:
        social.SOCIAL = original
    with pytest.raises(ValueError):
        runner.apply_prompt_overrides({"scr.integrations.raven_job_service.LOGGER": "x"})
    with pytest.raises(ValueError):
        runner.apply_prompt_overrides({"scr.shared.prompts.social.NOT_THERE": "x"})


def test_the_handler_never_opens_a_database_session() -> None:
    runtime = make_runtime(FakeModel(["Answer [S1]."]))
    with pytest.raises(RuntimeError, match="must not open a database"):
        runtime.handler._session_factory()


def test_a_command_is_answered_by_the_fixed_reply_with_no_model_call() -> None:
    model = FakeModel([AssertionError("a command never reaches the model")])
    row = asyncio.run(make_runtime(model).run_case(case(question="/مساعدة", gold=[])))
    assert row["status"] == "answered", row
    assert row["persist"] == "persist_native_assistant_answer_if_fenced"
    assert row["generations"] == [] and row["answer"]


def test_ok_after_a_cut_answer_takes_the_social_route_without_the_cut_text() -> None:
    model = FakeModel(["You're welcome!"], turn={"turn_type": "social", "refers_to_attachment": False,
                                                 "refers_to_selected_material": False})
    cut = "The layers of the cornea that can regenerate are"
    row = asyncio.run(make_runtime(model).run_case(case(
        question="ok", gold=[], material={"type": "none"},
        history=[["user", "Explain the layers of the cornea."], ["assistant", cut]])))
    assert row["status"] == "answered", row
    assert row["turn_type"] == "social"
    sent = model.calls[-1]["messages"]
    assert all(cut not in message.content for message in sent)


def test_every_corpus_case_runs_on_the_production_path_with_fakes() -> None:
    """The dry run of the whole corpus v2: no case breaks the runner or the handler."""
    run = load("run")
    cases = run.load_cases()
    images = {p: base64.b64encode((ROOT / p).read_bytes()).decode() for c in cases for p in c["images"]}
    runtime = make_runtime(FakeModel(["A full answer about the question [S1]."]), bundle_extra={"images": images})
    rows: list[dict] = []
    summary = asyncio.run(runner.run_all(runtime, cases, emit=rows.append, concurrency=8,
                                         abort=runner.AbortTracker(window=10, rate=0.5)))
    assert summary["rows"] == len(cases) and not summary["invalid"]
    bad = [(r["id"], r.get("error"), r.get("failure")) for r in rows if r["status"] == "error"]
    assert not bad, bad[:5]
    # A DICOM question image is refused with the PNG-or-JPEG notice (2026-11-16), exactly those.
    refused = {r["id"] for r in rows if r["status"] == "refused"}
    assert refused == {c["id"] for c in cases if any(p.endswith(".dcm") for p in c["images"])}, refused
    skipped = {r["id"] for r in rows if r["status"] == "skipped"}
    assert skipped == {c["id"] for c in cases if c["material"]["type"] == "files"}


def test_every_phase_2_variant_reaches_the_retrieval_policy() -> None:
    """The variant's env is what retrieval reads (free; no model): no silently ignored setting."""
    variants = {v["name"]: v for v in json.loads((HERE / "variants_v2.json").read_text(encoding="utf-8"))}
    expected = {"p2-base": {}, "p2-cap3": {"max_per_resource": 3},
                "p2-shape": {"chunk_classifier": "shape-v1"},
                "p2-cap3-shape": {"max_per_resource": 3, "chunk_classifier": "shape-v1"}}
    for name, want in expected.items():
        previous = runner.apply_env_overrides(variants[name]["env"])
        try:
            evidence = jobs._library_post_processing_policy().evidence()
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        got = {k: evidence[k] for k in ("max_per_resource", "chunk_classifier") if k in evidence}
        assert got == want, (name, evidence)
