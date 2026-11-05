"""Coverage detector: no operation the app renders may lack a journey step.

api-flow-marker: p15-test-coverage-v1

Runs without a database.  For every runtime profile it starts the real app,
reads the schema the app actually serves, and compares that operation set
with ``_journey.STEPS``.  ``test_10_journey`` separately proves each step
really requests its operation, so a declaration cannot stand in for a call.
"""
from __future__ import annotations

import pytest

from . import _harness as h
from . import _journey as j
from . import _schema as s

# Measured 2026-10-12 (M8.2): 37 operations in every signed profile, after
# the six administrator analytics/training operations left with their tables
# (43 on 2026-10-11; 49 before the
# unused-code pass removed six operations with no caller; 50 on 2026-10-05,
# 54 with the local-development routes, which were retired on 2026-10-06
# with the legacy profiles that rendered them).  Every remaining profile is
# native and signed.  This is an anti-vacuity floor at the measurement, not a
# count assertion: an empty or shallow scan always trips it.  The set
# comparison against ``STEPS`` is the real assertion.  Measured again on
# 2026-10-12 after M13 wave C2b: 40 in both runtimes (+1 T13
# ``POST /v1/admin/lms-sync/notify``, +2 T16 ``PUT``/``DELETE
# /v1/chats/{chat_id}/library-selection``); the floor stays at 37.
MINIMUM_OPERATIONS = 37
# WS3 (2026-10-29): the mobile assistant's three operations render only with
# ``ASSISTANT_MOBILE_API_ENABLED=true`` (and are served only in
# ``RAVEN_INTEGRATION_MODE=rest``), so no default profile shows them.  This
# profile does: the default ``native+library`` profile, in rest mode, with the
# flag on.  Its steps are walked by ``test_81_assistant_mobile.py``.
MOBILE_OPERATIONS = frozenset({
    ("POST", "/v1/assistant/ask"),
    ("GET", "/v1/assistant/turns/{request_id}"),
    ("GET", "/v1/assistant/turns"),
    ("GET", "/v1/assistant/status"),
    ("GET", "/v1/assistant/courses"),
    ("GET", "/v1/assistant/courses/{course}/lessons"),
    ("POST", "/v1/assistant/files"),
    ("GET", "/v1/assistant/files"),
    ("DELETE", "/v1/assistant/files/{file_id}"),
    ("GET", "/v1/assistant/conversations"),
})


def _mobile_schema(start_api, world, tmp_path) -> dict:
    env = {**h.rest_mode_environment(world, tmp_path), "ASSISTANT_MOBILE_API_ENABLED": "true"}
    api = start_api("native+library", env=env)
    response = api.call("GET", "/openapi.json")
    assert response.status_code == 200
    return response.json()


def _schema(start_api, label: str) -> dict:
    api = start_api(label)
    response = api.call("GET", "/openapi.json")
    assert response.status_code == 200, "the isolated profile must serve its schema"
    return response.json()


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_every_rendered_operation_has_a_journey_step_for_this_runtime(start_api, label):
    schema = _schema(start_api, label)
    operations = s.operations(schema)
    s.assert_scan_matched_something(operations, minimum=MINIMUM_OPERATIONS)
    assert len(operations) == len(set(operations))
    missing = sorted(op for op in operations if op not in j.STEPS)
    assert missing == [], f"operations rendered in {label} with no journey step: {missing}"
    undeclared = sorted(op for op in operations if label not in j.STEP_RUNTIMES[op])
    assert undeclared == [], f"steps not written for runtime {label}: {undeclared}"


def test_no_journey_step_is_stale(start_api, api_flow_world, tmp_path):
    rendered: set[tuple[str, str]] = set()
    for label in h.RUNTIME_LABELS:
        rendered |= set(s.operations(_schema(start_api, label)))
    rendered |= set(s.operations(_mobile_schema(start_api, api_flow_world, tmp_path)))
    stale = sorted(set(j.STEPS) - rendered)
    assert stale == [], f"journey steps for operations no runtime renders: {stale}"


def test_a_shallow_route_walk_would_have_seen_nothing(start_api):
    """Why the scan reads the schema: ``app.routes`` hides the included routers."""

    api = start_api("native+library")
    shallow = [route for route in api.app.routes if getattr(route, "path", None) and getattr(route, "methods", None)]
    rendered = s.operations(api.call("GET", "/openapi.json").json())
    s.assert_scan_matched_something(rendered, minimum=MINIMUM_OPERATIONS)
    assert len(shallow) < len(rendered), "a shallow walk now sees routes; keep reading the schema regardless"


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_the_journey_order_is_the_x_tag_groups_order(start_api, label):
    schema = _schema(start_api, label)
    steps = s.journey(schema)
    numbers = s.group_numbers(schema)
    assert numbers == sorted(numbers) and len(numbers) == len(set(numbers)), numbers
    # Every operation is walked exactly once.
    assert sorted(step.op for step in steps) == sorted(s.operations(schema))
    # Group order is monotone along the walk, ungrouped operations last.
    group_index = {group["name"]: index for index, group in enumerate(schema["x-tagGroups"])}
    positions = [group_index.get(step.group, len(group_index)) for step in steps]
    assert positions == sorted(positions)
    # A grouped tag carries its walk-through step label.
    labels = {tag["name"]: tag["description"] for tag in schema["tags"]}
    for group in schema["x-tagGroups"]:
        for tag in group["tags"]:
            assert labels[tag].startswith("[Step "), (tag, labels[tag][:40])


def test_the_mobile_profile_adds_exactly_the_mobile_operations_each_with_a_step(
    start_api, api_flow_world, tmp_path
):
    default = set(s.operations(_schema(start_api, "native+library")))
    mobile = s.operations(_mobile_schema(start_api, api_flow_world, tmp_path))
    assert set(mobile) - default == MOBILE_OPERATIONS
    assert not any(path.startswith("/v1/assistant") for _method, path in default)
    missing = sorted(op for op in mobile if op not in j.STEPS)
    assert missing == [], f"mobile operations with no journey step: {missing}"
