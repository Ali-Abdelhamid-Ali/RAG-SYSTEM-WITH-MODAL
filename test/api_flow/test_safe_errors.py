"""Synthetic diagnostics: bare ASGI fixtures only, no worker or database."""
import asyncio
from concurrent.futures import Future
import json
import linecache
from types import SimpleNamespace

import pytest

from . import _harness as h
from . import _safe_errors as safe

CANARY = "PRIVATE_TOKEN_sql_mysql_password_never_emit"


class UnprintableError(Exception):
    def __str__(self):
        raise AssertionError("exception text must not be read")

    def __repr__(self):
        raise AssertionError("exception repr must not be read")


def _capture():
    private_local = CANARY
    try:
        raise UnprintableError(1213, private_local)
    except UnprintableError as error:
        return error


def test_projection_keeps_nested_leaf_errno_but_never_messages_sql_or_locals(monkeypatch):
    leaf = _capture()
    wrapper = UnprintableError(CANARY)
    wrapper.statement, wrapper.params, wrapper.orig = CANARY, {"password": CANARY}, leaf
    root = ExceptionGroup(CANARY, [wrapper, ValueError(CANARY)])
    root.__cause__ = TypeError(CANARY)
    monkeypatch.setattr(linecache, "getline", lambda *a, **k: pytest.fail("source line read"))
    monkeypatch.setattr(linecache, "getlines", lambda *a, **k: pytest.fail("source lines read"))
    encoded = safe.diagnostic(root)
    result = json.loads(encoded)
    assert CANARY not in encoded
    assert {n["type"] for n in result["nodes"]} == {"ExceptionGroup", "UnprintableError", "ValueError", "TypeError"}
    leaf_node = next(n for n in result["nodes"] if n.get("errno") == 1213)
    assert leaf_node["frames"][-1]["function"] == "_capture"
    assert leaf_node["frames"][-1]["file"] == "test/api_flow/test_safe_errors.py"
    assert {e["kind"] for n in result["nodes"] for e in n["edges"]} == {"cause", "orig", "group"}
    assert result["truncated"] is False


def test_cycle_and_shared_edges_are_distinguished_without_repeating_nodes():
    shared = ValueError(CANARY)
    shared.__cause__ = shared
    root = ExceptionGroup(CANARY, [shared, shared])
    encoded = safe.diagnostic(root)
    result = json.loads(encoded)
    assert encoded == safe.diagnostic(root)
    assert len(result["nodes"]) == 2
    assert result["cycles"] == 1 and result["shared"] == 1
    assert result["truncated"] is False


@pytest.mark.parametrize("argument", [True, "1213", 2 ** 100])
def test_only_bounded_exact_integer_errno_is_emitted(argument):
    result = json.loads(safe.diagnostic(UnprintableError(argument, CANARY)))
    assert "errno" not in result["nodes"][0]


@pytest.mark.parametrize("shape", ["deep", "wide"])
def test_graph_work_and_output_are_bounded_with_explicit_truncation(shape):
    error = ValueError(CANARY)
    if shape == "deep":
        for _ in range(100):
            parent = ValueError(CANARY)
            parent.__cause__ = error
            error = parent
    else:
        error = ExceptionGroup(CANARY, [ValueError(CANARY) for _ in range(500)])
    encoded = safe.diagnostic(error)
    result = json.loads(encoded)
    assert result["truncated"] is True
    assert len(result["nodes"]) <= safe.MAX_NODES
    assert sum(len(n["edges"]) for n in result["nodes"]) <= safe.MAX_EDGES
    assert len(encoded.encode("ascii")) <= safe.MAX_OUTPUT_BYTES
    assert CANARY not in encoded


def test_frames_outside_repo_and_source_text_are_never_in_projection():
    scope = {"UnprintableError": UnprintableError, "private": CANARY}
    try:
        exec(compile("raise UnprintableError(private)", "/private/" + CANARY + ".py", "exec"), scope)
    except UnprintableError as error:
        encoded = safe.diagnostic(error)
    assert CANARY not in encoded and "/private/" not in encoded
    frames = json.loads(encoded)["nodes"][0]["frames"]
    assert frames and all(not f["file"].startswith("/") and ".." not in f["file"].split("/") for f in frames)


def test_traceback_scan_and_frame_count_are_bounded():
    def recurse(depth):
        if depth:
            return recurse(depth - 1)
        return _capture()

    # Raising again gives this exception an actual long traceback chain.
    def raise_deep(depth):
        if depth:
            return raise_deep(depth - 1)
        raise recurse(1)

    try:
        raise_deep(100)
    except UnprintableError as error:
        result = json.loads(safe.diagnostic(error))
    assert result["truncated"] is True
    assert len(result["nodes"][0]["frames"]) <= safe.MAX_FRAMES


