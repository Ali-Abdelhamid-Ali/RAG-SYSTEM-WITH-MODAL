"""The explicit verifier namespace never joins the offline evaluator closure."""
from pathlib import Path

from test.tools.answer_evaluation.test___main__ import _loaded_tools_modules, SCORING_MODULES


def test_offline_scoring_and_cli_do_not_import_verification(monkeypatch):
    for modules in (SCORING_MODULES, ("tools.answer_evaluation.__main__",)):
        loaded = _loaded_tools_modules(monkeypatch, *modules)
        assert not any(name.startswith("tools.langsmith_verification") for name in loaded)


def test_verification_namespace_itself_has_no_automatic_imports(monkeypatch):
    assert _loaded_tools_modules(monkeypatch, "tools.langsmith_verification") == {
        "tools.langsmith_verification"
    }
    # Parent depth remains unchanged after the namespace-only move.
    from tools.langsmith_verification import langsmith_live
    assert Path(langsmith_live.__file__).resolve().parents[2].joinpath("tools").is_dir()
