"""The CLI: validate, export and score, offline, with closed exit codes and text-free output."""

from __future__ import annotations

import ast
import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from test.tools.answer_evaluation._support import (
    DEFAULT_LATENCY,
    OUT_DIR,
    SECRET,
    SEED_PATH,
    STUDENT,
    export,
    load_document,
    mutated,
    set_document,
    write_document,
    write_latency_report,
    write_run,
)
from tools.answer_evaluation import __main__ as cli
from tools.answer_evaluation.evalset import set_fragments
from tools.answer_evaluation.metrics import report_exempt
from tools.student_simulation.reports import assert_text_free

PACKAGE = Path(cli.__file__).resolve().parent
#: Bound before the autouse fixture replaces them: only the import-isolation test
#: starts a child interpreter, and only to read its ``sys.modules``.
_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the evaluator CLI must not start a process or reach a network")

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)


def _main(argv, repo_root: Path) -> tuple[int, str]:
    out = io.StringIO()
    return cli.main([str(item) for item in argv], stdout=out, repo_root=repo_root), out.getvalue()


def _rig(tmp_path: Path, *, overrides=None, drop=(), shards=None):
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    selected = result.shards if shards is None else [result.shards[index] for index in shards]
    runs = [write_run(tmp_path, loaded, shard, run_number=number, overrides=overrides, drop=drop)
            for number, shard in enumerate(selected, start=1)]
    return loaded, result, runs


def _score(tmp_path: Path, loaded, result, runs, *extra) -> tuple[int, str]:
    return _main(["score", "--set", loaded.path, "--shards-index", result.index_path, "--runs", *runs, *extra],
                 tmp_path)


def test_validate_accepts_the_seed_and_prints_no_text(tmp_path: Path) -> None:
    code, output = _main(["validate", "--set", SEED_PATH, "--require-plan-distribution"], tmp_path)
    assert code == 0
    assert "plan_distribution_violations=0" in output and '"questions": 100' in output
    assert not any("؀" <= character <= "ۿ" for character in output)
    assert "glaucoma" not in output.lower()


def test_validate_refuses_a_broken_set_without_echoing_it(tmp_path: Path) -> None:
    broken = mutated(set_document(), ("conversations", 0, "questions", 0, "kind"), "outside_source")
    code, output = _main(["validate", "--set", write_document(tmp_path, broken)], tmp_path)
    assert code == 2 and "outside_source_needs_declaration" in output
    assert SECRET not in output and "retinopathy" not in output


def test_require_plan_distribution_makes_a_deviation_a_refusal(tmp_path: Path) -> None:
    path = write_document(tmp_path, set_document())
    code, output = _main(["validate", "--set", path], tmp_path)
    assert code == 0 and "total_out_of_range" in output
    code, output = _main(["validate", "--set", path, "--require-plan-distribution"], tmp_path)
    assert code == 2 and "REFUSED plan_distribution" in output


def test_export_writes_shards_and_an_index_and_prints_plan_commands_without_running_them(tmp_path: Path) -> None:
    path = write_document(tmp_path, set_document())
    code, output = _main(["export", "--set", path, "--out-dir", OUT_DIR], tmp_path)
    assert code == 0
    directory = tmp_path / OUT_DIR
    shards = sorted(directory.glob("ut-set-s*.json"))
    assert len(shards) == 2 and (directory / "shards-index.json").is_file()
    for shard in shards:
        assert f"python -m tools.student_simulation plan --questions {OUT_DIR}/{shard.name}" in output
    assert "nothing was run" in output and SECRET not in output
    assert "without --strict-quality" in output


def test_export_refuses_a_student_source_that_is_not_synthetic_with_exit_two(tmp_path: Path) -> None:
    email = "student@university.edu"
    real = json.loads(json.dumps(STUDENT.file.model_dump(by_alias=True)))
    real["student"]["owner_user_id"] = email
    student = write_document(tmp_path, real, name="student.json")
    path = write_document(tmp_path, set_document())
    code, output = _main(["export", "--set", path, "--out-dir", OUT_DIR, "--student-from", student], tmp_path)
    assert code == 2 and output.startswith("REFUSED questions_invalid")
    assert email not in output and "university" not in output and "Traceback" not in output
    assert not (tmp_path / OUT_DIR).exists()
    # The reviewed default source exports, so the refusal is the student's, not the set's.
    code, _output = _main(["export", "--set", path, "--out-dir", OUT_DIR], tmp_path)
    assert code == 0