@pytest.mark.parametrize("worker_kind", ["answer", "library"])
def test_worker_failure_attaches_only_safe_projection_and_suppresses_raw_cause(worker_kind):
    error = ExceptionGroup(CANARY, [_capture()])
    if worker_kind == "answer":
        worker = h._AnswerWorker()
        worker._future = Future()
        worker._future.set_exception(error)
    else:
        worker = h._LibraryWorker()
        worker._error = error
    with pytest.raises(safe.WorkerFailure) as caught:
        worker.raise_if_failed()
    failure = caught.value
    assert isinstance(failure, AssertionError)
    assert failure.__cause__ is None and failure.__suppress_context__ is True
    assert list(failure.__dict__) == ["safe_diagnostic"]
    assert safe.diagnostic(failure) == safe.diagnostic(error)
    assert CANARY not in str(failure)
    assert '"errno":1213' in str(failure)


def test_journey_keeps_complete_worker_attachment_beyond_400_characters(monkeypatch):
    from . import test_10_journey as journey

    error = ExceptionGroup(CANARY, [_capture() for _ in range(5)])
    failure = safe.WorkerFailure("answer", error)
    assert len(failure.safe_diagnostic) > 400
    events = []
    api = SimpleNamespace(runtime=None, call=lambda *a: SimpleNamespace(json=lambda: {}), settle=lambda: events.append("settle"))
    item = SimpleNamespace(group="synthetic", method="POST", path="/synthetic", op=("POST", "/synthetic"))

    def step(ctx):
        events.append("step")
        raise failure from None

    monkeypatch.setattr(journey.s, "journey", lambda schema: [item])
    monkeypatch.setattr(journey.s, "assert_scan_matched_something", lambda *a, **k: None)
    monkeypatch.setattr(journey.s, "operations", lambda schema: {})
    monkeypatch.setattr(journey.j, "JourneyContext", lambda **kw: SimpleNamespace(ids={}))
    monkeypatch.setattr(journey.j, "bootstrap", lambda ctx: None)
    monkeypatch.setattr(journey.j, "STEPS", {item.op: step})
    monkeypatch.setattr(journey, "_step_evidence", lambda *a: "")
    failures, _, _ = journey._walk(api)
    assert events == ["settle", "step"] and len(failures) == 1
    projection = failures[0].split("safe_exception=", 1)[1]
    assert projection == failure.safe_diagnostic
    assert len(json.loads(projection)["nodes"]) == 6
    assert CANARY not in failures[0]


def _http_app(handler):
    from starlette.applications import Starlette
    from starlette.exceptions import HTTPException

    app = Starlette(exception_handlers={HTTPException: handler})
    h._capture_handled_http_errors(app)
    return app, app.exception_handlers[HTTPException]


def _http_request(hit):
    from starlette.requests import Request

    return Request({"type": "http", h._HIT_SCOPE_KEY: hit})


def _http_error(errno=1213):
    from starlette.exceptions import HTTPException

    leaf = UnprintableError(errno, CANARY)
    database_error = UnprintableError(CANARY)
    database_error.orig = leaf
    database_error.statement, database_error.params = CANARY, {"private": CANARY}
    error = HTTPException(status_code=503, detail=UnprintableError(CANARY))
    error.__cause__ = database_error
    return error


def test_http_wrapper_returns_the_exact_response_once_with_headers_and_safe_cause():
    from starlette.responses import Response

    response = Response(b"synthetic-body", status_code=503, headers={"Retry-After": "7"})
    headers_before = dict(response.headers)
    calls = []

    async def original(request, error):
        calls.append((request, error))
        return response

    app, wrapped = _http_app(original)
    hit = h.Hit("native", "POST", "/synthetic", 503, None)
    request, error = _http_request(hit), _http_error()
    returned = asyncio.run(wrapped(request, error))
    assert returned is response and dict(returned.headers) == headers_before
    assert calls == [(request, error)] and app.middleware_stack is None
    assert CANARY not in hit.safe_http_diagnostic and not hit.http_capture_failed
    nodes = json.loads(hit.safe_http_diagnostic)["nodes"]
    assert any(node.get("errno") == 1213 for node in nodes)
    assert not any(isinstance(value, BaseException) for value in vars(hit).values())


def test_http_wrapper_is_per_app_and_overlap_uses_each_requests_own_scope():
    from starlette.applications import Starlette
    from starlette.exceptions import HTTPException
    from starlette.responses import Response

    first_hit = h.Hit("native", "POST", "/first", 503, None)
    second_hit = h.Hit("native", "POST", "/second", 503, None)

    async def scenario():
        both_entered = asyncio.Event()
        entered = []

        async def original(request, error):
            entered.append(request)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1)
            return Response(status_code=503)

        app, wrapped = _http_app(original)
        other_app = Starlette(exception_handlers={HTTPException: original})
        assert app.exception_handlers[HTTPException] is not original
        assert other_app.exception_handlers[HTTPException] is original
        await asyncio.gather(
            wrapped(_http_request(first_hit), _http_error(1213)),
            wrapped(_http_request(second_hit), _http_error(1205)),
        )
        assert len(entered) == 2

    asyncio.run(scenario())
    assert {n.get("errno") for n in json.loads(first_hit.safe_http_diagnostic)["nodes"]} >= {1213}
    assert 1205 not in {n.get("errno") for n in json.loads(first_hit.safe_http_diagnostic)["nodes"]}
    assert 1213 not in {n.get("errno") for n in json.loads(second_hit.safe_http_diagnostic)["nodes"]}


