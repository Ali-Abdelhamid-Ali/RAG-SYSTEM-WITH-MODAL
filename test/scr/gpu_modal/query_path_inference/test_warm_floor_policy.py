"""The warm-floor cost gate, and the one-replica invariant it must not weaken.

``min_containers=1`` on ``rag-query-path-inference`` bills a warm L4
continuously while the app is deployed, with zero application calls.  These
tests pin both halves of the resulting policy:

* a non-serving phase can deploy at ``min=0``, but only by saying so
  explicitly through ``RAG_QUERY_ALLOW_SCALE_TO_ZERO``;
* the protection the original ``(1, 1, 0)`` pin provided -- never more than one
  replica, never a buffer replica, and never a silently-lowered floor -- is
  still enforced, including when the cost gate is on.

Nothing here touches Modal.  These are pure configuration assertions.
"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from scr.gpu_modal.query_path_inference.config import (
    QUERY_PARAMETER_DOCS,
    STRICT_FALSE_VALUES,
    STRICT_TRUE_VALUES,
    QueryPathSettings,
)
from scr.gpu_modal.query_path_inference.deployment import (
    diagnostic_options,
    server_options,
    settings_environment,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
ENV_FLAGS_MODULE = REPOSITORY_ROOT / "scr" / "shared" / "env_flags.py"


@pytest.fixture(autouse=True)
def _no_outbound_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cost policy must be provable without a single paid call."""
    monkeypatch.setattr(
        httpx.Client, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
    )
    monkeypatch.setattr(
        httpx.AsyncClient, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
    )


def _scale_to_zero(**values: object) -> QueryPathSettings:
    return QueryPathSettings(allow_scale_to_zero=True, min_containers=0, **values)


# --- the configuration the gate makes possible --------------------------------


def test_serving_default_still_reserves_the_warm_floor_and_declares_its_cost() -> None:
    """The deliberate serving choice is unchanged: nothing was silently flipped."""
    settings = QueryPathSettings()

    assert settings.allow_scale_to_zero is False
    assert settings.min_containers == 1

    options = server_options(settings)
    assert (
        options["min_containers"],
        options["max_containers"],
        options["buffer_containers"],
    ) == (1, 1, 0)


def test_explicit_gate_permits_a_scale_to_zero_non_serving_deployment() -> None:
    """The whole point: a repair/testing phase can deploy without a warm GPU."""
    options = server_options(_scale_to_zero())

    assert options["min_containers"] == 0
    # The ceiling invariant is untouched by the cost opt-out.
    assert options["max_containers"] == 1
    assert options["buffer_containers"] == 0
    # Everything that makes the replica correct survives the opt-out.
    assert options["gpu"] == "L4"
    assert options["unauthenticated"] is False
    assert options["startup_timeout"] == 900


def test_scale_to_zero_round_trips_through_the_declared_query_environment() -> None:
    """The gate reaches the container as a declared RAG_QUERY_* value only."""
    expected = _scale_to_zero()
    environment = settings_environment(expected)

    assert environment["RAG_QUERY_ALLOW_SCALE_TO_ZERO"] == "true"
    assert environment["RAG_QUERY_MIN_CONTAINERS"] == "0"
    assert QueryPathSettings.from_env(environment) == expected
    assert server_options(QueryPathSettings.from_env(environment))["min_containers"] == 0


def test_unset_override_keeps_the_declared_warm_floor_default() -> None:
    """No compose/env/deploy artefact sets RAG_QUERY_*, so the default is what runs."""
    settings = QueryPathSettings.from_env({})

    assert settings.allow_scale_to_zero is False
    assert settings.min_containers == 1


# --- the protection the pin provided, still enforced ---------------------------


@pytest.mark.parametrize("buffer", [1, 2])
def test_a_buffer_replica_is_refused_even_with_the_cost_gate_enabled(buffer: int) -> None:
    """A buffer replica would bill on every question; extra containers come from the backlog only."""
    settings = QueryPathSettings(
        allow_scale_to_zero=True, min_containers=0, max_containers=2, buffer_containers=buffer
    )
    with pytest.raises(ValueError, match="approved serving pool requires buffer=0"):
        server_options(settings)


@pytest.mark.parametrize("maximum", [1, 2, 4])
def test_several_containers_up_to_the_ceiling_are_allowed(maximum: int) -> None:
    """Plan 2026-11-10: the 3500 burst needs several GPUs; the floor stays 0."""
    settings = QueryPathSettings(allow_scale_to_zero=True, min_containers=0, max_containers=maximum)
    options = server_options(settings)
    assert options["max_containers"] == maximum and options["min_containers"] == 0


def test_max_containers_above_the_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match="max_containers_ceiling"):
        QueryPathSettings(allow_scale_to_zero=True, min_containers=0, max_containers=5)


def test_lowered_floor_without_the_gate_is_still_refused() -> None:
    """The floor cannot be dropped silently -- exactly what the old pin caught."""
    with pytest.raises(ValueError, match="allow_scale_to_zero is explicitly enabled"):
        server_options(QueryPathSettings(min_containers=0))


def test_enabled_gate_with_an_unreleased_floor_is_refused() -> None:
    """A half-applied opt-out would bill a warm GPU while looking switched off."""
    with pytest.raises(ValueError, match="requires min=0 when allow_scale_to_zero is enabled"):
        server_options(QueryPathSettings(allow_scale_to_zero=True, min_containers=1))


