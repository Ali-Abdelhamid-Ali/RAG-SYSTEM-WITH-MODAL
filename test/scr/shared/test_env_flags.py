"""The four hybrid gates and the two library-mount gates must not diverge.

Before this seam existed, ``RAVEN_LIBRARY_HYBRID_ENABLED=on`` enabled hybrid
retrieval in the job service (tolerant ``_environment_bool``) while crashing
the API process and the ingestion worker (strict parsers).  These tests assert
the split-brain cannot come back: every site accepts exactly the same input and
fails identically on everything else.
"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from scr.shared.env_flags import (
    FALSE_VALUES,
    LIBRARY_MANUAL_UPLOAD_VARIABLE,
    TRUE_VALUES,
    library_hybrid_enabled_from_environment,
    library_manual_upload_enabled_from_environment,
    library_runtime_enabled_from_environment,
    strict_boolean,
    strict_environment_boolean,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOT = PROJECT_ROOT / "scr"
SEAM_PATH = "scr/shared/env_flags.py"

HYBRID_VARIABLE = "RAVEN_LIBRARY_HYBRID_ENABLED"
LIBRARY_VARIABLE = "RAG_LIBRARY_ENABLED"
MANUAL_UPLOAD_VARIABLE = "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"

#: Everything a tolerant parser used to accept and this seam now refuses.
REJECTED_SPELLINGS = ("1", "0", "yes", "no", "on", "off", "True ish", "maybe", "2", "null")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag coercion is pure; it must never reach a gateway or a model."""

    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("HTTP must not run"))
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **k: pytest.fail("HTTP must not run"))


def _hybrid_decision_sites():
    """Return every process-level reader of the hybrid gate, by name."""

    import scr.integrations.raven_job_service as jobs
    import scr.main as main
    import scr.stores.library.worker as worker

    return {
        "api (scr/main.py)": main._library_hybrid_enabled,
        "worker (scr/stores/library/worker.py)": worker.library_hybrid_enabled_from_environment,
        # Both job-service composition paths read the one imported symbol.
        "job service (scr/integrations/raven_job_service.py)": jobs.library_hybrid_enabled_from_environment,
        "shared seam": library_hybrid_enabled_from_environment,
    }


def test_the_accepted_value_set_is_only_true_and_false() -> None:
    assert TRUE_VALUES == frozenset({"true"})
    assert FALSE_VALUES == frozenset({"false"})
    assert strict_boolean("FLAG", None) is False
    assert strict_boolean("FLAG", None, default=True) is True
    assert strict_boolean("FLAG", "   ", default=True) is True
    assert strict_boolean("FLAG", " TrUe \n") is True
    assert strict_boolean("FLAG", "FALSE", default=True) is False
    for rejected in REJECTED_SPELLINGS:
        with pytest.raises(RuntimeError, match="FLAG must be true or false"):
            strict_boolean("FLAG", rejected)


def test_environment_reader_defaults_without_consulting_a_truthy_alias(monkeypatch) -> None:
    monkeypatch.delenv("RAG_TEST_FLAG", raising=False)
    assert strict_environment_boolean("RAG_TEST_FLAG") is False
    assert strict_environment_boolean("RAG_TEST_FLAG", default=True) is True
    monkeypatch.setenv("RAG_TEST_FLAG", "on")
    with pytest.raises(RuntimeError, match="RAG_TEST_FLAG must be true or false"):
        strict_environment_boolean("RAG_TEST_FLAG")


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("TRUE", True), (" true ", True), ("false", False), ("False", False)])
def test_every_hybrid_site_reaches_the_same_decision_for_the_same_value(monkeypatch, value, expected) -> None:
    monkeypatch.setenv(HYBRID_VARIABLE, value)
    decisions = {name: read() for name, read in _hybrid_decision_sites().items()}
    assert set(decisions.values()) == {expected}, decisions