def test_http_wrapper_leaves_original_handler_exception_unchanged():
    raised = UnprintableError(CANARY)
    calls = []

    async def original(request, error):
        calls.append(1)
        raise raised

    _, wrapped = _http_app(original)
    with pytest.raises(UnprintableError) as caught:
        asyncio.run(wrapped(_http_request(h.Hit("native", "POST", "/synthetic", None, None)), _http_error()))
    assert caught.value is raised and calls == [1]


def test_failed_http_capture_does_not_change_the_response(monkeypatch):
    from starlette.responses import Response

    response = Response(status_code=503)
    calls = []

    async def original(request, error):
        calls.append(1)
        return response

    def failed_capture(_error):
        raise UnprintableError(CANARY)

    monkeypatch.setattr(h, "diagnostic", failed_capture)
    _, wrapped = _http_app(original)
    hit = h.Hit("native", "POST", "/synthetic", 503, None)
    assert asyncio.run(wrapped(_http_request(hit), _http_error())) is response
    assert calls == [1] and hit.http_capture_failed and hit.safe_http_diagnostic is None
    from . import test_10_journey as journey
    assert journey._handled_http_evidence([hit]) == "\n    handled-http capture failed"


def test_non_5xx_or_unrecorded_scope_does_not_capture(monkeypatch):
    from starlette.exceptions import HTTPException
    from starlette.requests import Request
    from starlette.responses import Response

    async def original(request, error):
        return Response(status_code=error.status_code)

    monkeypatch.setattr(h, "diagnostic", lambda error: pytest.fail("unexpected capture"))
    _, wrapped = _http_app(original)
    hit = h.Hit("native", "GET", "/synthetic", 404, None)
    asyncio.run(wrapped(_http_request(hit), HTTPException(status_code=404)))
    asyncio.run(wrapped(Request({"type": "http"}), _http_error()))
    assert hit.safe_http_diagnostic is None and not hit.http_capture_failed


def test_real_asgi_handler_receives_cause_and_attaches_to_recorded_hit():
    from starlette.applications import Starlette
    from starlette.exceptions import HTTPException
    from starlette.responses import Response
    from starlette.routing import Route

    async def route(request):
        raise _http_error() from _capture()

    async def original(request, error):
        return Response(status_code=503)

    app = Starlette(routes=[Route("/synthetic", route)], exception_handlers={HTTPException: original})
    h._capture_handled_http_errors(app)
    recording = h.RecordingASGI(app, "synthetic")
    mark = len(h.RECORDED)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message["type"])

    scope = {"type": "http", "method": "GET", "path": "/synthetic", "root_path": "",
             "query_string": b"", "headers": [], "scheme": "http", "server": ("synthetic", 80)}
    try:
        asyncio.run(recording(scope, receive, send))
        assert len(h.RECORDED) == mark + 1
        hit = h.RECORDED[-1]
        assert hit is scope[h._HIT_SCOPE_KEY] and hit.status == 503
        assert '"errno":1213' in hit.safe_http_diagnostic
        assert CANARY not in hit.safe_http_diagnostic
        assert sent == ["http.response.start", "http.response.body"]
    finally:
        del h.RECORDED[mark:]


def test_http_step_evidence_keeps_four_full_json_values_and_marks_count_overflow():
    from . import test_10_journey as journey

    encoded = safe.diagnostic(ExceptionGroup(CANARY, [_capture() for _ in range(5)]))
    assert len(encoded) > 400
    hits = [h.Hit("native", "POST", "/synthetic", 503, None, encoded) for _ in range(5)]
    text = journey._handled_http_evidence(hits)
    rows = [line.split("safe_exception=", 1)[1] for line in text.splitlines() if "safe_exception=" in line]
    assert len(rows) == 4 and all(json.loads(row) == json.loads(encoded) for row in rows)
    assert text.endswith(journey._HTTP_DIAGNOSTIC_TRUNCATED)
    assert CANARY not in text and len(text.encode()) <= 64 * 1024


def test_http_step_evidence_bounds_all_framing_without_slicing_json():
    from . import test_10_journey as journey

    encoded = safe.diagnostic(_capture())
    # A large synthetic request path proves the total framing budget as well
    # as the per-exception reducer's separate 16 KiB contract.
    hits = [h.Hit("native", "POST", "/" + "x" * 22000, 503, None, encoded) for _ in range(4)]
    text = journey._handled_http_evidence(hits)
    rows = [line.split("safe_exception=", 1)[1] for line in text.splitlines() if "safe_exception=" in line]
    assert len(rows) == 2 and all(json.loads(row) == json.loads(encoded) for row in rows)
    assert text.endswith(journey._HTTP_DIAGNOSTIC_TRUNCATED)
    assert len(text.encode()) <= 64 * 1024
