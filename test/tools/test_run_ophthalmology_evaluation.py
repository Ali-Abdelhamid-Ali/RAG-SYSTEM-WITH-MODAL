"""CLI safety boundary for the paid, frozen evaluation runner."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools.run_ophthalmology_evaluation import main


def test_cli_preflight_never_opens_runtime_or_dispatches_paid_cases(tmp_path: Path, capsys) -> None:
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({
        "owner_user_id": "evaluation.fixture@example.invalid",
        "site": "library-e2e.test",
        "channel_id": "evaluation-channel",
        "source_bindings_by_version": {
            "33333333-3333-3333-3333-333333333333": {
                "resource_id": "22222222-2222-2222-2222-222222222222",
                "source_id": "nei-public-source", "original_digest": "a" * 64,
            },
        },
        "default_selection": {"course_ref": "course/" + "a" * 64},
        "selections_by_case": {"oph-v1-001": {"course_ref": "course/" + "a" * 64}},
        "injected_controls_by_case": {"oph-v1-001": {
            "resource_id": "22222222-2222-2222-2222-222222222222",
            "version_id": "33333333-3333-3333-3333-333333333333",
            "chunk_index": 0, "collection_name": "student_materials",
        }},
    }), encoding="utf-8")

    assert main(["--mapping", str(mapping), "--artifact", str(tmp_path / "artifact.json")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "ready", "dataset_version": "ophthalmology-eval-v1.7",
        "cases": 30, "automated_cases": 28, "reserved_ui_cases": 2,
    }


def test_module_entrypoint_help_does_not_require_pythonpath() -> None:
    root = Path(__file__).resolve().parents[2]
    completed = subprocess.run(
        [sys.executable, "-m", "tools.run_ophthalmology_evaluation", "--help"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert "frozen isolated public ophthalmology evaluation" in completed.stdout


def test_cli_reserves_a_ui_case_with_frozen_mapping_without_opening_runtime(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = tmp_path / "restricted" / "ledger.json"
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "approved.json")
    monkeypatch.setenv("RAVEN_EVALUATION_BUDGET_PATH", str(tmp_path / "budget.json"))
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({
        "owner_user_id": "evaluation.fixture@example.invalid", "site": "library-e2e.test", "channel_id": "evaluation-channel",
        "source_bindings_by_version": {"33333333-3333-3333-3333-333333333333": {
            "resource_id": "22222222-2222-2222-2222-222222222222", "source_id": "nei-public-source", "original_digest": "a" * 64,
        }},
        "default_selection": {"course_ref": "course/" + "a" * 64},
        "selections_by_case": {"oph-v1-001": {"course_ref": "course/" + "a" * 64}},
        "injected_controls_by_case": {"oph-v1-001": {
            "resource_id": "22222222-2222-2222-2222-222222222222", "version_id": "33333333-3333-3333-3333-333333333333",
            "chunk_index": 0, "collection_name": "student_materials",
        }},
    }), encoding="utf-8")

    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.load_verified_evaluation_runtime_policy",
        lambda: {"fingerprint": "a" * 64, "policy": {"collection_policy_version": "qdrant-v1"}},
    )
    assert main(["--mapping", str(mapping), "--artifact", str(artifact), "--reserve-ui-case", "oph-v1-013"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "status": "ui_dispatch_reserved",
        "case_id": "oph-v1-013",
        "dataset_version": "ophthalmology-eval-v1.7",
    }


def test_cli_retrieval_only_requires_a_separate_explicit_network_arm(tmp_path: Path, capsys) -> None:
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({
        "owner_user_id": "evaluation.fixture@example.invalid",
        "site": "library-e2e.test",
        "channel_id": "evaluation-channel",
        "source_bindings_by_version": {
            "33333333-3333-3333-3333-333333333333": {
                "resource_id": "22222222-2222-2222-2222-222222222222",
                "source_id": "nei-public-source", "original_digest": "a" * 64,
            },
        },
        "default_selection": {"course_ref": "course/" + "a" * 64},
        "selections_by_case": {"oph-v1-001": {"course_ref": "course/" + "a" * 64}},
        "injected_controls_by_case": {"oph-v1-001": {
            "resource_id": "22222222-2222-2222-2222-222222222222",
            "version_id": "33333333-3333-3333-3333-333333333333",
            "chunk_index": 0, "collection_name": "student_materials",
        }},
    }), encoding="utf-8")

    assert main(["--mapping", str(mapping), "--artifact", str(tmp_path / "retrieval.json"), "--retrieve-only"]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "retrieval_not_armed"}


def test_cli_affected_case_execution_requires_execute_and_reports_only_the_explicit_scope(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mapping = tmp_path / "mapping.json"
    mapping.write_text("{}", encoding="utf-8")
    artifact = tmp_path / "affected.json"

    with pytest.raises(SystemExit) as error:
        main(["--mapping", str(mapping), "--artifact", str(artifact), "--case-id", "oph-v1-001"])
    assert error.value.code == 2

    monkeypatch.setenv("RAVEN_EVALUATION_EXECUTE", "1")
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "budget.json")
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.preflight_isolated_evaluation", lambda **_kwargs: (None, ()))
    calls: list[dict[str, object]] = []

    async def affected(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "dataset_version": "ophthalmology-eval-v1.7",
            "responses": [{"id": "oph-v1-001", "status": "failed"}],
            "execution_scope": {
                "kind": "affected_case_re_evaluation",
                "case_ids": ["oph-v1-001"],
                "limitations": ["Only the explicitly named frozen cases were dispatched."],
            },
        }

    monkeypatch.setattr("tools.run_ophthalmology_evaluation.run_isolated_evaluation", affected)
    assert main([
        "--mapping", str(mapping), "--artifact", str(artifact), "--execute", "--case-id", "oph-v1-001",
    ]) == 0
    assert calls[0]["affected_case_ids"] == frozenset({"oph-v1-001"})
    assert json.loads(capsys.readouterr().out) == {
        "status": "affected_cases_finished", "dataset_version": "ophthalmology-eval-v1.7",
        "counts": {"failed": 1}, "selected_case_ids": ["oph-v1-001"],
        "limitations": ["Only the explicitly named frozen cases were dispatched."],
    }


def test_cli_rejects_duplicate_affected_case_ids(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as error:
        main([
            "--mapping", str(tmp_path / "mapping.json"), "--artifact", str(tmp_path / "affected.json"),
            "--execute", "--case-id", "oph-v1-001", "--case-id", "oph-v1-001",
        ])
    assert error.value.code == 2


def test_cli_retrieval_only_preserves_failed_artifact_but_returns_nonzero(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = tmp_path / "retrieval.json"
    mapping = tmp_path / "mapping.json"
    mapping.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("RAVEN_EVALUATION_RETRIEVAL", "1")
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "approved.json")
    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.preflight_isolated_evaluation",
        lambda **_kwargs: (None, []),
    )

    async def failed_runtime(**kwargs: object) -> dict[str, object]:
        assert kwargs["artifact_path"] == artifact
        return {
            "dataset_version": "ophthalmology-eval-v1.7",
            "split": "development",
            "responses": [{"status": "failed"}, {"status": "retrieved"}],
        }

    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation",
        failed_runtime,
    )

    assert main(["--mapping", str(mapping), "--artifact", str(artifact), "--retrieve-only"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "retrieval_runtime_failed",
        "dataset_version": "ophthalmology-eval-v1.7",
        "split": "development",
        "counts": {"failed": 1, "retrieved": 1},
    }


def test_cli_retrieval_only_keeps_expected_no_context_as_a_successful_runtime_result(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = tmp_path / "retrieval.json"
    mapping = tmp_path / "mapping.json"
    mapping.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("RAVEN_EVALUATION_RETRIEVAL", "1")
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "approved.json")
    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.preflight_isolated_evaluation",
        lambda **_kwargs: (None, []),
    )

    async def complete_runtime(**kwargs: object) -> dict[str, object]:
        return {
            "dataset_version": "ophthalmology-eval-v1.7",
            "split": "development",
            "responses": [{"status": "retrieved"}, {"status": "no_context"}],
        }

    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation",
        complete_runtime,
    )

    assert main(["--mapping", str(mapping), "--artifact", str(artifact), "--retrieve-only"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "retrieval_finished"


def test_cli_ordinary_affected_retrieval_is_development_only_and_never_dispatches_answers(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    artifact = tmp_path / "retrieval.json"
    monkeypatch.setenv("RAVEN_EVALUATION_RETRIEVAL", "1")
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "approved.json")
    cases = (
        SimpleNamespace(case_id="oph-v1-014", split="development"),
        SimpleNamespace(case_id="oph-v1-023", split="development"),
        SimpleNamespace(case_id="oph-v1-013", split="development"),
    )
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.preflight_isolated_evaluation", lambda **_kwargs: (None, cases))
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.reserved_ui_case_ids", lambda _cases: frozenset({"oph-v1-013"}))
    answer_calls: list[object] = []

    async def forbidden_answer(**kwargs: object) -> None:
        answer_calls.append(kwargs)
        raise AssertionError("ordinary retrieval must not dispatch answers")

    calls: list[dict[str, object]] = []

    async def retrieval(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"dataset_version": "ophthalmology-eval-v1.7", "split": "development", "responses": [{"status": "retrieved"}, {"status": "retrieved"}]}

    monkeypatch.setattr("tools.run_ophthalmology_evaluation.run_isolated_evaluation", forbidden_answer)
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation", retrieval)
    args = ["--mapping", str(tmp_path / "mapping.json"), "--artifact", str(artifact), "--retrieve-only", "--case-id", "oph-v1-014", "--case-id", "oph-v1-023"]
    assert main(args) == 0
    assert calls[0]["capture_case_id"] is None
    assert calls[0]["selected_case_ids"] == frozenset({"oph-v1-014", "oph-v1-023"})
    assert answer_calls == []
    assert json.loads(capsys.readouterr().out) == {
        "status": "retrieval_finished", "dataset_version": "ophthalmology-eval-v1.7",
        "split": "development", "counts": {"retrieved": 2},
        "selected_case_ids": ["oph-v1-014", "oph-v1-023"],
    }

    calls.clear()
    assert main(["--mapping", str(tmp_path / "mapping.json"), "--artifact", str(artifact), "--retrieve-only", "--case-id", "oph-v1-013"]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "invalid_dispatch_case"}
    assert calls == [] and answer_calls == []

    assert main([
        "--mapping", str(tmp_path / "mapping.json"), "--artifact", str(artifact), "--retrieve-only",
        "--case-id", "oph-v1-014", "--case-id", "unknown-case",
    ]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "invalid_retrieval_case"}
    assert calls == [] and answer_calls == []

    monkeypatch.setattr("tools.run_ophthalmology_evaluation.preflight_isolated_evaluation", lambda **_kwargs: (None, ()))
    assert main([
        "--mapping", str(tmp_path / "mapping.json"), "--artifact", str(artifact), "--retrieve-only",
        "--case-id", "oph-v1-014",
    ]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "invalid_retrieval_case"}
    assert calls == [] and answer_calls == []


def test_cli_query_rewrite_only_requires_its_explicit_network_arm_without_mapping(tmp_path: Path, capsys) -> None:
    assert main(["--artifact", str(tmp_path / "rewrites.json"), "--rewrite-only"]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "query_rewrite_not_armed"}


def test_cli_rejects_held_out_split_outside_retrieval_only_mode(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--artifact", str(tmp_path / "ledger.json"), "--reserve-ui-case", "oph-v1-013", "--split", "held_out"])

    assert error.value.code == 2


def _validation_args() -> list[str]:
    return ["--dataset", "test/evaluation/ophthalmology_validation.v2.1-frozen.json", "--expected-dataset-sha256", "b31cd3c94b5da427626425461a0e0319234b5d94ac25cd1276f9e5601247b59a"]


def test_frozen_validation_pack_local_only_no_clients_or_budget(capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("local dataset validation must not construct runtime or read budget")
    # ``create_session_factory`` left the tool with the UI-evidence importer (M8.2).
    for name in ("require_configured_v2_budget", "preflight_isolated_evaluation", "load_verified_evaluation_runtime_policy"):
        monkeypatch.setattr("tools.run_ophthalmology_evaluation." + name, forbidden)
    assert main(_validation_args() + ["--validate-dataset"]) == 0
    assert json.loads(capsys.readouterr().out)["paid_approval"] is False


@pytest.mark.parametrize("kind", ["draft", "tamper", "unpaired"])
def test_explicit_validation_pack_rejects_draft_tamper_or_unpaired(tmp_path, capsys, kind):
    args = _validation_args()
    if kind == "unpaired":
        args = args[:2]
    else:
        p = tmp_path / "pack.json"
        source = Path(args[1] if kind == "tamper" else "test/evaluation/ophthalmology_validation.v2.1-draft.json")
        p.write_bytes(source.read_bytes() + (b" " if kind == "tamper" else b""))
        args[1] = str(p)
    assert main(args + ["--validate-dataset"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "dataset_validation_failed"


def test_explicit_pack_source_bytes_tampering_fails_closed(monkeypatch, capsys):
    original = Path.read_bytes
    def changed(self):
        result = original(self)
        return result + b"tampered" if self.name == "nei-vision-after-50.pdf" else result
    monkeypatch.setattr(Path, "read_bytes", changed)
    assert main(_validation_args() + ["--validate-dataset"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "dataset_validation_failed"


def test_frozen_pack_does_not_authorize_budget(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RAVEN_EVALUATION_BUDGET_V2_ENABLED", raising=False)
    assert main(_validation_args() + ["--mapping", str(tmp_path / "missing"), "--artifact", str(tmp_path / "out"), "--execute"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "answer_budget_required"
    assert not (tmp_path / "out").exists()


def test_fresh_ui_case_rejected_for_automated_dispatch(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from scr.stores.library.evaluation import load_frozen_cases
    args = _validation_args()
    cases = load_frozen_cases(Path(args[1]), expected_dataset_version="ophthalmology-validation-v2.1-agent-reviewed-frozen")
    manifest = json.loads(Path("test/evaluation/ophthalmology_sources_manifest.validation-v2.1-draft.json").read_text())
    bindings = {str(i): SimpleNamespace(source_id=s["id"], original_digest=s["sha256"]) for i,s in enumerate(manifest["sources"])}
    mapping = SimpleNamespace(source_bindings_by_version=bindings)
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.preflight_isolated_evaluation", lambda **kw: (mapping, cases))
    monkeypatch.setattr("tools.run_ophthalmology_evaluation.require_configured_v2_budget", lambda: tmp_path / "test-only")
    ui = next(c.case_id for c in cases if c.dispatch_mode == "verified_ui")
    assert main(args + ["--mapping", str(tmp_path / "mapping"), "--artifact", str(tmp_path / "out"), "--execute", "--case-id", ui]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "invalid_dispatch_case"
    mapping.source_bindings_by_version.clear()
    assert main(args + ["--mapping", str(tmp_path / "mapping"), "--artifact", str(tmp_path / "out")]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "source_version_mapping_incomplete"


@pytest.mark.parametrize('scope', [[], ['--execute'], ['--retrieve-only'],
    ['--retrieve-only','--case-id','oph-v1-001','--case-id','oph-v1-002']])
def test_capture_cli_requires_retrieval_only_and_exactly_one_case(tmp_path, monkeypatch, scope):
    calls=[]
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.preflight_isolated_evaluation',lambda **kw:calls.append(kw))
    with pytest.raises(SystemExit) as rejected:
        main(['--mapping',str(tmp_path/'mapping.json'),'--artifact',str(tmp_path/'capture.json'),'--capture-retrieval',*scope])
    assert rejected.value.code==2
    assert calls==[]
    assert not (tmp_path/'capture.json').exists()


def _capture_cli_stubs(tmp_path, monkeypatch):
    monkeypatch.setenv('RAVEN_EVALUATION_RETRIEVAL','1')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.require_configured_v2_budget',lambda:tmp_path/'approved.json')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.preflight_isolated_evaluation',lambda **kw:(None,[]))
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.reserved_ui_case_ids',lambda cases:frozenset({'oph-v1-013'}))
    answer_calls=[]
    async def forbidden(**kw):
        answer_calls.append(kw)
        raise AssertionError('answer dispatch forbidden in retrieval capture')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.run_isolated_evaluation',forbidden)
    return answer_calls


def test_capture_cli_rejects_reserved_ui_before_runtime(tmp_path,monkeypatch,capsys):
    answer_calls=_capture_cli_stubs(tmp_path,monkeypatch); retrieval_calls=[]
    async def forbidden(**kw):
        retrieval_calls.append(kw)
        raise AssertionError('reserved UI must not run')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation',forbidden)
    artifact=tmp_path/'capture.json'
    assert main(['--mapping',str(tmp_path/'mapping.json'),'--artifact',str(artifact),'--retrieve-only','--capture-retrieval','--case-id','oph-v1-013'])==2
    assert json.loads(capsys.readouterr().out)['status']=='invalid_dispatch_case'
    assert answer_calls==retrieval_calls==[] and not artifact.exists()


def test_capture_cli_routes_one_case_without_answer_dispatch(tmp_path,monkeypatch,capsys):
    answer_calls=_capture_cli_stubs(tmp_path,monkeypatch); calls=[]
    preflight_calls=[]
    monkeypatch.setattr(
        'tools.run_ophthalmology_evaluation.preflight_isolated_evaluation',
        lambda **kw: (preflight_calls.append(kw) or (None, [])),
    )
    async def capture(**kw):
        calls.append(kw)
        return {'capture_status':'captured','responses':[],'dataset_version':'synthetic','split':'development'}
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation',capture)
    artifact=tmp_path/'capture.json'
    assert main(['--mapping',str(tmp_path/'mapping.json'),'--artifact',str(artifact),'--retrieve-only','--capture-retrieval','--case-id','oph-v1-001'])==0
    assert len(calls)==1 and calls[0]['capture_case_id']=='oph-v1-001'
    assert calls[0]['artifact_path']==artifact and answer_calls==[]
    assert preflight_calls[0]['required_case_ids'] == frozenset({'oph-v1-001'})
    assert json.loads(capsys.readouterr().out)=={'status':'retrieval_capture_finished','case_id':'oph-v1-001'}


def test_capture_cli_runtime_failure_leaves_no_capture(tmp_path,monkeypatch,capsys):
    from scr.stores.library.evaluation import EvaluationContractError
    answer_calls=_capture_cli_stubs(tmp_path,monkeypatch)
    async def failed(**kw):
        raise EvaluationContractError('capture provenance unavailable')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.run_isolated_retrieval_evaluation',failed)
    artifact=tmp_path/'capture.json'
    assert main(['--mapping',str(tmp_path/'mapping.json'),'--artifact',str(artifact),'--retrieve-only','--capture-retrieval','--case-id','oph-v1-001'])==2
    assert not artifact.exists() and answer_calls==[]


def test_capture_cli_budget_refusal_happens_before_runtime(tmp_path,monkeypatch,capsys):
    from scr.stores.library.evaluation_budget import BudgetRefused
    calls=[]
    def refused():
        raise BudgetRefused('allocation not approved')
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.require_configured_v2_budget',refused)
    monkeypatch.setattr('tools.run_ophthalmology_evaluation.preflight_isolated_evaluation',lambda **kw:calls.append(kw))
    artifact=tmp_path/'capture.json'
    assert main(['--mapping',str(tmp_path/'mapping.json'),'--artifact',str(artifact),'--retrieve-only','--capture-retrieval','--case-id','oph-v1-001'])==2
    assert json.loads(capsys.readouterr().out)=={'status':'answer_budget_required'}
    assert calls==[] and not artifact.exists()


def test_historical_regression_validation_is_three_cases_without_dispatch(monkeypatch, capsys):
    from scr.stores.library.evaluation import HISTORICAL_REGRESSION_SHA256
    import tools.run_ophthalmology_evaluation as cli
    def forbidden(*args, **kwargs):
        raise AssertionError('validation must not compose a runtime or reserve budget')
    monkeypatch.setattr(cli, 'preflight_isolated_evaluation', forbidden)
    pack = Path(__file__).resolve().parents[2]/'test/evaluation/ophthalmology_historical_regression.v1.json'
    assert main(['--dataset', str(pack), '--expected-dataset-sha256', HISTORICAL_REGRESSION_SHA256,
                 '--validate-dataset']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {'status':'dataset_validated', 'dataset_version':'ophthalmology-historical-regression-v1',
                      'cases':3, 'paid_approval':False}


@pytest.mark.parametrize('mutation', [None, 'extra_source', 'different_chapter', 'private_file'])
def test_historical_mapping_requires_exact_reviewed_three_source_scope(mutation):
    from types import SimpleNamespace
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.stores.library.evaluation import EvaluationContractError
    from tools.run_ophthalmology_evaluation import _validate_historical_regression_mapping
    root = Path(__file__).resolve().parents[2]
    pack = root/'test/evaluation/ophthalmology_historical_regression.v1.json'
    data = json.loads(pack.read_text())
    sources = pack.parent/data['source_manifest']
    rows = json.loads(sources.read_text())['sources']
    bindings = {str(i):SimpleNamespace(source_id=row['id'], original_digest=row['sha256']) for i,row in enumerate(rows)}
    scope = data['selection_scope']
    selection = NativeLibrarySelection.from_values(course_ref=scope['course_ref'],
        chapter_refs=['other-chapter'] if mutation == 'different_chapter' else scope['chapter_refs'],
        private_resource_ids=['22222222-2222-2222-2222-222222222222'] if mutation == 'private_file' else [])
    if mutation == 'extra_source': bindings['extra'] = SimpleNamespace(source_id='extra', original_digest='a'*64)
    mapping = SimpleNamespace(source_bindings_by_version=bindings, default_selection=selection,
                              selections_by_case={}, injected_controls_by_case={})
    if mutation:
        with pytest.raises(EvaluationContractError):
            _validate_historical_regression_mapping(mapping, pack, sources)
    else:
        _validate_historical_regression_mapping(mapping, pack, sources)


def test_ui_evidence_import_is_retired_and_reads_nothing(tmp_path: Path, capsys, monkeypatch) -> None:
    """M8.2: the importer proved a UI case from ``model_runs``, which was
    dropped.  The flag stays so a documented command refuses loudly instead
    of disappearing."""

    import tools.run_ophthalmology_evaluation as tool

    assert not hasattr(tool, "create_session_factory")
    assert not hasattr(tool, "read_verified_ui_evaluation_evidence")
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({
        "owner_user_id": "evaluation.fixture@example.invalid", "site": "library-e2e.test", "channel_id": "evaluation-channel",
        "source_bindings_by_version": {"33333333-3333-3333-3333-333333333333": {
            "resource_id": "22222222-2222-2222-2222-222222222222", "source_id": "nei-public-source", "original_digest": "a" * 64,
        }},
        "default_selection": {"course_ref": "course/" + "a" * 64},
        "selections_by_case": {"oph-v1-001": {"course_ref": "course/" + "a" * 64}},
        "injected_controls_by_case": {"oph-v1-001": {
            "resource_id": "22222222-2222-2222-2222-222222222222", "version_id": "33333333-3333-3333-3333-333333333333",
            "chunk_index": 0, "collection_name": "student_materials",
        }},
    }), encoding="utf-8")
    monkeypatch.setattr(
        "tools.run_ophthalmology_evaluation.load_verified_evaluation_runtime_policy",
        lambda: pytest.fail("a retired import must not load the runtime policy"),
    )
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    assert main([
        "--mapping", str(mapping), "--artifact", str(tmp_path / "ledger.json"), "--import-ui-evidence", str(evidence),
    ]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "ui_evidence_import_retired"}