def test_every_hybrid_site_defaults_to_dense_when_the_flag_is_absent(monkeypatch) -> None:
    monkeypatch.delenv(HYBRID_VARIABLE, raising=False)
    decisions = {name: read() for name, read in _hybrid_decision_sites().items()}
    assert set(decisions.values()) == {False}, decisions


@pytest.mark.parametrize("value", REJECTED_SPELLINGS)
def test_a_rejected_hybrid_value_fails_identically_in_every_site(monkeypatch, value) -> None:
    """Same exception type, same message, in every process — never a split."""

    monkeypatch.setenv(HYBRID_VARIABLE, value)
    failures = {}
    for name, read in _hybrid_decision_sites().items():
        with pytest.raises(RuntimeError) as raised:
            read()
        failures[name] = (type(raised.value), str(raised.value))
    assert set(failures.values()) == {(RuntimeError, f"{HYBRID_VARIABLE} must be true or false")}, failures


def test_both_library_mount_sites_share_the_one_gate(monkeypatch) -> None:
    import scr.integrations.library_access as library_access
    import scr.integrations.raven_job_service as jobs

    assert (
        library_access.library_runtime_enabled_from_environment
        is jobs.library_runtime_enabled_from_environment
        is library_runtime_enabled_from_environment
    )
    monkeypatch.delenv(LIBRARY_VARIABLE, raising=False)
    assert library_runtime_enabled_from_environment() is False
    monkeypatch.setenv(LIBRARY_VARIABLE, "true")
    assert library_runtime_enabled_from_environment() is True
    monkeypatch.setenv(LIBRARY_VARIABLE, "0")
    with pytest.raises(RuntimeError, match=f"{LIBRARY_VARIABLE} must be true or false"):
        library_runtime_enabled_from_environment()


def _modules_naming(variable: str) -> set[str]:
    found = set()
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        relative = path.relative_to(PROJECT_ROOT).as_posix()
        if "/build/" in f"/{relative}" or ".egg-info/" in relative:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == variable:
                found.add(relative)
    return found


@pytest.mark.parametrize("variable", [HYBRID_VARIABLE, LIBRARY_VARIABLE, MANUAL_UPLOAD_VARIABLE])
def test_only_the_shared_seam_names_these_variables(variable) -> None:
    """One literal, one parser: a second reader cannot drift undetected."""

    assert _modules_naming(variable) == {SEAM_PATH}


def test_integer_coercion_is_not_duplicated_in_the_seam() -> None:
    """``scr.helper._integer`` stays the canonical integer coercion."""

    import scr.shared.env_flags as env_flags

    assert not any(name.endswith("integer") for name in vars(env_flags))


def test_the_manual_upload_switch_defaults_open_and_parses_strictly(monkeypatch) -> None:
    """M13 (2026-10-13): unset keeps the old behaviour; production sets ``false``."""

    assert LIBRARY_MANUAL_UPLOAD_VARIABLE == MANUAL_UPLOAD_VARIABLE
    monkeypatch.delenv(MANUAL_UPLOAD_VARIABLE, raising=False)
    assert library_manual_upload_enabled_from_environment() is True
    monkeypatch.setenv(MANUAL_UPLOAD_VARIABLE, "  ")
    assert library_manual_upload_enabled_from_environment() is True
    monkeypatch.setenv(MANUAL_UPLOAD_VARIABLE, "FALSE")
    assert library_manual_upload_enabled_from_environment() is False
    monkeypatch.setenv(MANUAL_UPLOAD_VARIABLE, "true")
    assert library_manual_upload_enabled_from_environment() is True
    for value in REJECTED_SPELLINGS:
        monkeypatch.setenv(MANUAL_UPLOAD_VARIABLE, value)
        with pytest.raises(RuntimeError, match=f"^{MANUAL_UPLOAD_VARIABLE} must be true or false$"):
            library_manual_upload_enabled_from_environment()
