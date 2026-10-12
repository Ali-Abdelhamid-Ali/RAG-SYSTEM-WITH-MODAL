"""Every process must decide ``RAVEN_NATIVE_PERSISTENCE_ENABLED`` identically.

History: the chat service and the dispatcher used to carry two copies of a
stage-toggle parser that disagreed on exactly ``on``/``off``, so one process
could install the native lifecycle while the other refused to start on the
same environment.  That was fixed by sharing one parser.

The legacy (non-native) persistence mode has since been retired.  The variable
can now only *confirm* native mode, and one function decides it:
``scr.integrations.raven_persistence.require_native_persistence_mode``.  The
API composition (``initialize_raven_chat_service``), the standalone chat app
and both dispatcher entry points call that one object, and its accepted
spellings are pinned to the irreversible migration gate that already reads the
same variable -- so a value that let the schema reach the head can never be
refused by a process that serves it, and an explicit ``false`` is refused
everywhere instead of silently starting native mode.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

import scr.integrations.raven_chat_app as chat_app
import scr.integrations.raven_chat_service as chat
import scr.integrations.raven_job_service as jobs
import scr.integrations.raven_persistence as persistence

ROOT = Path(__file__).resolve().parents[3]
RETIREMENT_REVISION = ROOT / "alembic" / "versions" / "20261002_retire_legacy_chat_projection.py"
FLAG = "RAVEN_NATIVE_PERSISTENCE_ENABLED"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag coercion is pure; it must never reach a gateway or a model."""

    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("HTTP must not run"))
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **k: pytest.fail("HTTP must not run"))


@pytest.fixture(autouse=True)
def _no_process_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dispatcher entry points set a process-wide logging identity first.

    That is correct for a worker process and wrong for a test interpreter, so
    both observability setters are neutralised here; the entry points import
    them from ``scr.observability`` at call time, so patching it is enough.
    """

    import scr.observability as observability

    monkeypatch.setattr(observability, "configure_observability_identity", lambda **_fields: None)
    monkeypatch.setattr(observability, "configure_safe_namespace_logging", lambda *_names: None)


# Every accepted spelling, every spelling that has plausibly been typed into a
# compose file, and the whitespace/case variants the check normalises away.
_INPUTS = (
    "true", "false", "1", "0", "yes", "no", "on", "off",
    "TRUE", "False", "On", "OFF", "  on  ", "\toff\n", " true ",
    "", "   ", "maybe", "2", "-1", "enabled", "disabled", "null", "None",
    "truthy", "offf", "ony", "y", "n", "t", "f",
)
_FALSE_SPELLINGS = frozenset({"0", "false", "no", "off"})


def _migration_gate_truthy_set() -> frozenset[str]:
    """The set literal the applied migration compares this variable against.

    Parsed from the revision's source rather than copied, so the pin cannot
    drift from the text that actually ships.  The revision is applied history
    and is read, never imported or executed.
    """

    tree = ast.parse(RETIREMENT_REVISION.read_text(encoding="utf-8"))
    found: list[frozenset[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not isinstance(node.ops[0], ast.NotIn):
            continue
        if FLAG not in ast.unparse(node.left):
            continue
        comparator = node.comparators[0]
        assert isinstance(comparator, ast.Set)
        found.append(frozenset(ast.literal_eval(element) for element in comparator.elts))
    assert len(found) == 1, "the retirement revision must gate exactly once on the native flag"
    return found[0]


def test_the_runtime_accepts_exactly_the_spellings_the_migration_gate_accepts() -> None:
    assert persistence._NATIVE_PERSISTENCE_TRUE_VALUES == _migration_gate_truthy_set()


def test_the_chat_service_uses_the_one_shared_check() -> None:
    """Delegation, not a hand-copied twin, is what keeps processes from drifting."""

    # The composition (``initialize_raven_chat_service`` and
    # ``create_raven_chat_app``) moved to the composition root on 2026-10-06;
    # the check it calls is still the one shared object.
    assert chat_app.require_native_persistence_mode is persistence.require_native_persistence_mode
    # The chat service no longer parses this variable at all.
    assert not hasattr(chat, "_environment_bool")
    assert not hasattr(chat_app, "_environment_bool")


def _outcome(call) -> object:
    try:
        call()
    except persistence.LegacyPersistenceModeRetired as error:
        return ("refused", str(error))
    return "native"


@pytest.mark.parametrize("raw", _INPUTS)
def test_no_input_is_decided_differently_by_the_api_and_the_dispatcher(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(FLAG, raw)
    # With no chat site the API composition returns before building anything,
    # but only after the mode check -- which is the point of checking first.
    monkeypatch.delenv("RAVEN_CHAT_SITE", raising=False)

    async def native_runner(**_trace_ports) -> None:  # M8.1: the entry point forwards the trace ports
        return None

    monkeypatch.setattr(jobs, "run_native_dispatcher_from_environment", native_runner)

    api = _outcome(lambda: chat_app.initialize_raven_chat_service(FastAPI()))
    dispatcher = _outcome(lambda: asyncio.run(jobs.run_dispatcher_from_environment()))

    assert api == dispatcher
    normalized = raw.strip().lower()
    if normalized in persistence._NATIVE_PERSISTENCE_TRUE_VALUES:
        assert api == "native"
    elif normalized in _FALSE_SPELLINGS:
        assert api == ("refused", _RETIRED_MESSAGE)
    else:
        assert api == ("refused", _UNRECOGNISED_MESSAGE)


# The two refusals are fixed strings: they name the variable and can never
# echo the configured value, whatever it is.
_RETIRED_MESSAGE = (
    f"{FLAG} selects the legacy (non-native) persistence mode, which was "
    "retired: it cannot serve any Alembic revision. Set it to true or remove it."
)
_UNRECOGNISED_MESSAGE = f"{FLAG} must be true or unset"


def test_an_unset_flag_is_native_at_every_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.delenv("RAVEN_CHAT_SITE", raising=False)
    persistence.require_native_persistence_mode()
    assert chat_app.initialize_raven_chat_service(FastAPI()) is None


@pytest.mark.parametrize("raw", sorted(_FALSE_SPELLINGS))
def test_an_explicit_false_refuses_the_standalone_app_before_it_builds_anything(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """``create_raven_chat_app`` must refuse before reading any other setting."""

    monkeypatch.setenv(FLAG, raw)

    def settings_must_not_be_read(*_args, **_kwargs):
        pytest.fail("the mode check must run before any other configuration is read")

    monkeypatch.setattr(chat.RavenChatServiceSettings, "from_environment", classmethod(settings_must_not_be_read))
    with pytest.raises(persistence.LegacyPersistenceModeRetired, match="retired"):
        chat_app.create_raven_chat_app()


def test_the_native_dispatcher_entry_point_refuses_a_false_flag_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The native entry point is also launched directly; it checks too."""

    monkeypatch.setenv(FLAG, "false")
    with pytest.raises(persistence.LegacyPersistenceModeRetired):
        asyncio.run(jobs.run_native_dispatcher_from_environment())


def test_the_strict_seam_still_refuses_what_the_tolerant_parser_allows() -> None:
    """The split is deliberate: correctness gates must not become tolerant."""

    from scr.shared.env_flags import strict_boolean

    for raw in ("on", "off", "1", "0", "yes", "no"):
        with pytest.raises(RuntimeError):
            strict_boolean("RAG_PARITY_TEST_FLAG", raw)
