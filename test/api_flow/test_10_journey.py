"""The ordered journey: every operation, in the schema's own walk-through order.

api-flow-marker: p15-test-journey-v1

The order is read from the rendered ``x-tagGroups`` of the running app, so
this test and the Swagger/Scalar walk-through a person follows cannot diverge.
Each step must actually request its own operation -- a step that claims an
operation but never calls it fails here.

A failed step reports enough to diagnose a one-off failure from the message
alone: the exception and where it was raised, how long the step ran, every
request it sent with the status it got, and a content-free snapshot of every
durable job and worker at that moment (``ApiSession.durable_snapshot``).  The
journey is never retried: a race this walk catches once is a race.
"""
from __future__ import annotations

import time
import traceback

import pytest

from . import _harness as h
from . import _journey as j
from . import _schema as s


def _successful_operations(templates, since: int) -> set[tuple[str, str]]:
    """Operations that answered 2xx at least once during the walk."""

    found = set()
    for hit in h.RECORDED[since:]:
        template = s.template_for(templates, hit.method, hit.path)
        if template is not None and hit.status is not None and 200 <= hit.status < 300:
            found.add((hit.method, template))
    return found


def _step_evidence(api, ctx: j.JourneyContext, mark: int, started: float) -> str:
    """What a failed step sent and saw, plus the durable state it left."""

    exchanges = ", ".join(f"{hit.method} {hit.path} -> {hit.status}" for hit in h.RECORDED[mark:]) or "none"
    return (
        f"\n    elapsed={time.monotonic() - started:.2f}s gateway_mode={ctx.gateway.script.mode} "
        f"deliveries={len(ctx.bridge.deliveries)}"
        f"\n    requests: {exchanges}"
        "\n    durable state:\n      " + api.durable_snapshot().replace("\n", "\n      ")
    )


def _walk(api) -> tuple[list[str], list[tuple[str, str]], j.JourneyContext]:
    schema = api.call("GET", "/openapi.json").json()
    steps = s.journey(schema)
    # 37 journey steps since M8.2 (43 before).
    s.assert_scan_matched_something(steps, minimum=37)
    templates = s.operations(schema)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    walk_started = len(h.RECORDED)
    failures: list[str] = []
    exercised: list[tuple[str, str]] = []
    for item in steps:
        function = j.STEPS.get(item.op)
        if function is None:
            failures.append(f"[{item.group}] {item.method} {item.path}: no journey step exists for this operation")
            continue
        mark = len(h.RECORDED)
        started = time.monotonic()
        try:
            api.settle()
            function(ctx)
        except Exception as error:  # noqa: BLE001 - collected so one run reports every broken step
            frames = traceback.extract_tb(error.__traceback__)
            location = frames[-1]
            # The step's own line too: an assertion raised inside a shared
            # helper (``ok``/``refused``/``settle``) names only the helper.
            caller = next((frame for frame in reversed(frames) if frame.name == function.__name__), location)
            failures.append(
                f"[{item.group}] {item.method} {item.path}: {type(error).__name__}: {str(error)[:400]} "
                f"(at {location.name}:{location.lineno}; step line {caller.name}:{caller.lineno})"
                + _step_evidence(api, ctx, mark, started)
            )
            continue
        hits = [
            hit for hit in h.RECORDED[mark:]
            if hit.method == item.method and s.template_for(templates, hit.method, hit.path) == item.path
        ]
        if not hits:
            failures.append(
                f"[{item.group}] {item.method} {item.path}: the step never requested its own operation"
                + _step_evidence(api, ctx, mark, started)
            )
            continue
        exercised.append(item.op)
    ctx.ids["successful_operations"] = sorted(_successful_operations(templates, walk_started))
    ctx.ids["rendered_operations"] = len(templates)
    return failures, exercised, ctx


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_journey_walks_every_operation_in_schema_order(db, start_api, label, record_property):
    api = start_api(label, workers=True)
    failures, exercised, ctx = _walk(api)
    observed = sorted(set(ctx.observations))
    record_property("known_defects_observed", observed)
    record_property("operations_exercised", len(exercised))
    successful = ctx.ids["successful_operations"]
    never_2xx = sorted(set(s.operations(api.call("GET", "/openapi.json").json())) - set(successful))
    record_property("operations_with_a_2xx", len(successful))
    print(f"\n[api-flow journey {label}] exercised={len(exercised)}/{ctx.ids['rendered_operations']} "
          f"with_2xx={len(successful)} never_2xx={never_2xx}")
    print(f"[api-flow journey {label}] known_defects={observed} "
          f"draft_status={ctx.ids.get('draft_status')} "
          f"uncertain={ctx.ids.get('uncertain_state')} my_files_size={ctx.ids.get('my_files_size')}")
    assert not failures, f"{len(failures)} journey step(s) failed in runtime {label}:\n" + "\n".join(failures)
    # Nothing left the process: every outbound request reached a fake, no
    # name outside the synthetic world was looked up, and the only sockets
    # anything tried to open to a synthetic address were the ingestion
    # worker's web fetches -- each refused by the connect guard (the
    # synthetic public address is resolution-only).
    from .conftest import PUBLIC_TEST_ADDRESS

    assert api.world.router.refused == []
    assert api.dns_refused == [], api.dns_refused
    assert set(api.refused_connections) <= {PUBLIC_TEST_ADDRESS}, api.refused_connections
    assert api.world.gateway.signature_failures == 0 and api.world.bridge.signature_failures == 0