def _read_only_private(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for part in (directory, *directory.parents):
        if part.name == ".cache":
            break
        os.chmod(part, 0o700)
    os.chmod(directory, 0o500)
    return directory


@pytest.mark.parametrize("blocker", ["shard_name_is_a_directory", "read_only_directory"])
def test_export_turns_an_unwritable_destination_into_a_fixed_refusal(tmp_path: Path, blocker: str) -> None:
    path = write_document(tmp_path, set_document())
    target = tmp_path / OUT_DIR
    if blocker == "shard_name_is_a_directory":
        (target / "ut-set-s01.json").mkdir(parents=True)
        for part in (target / "ut-set-s01.json", target, target.parent, target.parent.parent):
            os.chmod(part, 0o700)
    else:
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        _read_only_private(target)
    try:
        code, output = _main(["export", "--set", path, "--out-dir", OUT_DIR], tmp_path)
    finally:
        os.chmod(target, 0o700)
    assert code == 2 and output == "REFUSED export: out_dir_unwritable\n"
    assert not (target / "shards-index.json").exists()


@pytest.mark.parametrize("blocker", ["report_name_is_a_directory", "read_only_directory", "read_only_parent"])
def test_score_turns_an_unwritable_out_directory_into_a_fixed_refusal(tmp_path: Path, blocker: str) -> None:
    loaded, result, runs = _rig(tmp_path)
    scores = tmp_path / ".cache" / "student-simulation" / "scores"
    out = ".cache/student-simulation/scores"
    if blocker == "report_name_is_a_directory":
        (scores / "answer-evaluation.json").mkdir(parents=True, mode=0o700)
        os.chmod(scores, 0o700)
    else:
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        _read_only_private(scores)
        if blocker == "read_only_parent":
            out = ".cache/student-simulation/scores/inner"  # prepare_report_base cannot create it
    try:
        code, output = _score(tmp_path, loaded, result, runs, "--out", out)
    finally:
        os.chmod(scores, 0o700)
    # Exit 2, never 1: a write failure is not a failed answer gate.
    assert code == 2 and output == "REFUSED score: out_unwritable\n"
    assert not (tmp_path / out / "answer-evaluation.json").is_file()


def test_export_refuses_a_destination_outside_its_tree(tmp_path: Path) -> None:
    path = write_document(tmp_path, set_document())
    code, output = _main(["export", "--set", path, "--out-dir", ".cache/student-simulation/elsewhere"], tmp_path)
    assert code == 2 and "out_dir_outside_answer_evaluation" in output


def test_score_passes_on_perfect_runs_and_writes_the_document(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path)
    code, output = _score(tmp_path, loaded, result, runs, "--out", ".cache/student-simulation/scores")
    assert code == 0
    report = json.loads(output)
    assert report["verdict"] == "pass" and report["provisional"] is True
    assert [run["shard_id"] for run in report["runs"]] == ["ut-set-s01", "ut-set-s02"]
    assert report["runs"][0]["git_head"] == "0123456789abcdef0123456789abcdef01234567"
    written = json.loads((tmp_path / ".cache/student-simulation/scores/answer-evaluation.json").read_text("utf-8"))
    assert written == report


def test_score_exits_one_when_a_gate_fails(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path, overrides={"e1": {"cited_labels": []}})
    code, output = _score(tmp_path, loaded, result, runs)
    assert code == 1 and json.loads(output)["verdict"] == "fail"


def test_score_exits_two_on_a_binding_refusal(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path)
    code, output = _score(tmp_path, loaded, result, [runs[0], runs[0]])
    assert code == 2 and "duplicate_shard_run" in output
    other = mutated(set_document(), ("version",), 7)
    (tmp_path / "other").mkdir()
    other_path = write_document(tmp_path / "other", other)
    code, output = _main(["score", "--set", other_path, "--shards-index", result.index_path, "--runs", *runs],
                         tmp_path)
    assert code == 2 and "other_set" in output


def test_score_exits_three_when_incomplete_and_zero_or_one_with_allow_partial(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path, shards=[0])
    code, output = _score(tmp_path, loaded, result, runs)
    assert code == 3 and json.loads(output)["coverage"]["complete"] is False
    # ar and en negatives live in the shard that did not run: with partial scoring they are unmeasured.
    code, output = _score(tmp_path, loaded, result, runs, "--allow-partial")
    assert code == 3 and json.loads(output)["verdict"] == "incomplete"
    tmp_full = tmp_path / "full"
    tmp_full.mkdir()
    loaded, result, runs = _rig(tmp_full)
    code, output = _score(tmp_full, loaded, result, runs, "--allow-partial")
    assert code == 0
    (tmp_path / "bad").mkdir()
    loaded_bad, result_bad, runs_bad = _rig(tmp_path / "bad", overrides={
        "a3": {"outcome": "model", "cited_labels": [1], "displayed_labels": ["S1"]}})
    code, output = _score(tmp_path / "bad", loaded_bad, result_bad, runs_bad, "--allow-partial",
                          "--min-negative-declaration-rate", "0.9")
    assert code == 1


def test_score_never_exits_zero_when_most_questions_were_not_delivered(tmp_path: Path) -> None:
    # Every row exists, but only one negative question per language was delivered:
    # every answer gate is met on those two, and that is not a pass.
    loaded = load_document(tmp_path)
    undelivered = {"job_status": None, "outcome": None, "cited_labels": None, "displayed_labels": None,
                   "displayed_title_sha256": None}
    overrides = {question.id: undelivered for question in loaded.file.questions if question.id not in ("e3", "a3")}
    loaded, result, runs = _rig(tmp_path, overrides=overrides)
    code, output = _score(tmp_path, loaded, result, runs)
    report = json.loads(output)
    assert code == 3 and report["verdict"] == "incomplete"
    assert report["coverage"]["observed"] == 8 and report["coverage"]["delivered"] == 2
    code, output = _score(tmp_path, loaded, result, runs, "--allow-partial")
    assert code == 3 and json.loads(output)["verdict"] == "partial"


def test_score_never_exits_zero_when_a_run_did_not_exit_zero(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    runs = [write_run(tmp_path, loaded, shard, run_number=number, exit_code=3 if number == 2 else 0)
            for number, shard in enumerate(result.shards, start=1)]
    for extra in ((), ("--allow-partial",)):
        code, output = _score(tmp_path, loaded, result, runs, *extra)
        report = json.loads(output)
        assert code == 3 and report["verdict"] == "incomplete", extra
        gate = next(gate for gate in report["gates"] if gate["name"] == "runs_exit_zero")
        assert gate == {"name": "runs_exit_zero", "runs": 2, "threshold": 0, "observed": 1, "met": False}
        assert [run["exit_code"] for run in report["runs"]] == [0, 3]


def test_score_refuses_a_strict_quality_run_that_exited_non_zero(tmp_path: Path) -> None:
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    runs = [write_run(tmp_path, loaded, shard, run_number=number, exit_code=3 if number == 2 else 0,
                      options={"strict_quality": True})
            for number, shard in enumerate(result.shards, start=1)]
    code, output = _score(tmp_path, loaded, result, runs)
    assert code == 2 and output == "REFUSED runs_refused: run[1]: options.strict_quality: strict_quality_run\n"


@pytest.mark.parametrize(("git_head", "shown"), [
    ("0123456789abcdef0123456789abcdef01234567", "0123456789abcdef0123456789abcdef01234567"),
    ("g" * 40, None),
    ("0123456789ABCDEF0123456789ABCDEF01234567", None),
    ("0123456789abcdef", None),
    (None, None),
])
def test_only_a_full_lowercase_hex_git_head_reaches_the_output(tmp_path: Path, git_head, shown) -> None:
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    runs = [write_run(tmp_path, loaded, shard, run_number=number, git_head=git_head)
            for number, shard in enumerate(result.shards, start=1)]
    code, output = _score(tmp_path, loaded, result, runs)
    assert code == 0
    assert [run["git_head"] for run in json.loads(output)["runs"]] == [shown, shown]


@pytest.mark.parametrize("rate", ["0", "1.5", "abc"])
def test_the_negative_declaration_threshold_is_bounded(tmp_path: Path, rate: str) -> None:
    loaded, result, runs = _rig(tmp_path)
    code, output = _score(tmp_path, loaded, result, runs, "--min-negative-declaration-rate", rate)
    assert code == 2 and output.startswith("usage error")


def test_the_output_is_text_free(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path)
    code, output = _score(tmp_path, loaded, result, runs)
    report = json.loads(output)
    assert_text_free(report, fragments=set_fragments(loaded.file),
                     exempt=report_exempt(loaded.file, shard_ids=[shard.id for shard in result.shards]))
    lowered = output.lower()
    for word in (SECRET.lower(), "retinopathy", "meningitis", "handbook", "src-alpha", "src-beta"):
        assert word not in lowered
    assert not any("؀" <= character <= "ۿ" for character in output)


def _leak_run_id(run: Path, value: str) -> None:
    """Rewrite a written run's manifest so its ``run_id`` -- a free-form id the reader admits -- carries words."""

    path = run / "run-manifest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["run_id"] = value
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("out", [None, ".cache/student-simulation/leak-scores"])
def test_a_report_that_would_carry_question_words_is_refused_not_printed(tmp_path: Path, out) -> None:
    loaded, result, runs = _rig(tmp_path)
    # Matches the manifest's run_id pattern, and repeats two words of question e1.
    _leak_run_id(runs[0], f"{SECRET.lower()}-retinopathy")
    extra = () if out is None else ("--out", out)
    code, output = _score(tmp_path, loaded, result, runs, *extra)
    assert code == 2 and output.startswith("REFUSED")
    assert "retinopathy" not in output.lower() and SECRET.lower() not in output.lower()
    assert "{" not in output  # no part of the report reached stdout
    if out is not None:
        assert not (tmp_path / out / "answer-evaluation.json").exists()


@pytest.mark.parametrize("command", ["validate", "score"])
@pytest.mark.parametrize("suffix", [".json", ".yaml"])
def test_a_deeply_nested_input_is_refused_with_exit_two_not_a_traceback(tmp_path: Path, command: str,
                                                                        suffix: str) -> None:
    depth = 100_000
    deep = tmp_path / f"deep{suffix}"
    deep.write_text("[" * depth + "]" * depth, encoding="utf-8")
    if command == "validate":
        code, output = _main(["validate", "--set", deep], tmp_path)
        assert code == 2 and "evaluation_set: unparseable" in output
        return
    loaded, result, runs = _rig(tmp_path)
    (runs[0] / "run-manifest.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
    code, output = _score(tmp_path, loaded, result, runs)
    assert code == 2 and "run-manifest: unparseable" in output
    assert "Traceback" not in output and "RecursionError" not in output


def test_a_set_whose_id_repeats_a_reference_word_is_refused_before_anything(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path)
    leaking = mutated(set_document(), ("id",), "dotted")
    (tmp_path / "leak").mkdir()
    path = write_document(tmp_path / "leak", leaking)
    code, output = _main(["score", "--set", path, "--shards-index", result.index_path, "--runs", *runs], tmp_path)
    assert code == 2 and "id_repeats_a_word_of_the_set" in output
    code, output = _main(["export", "--set", path, "--out-dir", f"{OUT_DIR}-leak"], tmp_path)
    assert code == 2 and not (tmp_path / f"{OUT_DIR}-leak").exists()


def test_score_refuses_an_out_directory_outside_the_simulation_tree(tmp_path: Path) -> None:
    loaded, result, runs = _rig(tmp_path)
    code, output = _score(tmp_path, loaded, result, runs, "--out", ".cache/serving-ledger")
    assert code == 2 and not (tmp_path / ".cache" / "serving-ledger").exists()


FORBIDDEN_MODULES = {"httpx", "requests", "socket", "subprocess", "docker", "modal", "urllib", "http", "websockets"}
FORBIDDEN_HARNESS = {
    "tools.student_simulation.driver", "tools.student_simulation.stream", "tools.student_simulation.bench_probe",
    "tools.student_simulation.gateway_probe", "tools.student_simulation.ledger_probe",
    "tools.student_simulation.__main__",
}
#: The one allowed edge to the guard: the export packs shards with the guard's own
#: plan arithmetic (``plan_refusals``) so that every shard is one the harness admits.
#: This AST check covers *direct* imports only.  Through ``export`` the CLI loads the
#: guard's whole module closure (``stream``, the probes, ``httpx``, ``subprocess``)
#: without calling it; the subprocess test below pins what the scoring path loads.
GUARD = "tools.student_simulation.guard"
GUARD_IMPORTERS = {"export.py"}


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in {
                "import_module", "__import__"}:
            names.update(arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str))
    return names


def test_the_evaluator_imports_no_network_or_process_module() -> None:
    files = sorted(PACKAGE.glob("*.py"))
    assert {path.name for path in files} == {"__init__.py", "__main__.py", "compare.py", "evalset.py", "export.py",
                                             "metrics.py", "runs.py"}
    guard_importers = set()
    for path in files:
        imported = _imports(path)
        roots = {name.split(".")[0] for name in imported}
        assert not roots & FORBIDDEN_MODULES, (path.name, roots & FORBIDDEN_MODULES)
        assert not {name for name in imported if any(name == item or name.startswith(item + ".")
                                                     for item in FORBIDDEN_HARNESS)}, path.name
        if any(name == GUARD or name.startswith(GUARD + ".") for name in imported):
            guard_importers.add(path.name)
        harness = {name for name in imported if name.startswith("tools.student_simulation")}
        allowed = {"tools.student_simulation.questions", "tools.student_simulation.reports", GUARD}
        assert {name.rsplit(".", 1)[0] if name not in allowed else name for name in harness} <= allowed | {
            "tools.student_simulation"}, (path.name, harness)
    assert guard_importers == GUARD_IMPORTERS
    # The scoring path itself never reaches the guard.
    for name in ("metrics.py", "runs.py", "evalset.py", "compare.py"):
        assert not any(item.startswith("tools.answer_evaluation.export") for item in _imports(PACKAGE / name)), name


def test_the_import_guard_catches_a_planted_import(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("def f():\n    import subprocess\n    return __import__('socket')\n", encoding="utf-8")
    assert {"subprocess", "socket"} <= _imports(planted)


SCORING_MODULES = ("tools.answer_evaluation.evalset", "tools.answer_evaluation.runs", "tools.answer_evaluation.metrics",
                   "tools.answer_evaluation.compare")


def _loaded_tools_modules(monkeypatch: pytest.MonkeyPatch, *modules: str) -> set[str]:
    """``tools.*`` modules a fresh interpreter holds after importing ``modules`` (the honest import check)."""

    code = ("import importlib, json, sys\n"
            f"for name in {list(modules)!r}:\n"
            "    importlib.import_module(name)\n"
            "print(json.dumps(sorted(m for m in sys.modules if m.startswith('tools.'))))\n")
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)  # this test's own child, not the evaluator's
    completed = _REAL_RUN([sys.executable, "-c", code], cwd=PACKAGE.parents[1], capture_output=True, text=True,
                          check=True, timeout=120)
    return set(json.loads(completed.stdout))


def test_the_scoring_path_loads_no_harness_module_even_transitively(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _loaded_tools_modules(monkeypatch, *SCORING_MODULES)
    harness = {name for name in loaded if name.startswith("tools.student_simulation.")}
    assert harness == {"tools.student_simulation.questions", "tools.student_simulation.reports"}
    assert not loaded & (FORBIDDEN_HARNESS | {GUARD, "tools.check_modal_runtime_cost"})
    assert "tools.answer_evaluation.export" not in loaded
    # The CLI is the documented exception: it loads the guard's closure through export only.
    cli_loaded = _loaded_tools_modules(monkeypatch, "tools.answer_evaluation.__main__")
    assert GUARD in cli_loaded and "tools.answer_evaluation.export" in cli_loaded



# ---------------------------------------------------------------------------
# compare (M4.10, MVP-2.5)
# ---------------------------------------------------------------------------

ARM_BASELINE = PACKAGE / "arms" / "baseline-512-50.json"


def _arm_file(directory: Path, label: str, max_new_tokens: int, rerank_candidates: int) -> Path:
    path = directory / f"{label}.json"
    path.write_text(json.dumps({"schema": "answer-evaluation-arm/1", "label": label,
                                "max_new_tokens": max_new_tokens, "rerank_candidates": rerank_candidates}),
                    encoding="utf-8")
    return path


def _arm_runs(tmp_path: Path, loaded, result, first: int, *, default=None, overrides=None) -> list[Path]:
    runs = []
    for offset, shard in enumerate(result.shards):
        directory = write_run(tmp_path, loaded, shard, run_number=first + offset, overrides=overrides)
        write_latency_report(directory, loaded, shard, default=default)
        runs.append(directory)
    return runs


def _compare_rig(tmp_path: Path, *, candidate=("rerank-30", 512, 30), candidate_default=None,
                 baseline_overrides=None, candidate_overrides=None):
    loaded = load_document(tmp_path)
    result = export(tmp_path, loaded)
    baseline_runs = _arm_runs(tmp_path, loaded, result, 1, overrides=baseline_overrides)
    window = {**DEFAULT_LATENCY, "scored": 30, "retrieved": 50, "rerank_ms": 2_000}
    candidate_runs = _arm_runs(tmp_path, loaded, result, 11, default=candidate_default or window,
                               overrides=candidate_overrides)
    return loaded, result, baseline_runs, _arm_file(tmp_path, *candidate), candidate_runs


def _compare(tmp_path: Path, loaded, result, baseline_runs, candidate_config, candidate_runs, *extra,
             baseline_config=ARM_BASELINE) -> tuple[int, str]:
    return _main(["compare", "--set", loaded.path, "--shards-index", result.index_path,
                  "--baseline-config", baseline_config, "--baseline-runs", *baseline_runs,
                  "--candidate-config", candidate_config, "--candidate-runs", *candidate_runs, *extra], tmp_path)


def test_compare_recommends_the_narrower_window_and_writes_the_document(tmp_path: Path) -> None:
    rig = _compare_rig(tmp_path)
    code, output = _compare(tmp_path, *rig, "--out", ".cache/student-simulation/comparisons")
    assert code == 0, output
    report = json.loads(output)
    assert report["schema"] == "answer-evaluation-comparison/1" and report["knob"] == "rerank_candidates"
    assert report["recommendation"]["choice"] == "candidate"
    assert report["recommendation"]["applies"] == "manual-reviewed-change"
    assert report["recommendation"]["gpu_validation"] == "required"
    written = tmp_path / ".cache" / "student-simulation" / "comparisons" / "answer-evaluation-comparison.json"
    assert json.loads(written.read_text(encoding="utf-8")) == report
    assert oct(written.stat().st_mode & 0o777) == oct(0o600)
    assert SECRET.lower() not in output.lower()


def test_compare_exits_one_when_both_arms_fail_a_gate(tmp_path: Path) -> None:
    uncited = {"e1": {"cited_labels": [], "cite_markers_total": 0}}
    rig = _compare_rig(tmp_path, baseline_overrides=uncited, candidate_overrides=uncited)
    code, output = _compare(tmp_path, *rig)
    assert code == 1 and json.loads(output)["recommendation"]["reason_codes"] == ["both_arms_failed_gates"]


def test_compare_exits_three_when_the_window_never_bit(tmp_path: Path) -> None:
    rig = _compare_rig(tmp_path, candidate_default={**DEFAULT_LATENCY, "scored": 30, "retrieved": 30})
    # The baseline retrieved 50 and scored 50 > 30, so make the baseline match: rebuild with 30 retrieved.
    loaded, result, _baseline_runs, candidate_config, candidate_runs = rig
    baseline_runs = _arm_runs(tmp_path, loaded, result, 21,
                              default={**DEFAULT_LATENCY, "scored": 30, "retrieved": 30})
    code, output = _compare(tmp_path, loaded, result, baseline_runs, candidate_config, candidate_runs)
    assert code == 3 and json.loads(output)["recommendation"]["reason_codes"] == ["knob_not_exercised"]


@pytest.mark.parametrize(("candidate", "reason"), [
    (("same-as-baseline", 512, 50), "arms: arms_identical"),
    (("both-changed", 384, 30), "arms: arms_confounded"),
])
def test_compare_refuses_a_confounded_or_empty_comparison(tmp_path: Path, candidate, reason) -> None:
    rig = _compare_rig(tmp_path, candidate=candidate)
    code, output = _compare(tmp_path, *rig)
    assert code == 2 and output == f"REFUSED comparison_refused: {reason}\n"


def test_compare_refuses_a_contradicted_declaration_and_a_bad_arm_file(tmp_path: Path) -> None:
    rig = _compare_rig(tmp_path, candidate_default=dict(DEFAULT_LATENCY))  # declares 30, logs show 50 scored
    code, output = _compare(tmp_path, *rig)
    assert code == 2 and output == "REFUSED comparison_refused: arm[candidate]: arm_config_contradicted\n"
    loaded, result, baseline_runs, _config, candidate_runs = rig
    bad = _arm_file(tmp_path, "too-wide", 512, 51)
    code, output = _compare(tmp_path, loaded, result, baseline_runs, bad, candidate_runs)
    assert code == 2 and "candidate-config: rerank_candidates: less_than_equal" in output


def test_compare_refuses_a_run_without_its_latency_report(tmp_path: Path) -> None:
    loaded, result, baseline_runs, candidate_config, candidate_runs = _compare_rig(tmp_path)
    (candidate_runs[0] / "latency-report.json").unlink()
    code, output = _compare(tmp_path, loaded, result, baseline_runs, candidate_config, candidate_runs)
    assert code == 2 and output == (
        "REFUSED comparison_refused: arm[candidate] latency-report: not_a_regular_file\n")


def test_compare_refuses_a_label_that_carries_a_question_word(tmp_path: Path) -> None:
    rig = _compare_rig(tmp_path, candidate=(f"{SECRET.lower()}-30", 512, 30))
    code, output = _compare(tmp_path, *rig, "--out", ".cache/student-simulation/comparisons")
    assert code == 2 and output.startswith("REFUSED report value at ")
    assert SECRET.lower() not in output.lower()
    assert not (tmp_path / ".cache" / "student-simulation" / "comparisons"
                / "answer-evaluation-comparison.json").exists()


@pytest.mark.parametrize("blocker", ["report_name_is_a_directory", "read_only_directory"])
def test_compare_turns_an_unwritable_out_directory_into_a_fixed_refusal(tmp_path: Path, blocker: str) -> None:
    rig = _compare_rig(tmp_path)
    comparisons = tmp_path / ".cache" / "student-simulation" / "comparisons"
    if blocker == "report_name_is_a_directory":
        (comparisons / "answer-evaluation-comparison.json").mkdir(parents=True, mode=0o700)
        os.chmod(comparisons, 0o700)
    else:
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        _read_only_private(comparisons)
    try:
        code, output = _compare(tmp_path, *rig, "--out", ".cache/student-simulation/comparisons")
    finally:
        os.chmod(comparisons, 0o700)
    assert code == 2 and output == "REFUSED compare: out_unwritable\n"


@pytest.mark.parametrize("extra", [
    ["--max-net-regressions", "21"], ["--max-net-regressions", "-1"], ["--max-net-regressions", "2.0"],
    ["--min-net-improvements", "0"], ["--min-latency-gain", "0"], ["--min-latency-gain", "1"],
    ["--max-truncation-rate", "1"], ["--max-truncation-rate", "-0.1"], ["--max-truncation-rate", "nan"],
])
def test_compare_threshold_usage_errors_exit_two(tmp_path: Path, extra) -> None:
    rig = _compare_rig(tmp_path)
    code, output = _compare(tmp_path, *rig, *extra)
    assert code == 2 and output.startswith("usage error:")


def test_compare_thresholds_reach_the_decision(tmp_path: Path) -> None:
    rig = _compare_rig(tmp_path)
    # A 33% gain does not reach a 50% bar: keep the baseline.
    code, output = _compare(tmp_path, *rig, "--min-latency-gain", "0.5", "--max-truncation-rate", "0")
    report = json.loads(output)
    assert code == 0 and report["recommendation"]["choice"] == "baseline"
    assert report["thresholds"]["min_latency_gain"] == 0.5 and report["thresholds"]["max_truncation_rate"] == 0.0
