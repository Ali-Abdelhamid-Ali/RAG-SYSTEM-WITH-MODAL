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

import pytest

from . import _harness as h
from . import _journey as j
from . import _schema as s
from ._safe_errors import diagnostic

_HTTP_DIAGNOSTIC_LIMIT = 4
_HTTP_DIAGNOSTIC_BYTES = 64 * 1024
_HTTP_DIAGNOSTIC_TRUNCATED = "\n    handled-http diagnostics truncated"


def _handled_http_evidence(hits) -> str:
    """At most four complete projections, including framing within 64 KiB."""
    chunks: list[str] = []
    size = 0
    reserve = len(_HTTP_DIAGNOSTIC_TRUNCATED.encode("utf-8"))
    for hit in hits:
        if hit.safe_http_diagnostic is not None:
            chunk = f"\n[handled-http-{hit.status}] {hit.method} {hit.path}: safe_exception={hit.safe_http_diagnostic}"
        elif hit.http_capture_failed:
            chunk = "\n    handled-http capture failed"
        else:
            continue
        encoded_size = len(chunk.encode("utf-8"))
        if len(chunks) >= _HTTP_DIAGNOSTIC_LIMIT or size + encoded_size + reserve > _HTTP_DIAGNOSTIC_BYTES:
            chunks.append(_HTTP_DIAGNOSTIC_TRUNCATED)
            break
        chunks.append(chunk)
        size += encoded_size
    return "".join(chunks)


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
    deliveries = (sum(row.get("owner") == api.world.frappe.assistant and bool(row.get("linked_message"))
                      for row in api.world.frappe.site.documents.get("Raven Message", {}).values())
                  if ctx.rest_source else len(ctx.bridge.deliveries))
    return (
        f"\n    elapsed={time.monotonic() - started:.2f}s gateway_mode={ctx.gateway.script.mode} "
        f"deliveries={deliveries}"
        f"\n    requests: {exchanges}"
        + _handled_http_evidence(h.RECORDED[mark:])
        + "\n    durable state:\n      " + api.durable_snapshot().replace("\n", "\n      ")
    )


def _walk(api, ctx=None) -> tuple[list[str], list[tuple[str, str]], j.JourneyContext]:
    schema = api.call("GET", "/openapi.json").json()
    steps = s.journey(schema)
    # 37 journey steps since M8.2 (43 before).
    s.assert_scan_matched_something(steps, minimum=37)
    templates = s.operations(schema)
    if ctx is None:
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
            failures.append(
                f"[{item.group}] {item.method} {item.path}: safe_exception={diagnostic(error)}"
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
def test_journey_walks_every_operation_in_schema_order(db, start_api, api_flow_world, tmp_path, label, record_property):
    from .test_80_raven_rest_inbox import LMS_CHAPTER, LMS_CHAPTER_ALIAS, LMS_COURSE, LMS_LESSON, LMS_LESSON_ALIAS, LMS_REF, _seed_lms_course
    from scr.stores.library.lms_import import lms_node_alias

    frappe = api_flow_world.frappe
    for owner in (h.STUDENT_A, h.STUDENT_B):
        frappe.add_user(owner, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    frappe.add_user(h.MODERATOR, roles=("Moderator",), student_record=None)
    frappe.add_user(h.OUTSIDER, roles=("Student", "LMS Student"))
    frappe.site.put("LMS Course", {"name": LMS_COURSE, "title": "Cardiology", "published": 1})
    frappe.site.put("Course Lesson", {"name": LMS_LESSON, "course": LMS_COURSE, "chapter": LMS_CHAPTER})
    channel_a, channel_b = frappe.dm(h.STUDENT_A), frappe.dm(h.STUDENT_B)
    message_a = frappe.post(channel_a, h.STUDENT_A, j.QUESTION_A)
    message_b = frappe.post(channel_b, h.STUDENT_B, j.QUESTION_B)
    originals = tmp_path / "originals"
    originals.mkdir()
    # The complete walk compresses many otherwise separate student sessions into
    # seconds; retain the real limiter with capacity for this synthetic journey.
    env = {**h.rest_mode_environment(api_flow_world, tmp_path), "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals),
           "LEGACY_BRIDGE_ROUTES_ENABLED": "true", "RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW": "30"}
    api = start_api(label, workers=True, seed=False, env=env)
    if api.runtime.library:
        _seed_lms_course(api)
    ctx = j.JourneyContext(api=api, runtime=api.runtime, channel_a=channel_a, channel_b=channel_b,
                           course_ref=LMS_REF, chapter_ref=LMS_CHAPTER_ALIAS,
                           course_parent=lms_node_alias("course", LMS_COURSE), rest_source=True,
                           lesson_ref=LMS_LESSON_ALIAS, lms_course=LMS_COURSE)
    ctx.ids.update(q_a=message_a, q_b=message_b)
    failures, exercised, ctx = _walk(api, ctx)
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
    assert api.world.gateway.signature_failures == 0
    frappe = api.world.frappe
    authorities = {request.headers.get("authorization") for request in frappe.site.requests}
    assert frappe.assistant_key.authorization() in authorities
    assert frappe.service_key.authorization() in authorities
    assert authorities <= {frappe.assistant_key.authorization(), frappe.service_key.authorization()}