def test_cost_gate_rejects_every_non_canonical_spelling() -> None:
    """A typo in the flag that decides continuous billing must be loud."""
    for raw in ("1", "0", "yes", "no", "on", "off", "", "   ", "ture", "flase", "none"):
        with pytest.raises(ValidationError, match="exactly 'true' or 'false'"):
            QueryPathSettings.from_env({"RAG_QUERY_ALLOW_SCALE_TO_ZERO": raw})


def test_canonical_spellings_are_accepted_case_and_space_insensitively() -> None:
    assert QueryPathSettings.from_env(
        {"RAG_QUERY_ALLOW_SCALE_TO_ZERO": " TRUE ", "RAG_QUERY_MIN_CONTAINERS": "0"}
    ).allow_scale_to_zero is True
    assert (
        QueryPathSettings.from_env({"RAG_QUERY_ALLOW_SCALE_TO_ZERO": "False"}).allow_scale_to_zero
        is False
    )


def test_diagnostic_never_reserves_a_warm_container_under_either_policy() -> None:
    """The diagnostic's own min=0 pin is independent of the serving gate."""
    for settings in (QueryPathSettings(), _scale_to_zero()):
        options = diagnostic_options(settings)
        assert (
            options["min_containers"],
            options["max_containers"],
            options["buffer_containers"],
        ) == (0, 1, 0)


# --- the mirrored strict-boolean seam has not drifted -------------------------


def _mirrored_string_sets(path: Path) -> dict[str, frozenset[str]]:
    """Read module-level ``frozenset({...})`` string literals without importing.

    ``scr/gpu_modal/**`` is separately deployed and may not import the shared
    seam, so the comparison has to be made on the source text.  Parsing also
    means this test imposes no import edge of its own.
    """

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, frozenset[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        call = node.value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "frozenset"
            and len(call.args) == 1
            and isinstance(call.args[0], ast.Set)
        ):
            continue
        elements = call.args[0].elts
        if not all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in elements):
            continue
        members = frozenset(e.value for e in elements)  # type: ignore[union-attr]
        for target in node.targets:
            if isinstance(target, ast.Name):
                found[target.id] = members
    return found


def test_the_mirrored_strict_boolean_set_has_not_drifted_from_the_shared_seam() -> None:
    """A mirror is only safe while a test proves it is exact.

    ``allow_scale_to_zero`` decides whether a GPU bills continuously, so its
    accepted spellings must match ``scr/shared/env_flags.py`` byte-for-byte.
    That module cannot be imported here -- the ``gpu_service_boundary``
    contract permits this separately deployed package exactly two monolith
    modules -- so it is mirrored, and parsing the real source means drift fails
    here instead of letting one process accept a spelling another refuses.
    """

    shared = _mirrored_string_sets(ENV_FLAGS_MODULE)

    assert shared["TRUE_VALUES"] == STRICT_TRUE_VALUES == frozenset({"true"})
    assert shared["FALSE_VALUES"] == STRICT_FALSE_VALUES == frozenset({"false"})
    # The two sets must stay disjoint, or a spelling would mean both.
    assert not STRICT_TRUE_VALUES & STRICT_FALSE_VALUES


def test_the_mirror_rejects_the_same_tolerant_spellings_the_shared_seam_rejects() -> None:
    """``on``/``off``/``1``/``0``/``yes``/``no`` were researched out deliberately.

    No deployment artefact in the tree uses those spellings for a correctness
    gate, and accepting them here would let a typo resolve quietly into -- or
    out of -- a continuously billing GPU.  Pinned on both sides at once so the
    mirror cannot be loosened on only one.
    """

    tolerant = ("1", "0", "yes", "no", "on", "off")

    shared = _mirrored_string_sets(ENV_FLAGS_MODULE)
    accepted_by_shared = shared["TRUE_VALUES"] | shared["FALSE_VALUES"]
    accepted_by_mirror = STRICT_TRUE_VALUES | STRICT_FALSE_VALUES

    for spelling in tolerant:
        assert spelling not in accepted_by_shared
        assert spelling not in accepted_by_mirror
        with pytest.raises(ValidationError, match="exactly 'true' or 'false'"):
            QueryPathSettings.from_env({"RAG_QUERY_ALLOW_SCALE_TO_ZERO": spelling})


def test_the_validator_actually_consults_the_declared_accepted_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard against the sets becoming decorative while literals stay inline."""
    from scr.gpu_modal.query_path_inference import config as module

    monkeypatch.setattr(module, "STRICT_TRUE_VALUES", frozenset({"affirmative"}))

    assert QueryPathSettings(allow_scale_to_zero="affirmative", min_containers=0).allow_scale_to_zero is True
    with pytest.raises(ValidationError, match="exactly 'true' or 'false'"):
        QueryPathSettings(allow_scale_to_zero="true")


def test_the_cost_tradeoff_is_documented_for_an_operator() -> None:
    """The latency price of scaling to zero must be visible, not implied."""
    rows = {row.name: row for row in QUERY_PARAMETER_DOCS}

    assert "allow_scale_to_zero" in rows
    row = rows["allow_scale_to_zero"]
    assert "cold" in row.relationship.lower()
    assert row.meaning and row.increase_when and row.decrease_when
