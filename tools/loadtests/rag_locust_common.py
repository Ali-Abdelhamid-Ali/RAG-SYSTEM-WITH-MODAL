"""Locust user, load shape and safeguards shared by the four scenario files.

NOT EXECUTED -- requires an approved paid allocation.  Nothing here has ever
run, against anything.

Import-time gate
----------------
Each ``locust_*.py`` scenario calls ``install(<scenario>)`` while Locust is
still importing it.  ``install`` prints the pre-flight report -- including the
estimated GPU time -- and raises ``SystemExit(2)`` on any refusal, so Locust exits
before it creates a runner or spawns a user.  A second gate at Locust's
``init`` event checks what only Locust's parsed options know (``--host`` equal
to the declared target, ``--headless``, ``--run-time`` equal to the declared
duration); a third at ``test_start`` re-checks the host.  Any refusal also
sets a flag that makes every user stop in ``on_start`` and the shape return
``None``, so even a swallowed exit sends nothing.

The pure decisions live in ``rag_loadtest_guard``, ``rag_loadtest_plan`` and
``rag_workload`` and are tested without Locust; this module only wires them.
Locust is not a project dependency: install it in a separate environment for
an approved run.
"""

from __future__ import annotations

import itertools
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from locust import HttpUser, LoadTestShape, events, task  # noqa: E402
from locust.exception import StopUser  # noqa: E402

from tools.loadtests import rag_loadtest_guard as guard  # noqa: E402
from tools.loadtests import rag_loadtest_plan as planning  # noqa: E402
from tools.loadtests import rag_workload as workload  # noqa: E402

#: Connect timeout mirrors the gateway's own (scr/gpu_modal/gateway/config.py:168);
#: read timeout is the gateway's whole request window (config.py:167).
CONNECT_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 660.0
#: How often an ingestion user outside its burst window checks the clock.  A
#: scheduling granularity, not a performance figure; it sends nothing.
IDLE_CHECK_SECONDS = 1.0

_STATE: dict[str, object] = {"plan": None, "refused": True, "started": None, "printed_events": set()}
_ROLE_COUNTER = itertools.count()
_RESULTS: dict[str, list[float]] = defaultdict(list)
#: Exactly one final outcome per request: ``class:route:phase:label``.
_OUTCOMES: dict[str, int] = defaultdict(int)
#: Observations that are not outcomes (fallback header seen, stream error type).
_NOTES: dict[str, int] = defaultdict(int)


def _plan() -> planning.RunPlan:
    plan = _STATE["plan"]
    if not isinstance(plan, planning.RunPlan):
        raise StopUser()
    return plan


def install(scenario_name: str) -> planning.RunPlan:
    """Run every pre-flight safeguard; exit before Locust can start on any refusal."""

    plan = planning.plan_run(scenario_name, os.environ)
    for line in plan.report:
        print(line, file=sys.stderr)
    if not plan.ok:
        print("REFUSED -- no request was sent:", file=sys.stderr)
        for refusal in plan.refusals:
            print(f"  - {refusal}", file=sys.stderr)
        raise SystemExit(2)
    _STATE["plan"] = plan
    _STATE["refused"] = False
    return plan


def _refuse(environment, problems) -> None:
    _STATE["refused"] = True
    print("REFUSED -- stopping before any request:", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    runner = getattr(environment, "runner", None)
    if runner is not None:
        runner.quit()
    raise SystemExit(2)


@events.init.add_listener
def _gate_on_init(environment, **_kwargs) -> None:
    plan = _STATE["plan"]
    if not isinstance(plan, planning.RunPlan):
        _refuse(environment, ["pre-flight did not run"])
        return
    options = environment.parsed_options
    problems = planning.locust_options_refusals(
        plan,
        host=environment.host,
        headless=getattr(options, "headless", None),
        run_time=getattr(options, "run_time", None),
    )
    if problems:
        _refuse(environment, problems)


@events.test_start.add_listener
def _gate_on_start(environment, **_kwargs) -> None:
    plan = _STATE["plan"]
    if _STATE["refused"] or not isinstance(plan, planning.RunPlan) or plan.preflight.target is None:
        _STATE["refused"] = True
        return
    mismatch = guard.host_matches(plan.preflight.target, environment.host)
    if mismatch:
        _STATE["refused"] = True
        print(f"REFUSED at test start: {mismatch}", file=sys.stderr)
        if environment.runner is not None:
            environment.runner.quit()
        return
    _STATE["started"] = time.monotonic()


@events.test_stop.add_listener
def _summarise(environment, **_kwargs) -> None:
    plan = _STATE["plan"]
    if not isinstance(plan, planning.RunPlan):
        return
    print(f"\n=== RAG load test summary ({guard.NOT_EXECUTED_LABEL} until a run is approved) ===", file=sys.stderr)
    for name in sorted(_RESULTS):
        values = _RESULTS[name]
        p50, p95, p99 = (workload.percentile(values, q) for q in (50, 95, 99))
        print(f"{name}: n={len(values)} p50={p50} p95={p95} p99={p99}", file=sys.stderr)
    for name in sorted(_OUTCOMES):
        print(f"outcome {name}: {_OUTCOMES[name]}", file=sys.stderr)
    for name in sorted(_NOTES):
        print(f"note {name}: {_NOTES[name]}", file=sys.stderr)
    environ = os.environ
    phases = [] if plan.scenario is None else list(dict.fromkeys(stage.label for stage in plan.scenario.stages))
    for phase in phases:
        ttft = _RESULTS.get(f"chat_ttft_seconds[{phase}]", [])
        itl = _RESULTS.get(f"chat_itl_seconds[{phase}]", [])
        total = sum(n for key, n in _OUTCOMES.items() if key.startswith("interactive:") and f":{phase}:" in key)
        bad = sum(
            n for key, n in _OUTCOMES.items()
            if key.startswith("interactive:") and f":{phase}:" in key and not key.endswith(":ok")
        )
        error_rate = (bad / total) if total else None
        print(
            f"[{phase}] TTFT p95: "
            + workload.slo_verdict(workload.percentile(ttft, 95), planning.SLO_ENV["ttft_p95"], environ)
            + " | inter-token p99: "
            + workload.slo_verdict(workload.percentile(itl, 99), planning.SLO_ENV["itl_p99"], environ)
            + f" | interactive error rate {error_rate}: "
            + workload.slo_verdict(error_rate, planning.SLO_ENV["error_rate"], environ),
            file=sys.stderr,
        )


class RagScenarioShape(LoadTestShape):
    """User count per stage of the configured scenario; stops at the declared run time."""

    def tick(self):
        plan = _STATE["plan"]
        if _STATE["refused"] or not isinstance(plan, planning.RunPlan) or plan.scenario is None:
            return None
        elapsed = self.get_run_time()
        if plan.preflight.run_time_seconds is None or elapsed >= plan.preflight.run_time_seconds:
            return None
        printed = _STATE["printed_events"]
        for at, text in plan.scenario.operator_events:
            if elapsed >= at and at not in printed:
                printed.add(at)
                print(f"\n>>> OPERATOR ACTION at {at:.0f} s: {text}\n", file=sys.stderr)
        stage = plan.scenario.stage_at(elapsed)
        return stage.users, stage.spawn_rate


class RagParticipant(HttpUser):
    """A student asking questions, or -- for the first N spawned -- an ingestion worker.

    There is deliberately no ``host`` attribute: the target comes only from
    ``--host``, which the init gate compares with ``RAG_LOADTEST_TARGET``.
    """

    def wait_time(self) -> float:
        return self._next_wait

    def on_start(self) -> None:
        if _STATE["refused"]:
            raise StopUser()
        plan = _plan()
        index = next(_ROLE_COUNTER)
        self.role = "ingestion" if index < plan.scenario.ingestion_users else "chat"
        self.rng = random.Random(plan.seed + index)
        self.think = workload.think_time_sampler(plan.scenario.think_time_mean_seconds, self.rng)
        self._next_wait = 0.0
        key = os.environ.get(guard.API_KEY_ENV, "").strip()
        self.auth = {"Authorization": f"Bearer {key}"}

    # -- helpers -----------------------------------------------------------

    def _phase(self) -> str:
        started = _STATE["started"]
        elapsed = 0.0 if started is None else time.monotonic() - started
        return _plan().scenario.phase_at(elapsed)

    def _elapsed(self) -> float:
        started = _STATE["started"]
        return 0.0 if started is None else time.monotonic() - started

    def _classify(self, priority: str, route: str, response) -> str:
        label = workload.classify_response(response.status_code, response.headers)
        if response.headers.get(workload.FALLBACK_HEADER):
            _NOTES[f"{priority}:{route}:{self._phase()}:fallback_header_present"] += 1
        return label

    def _post_json(self, path: str, body: dict, *, name: str, priority: str, headers: dict | None = None):
        started = time.perf_counter()
        with self.client.post(
            path,
            json=body,
            headers={**self.auth, **(headers or {})},
            name=name,
            catch_response=True,
            timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
        ) as response:
            label = self._classify(priority, name, response)
            _OUTCOMES[f"{priority}:{name}:{self._phase()}:{label}"] += 1
            _RESULTS[f"{name}_latency_seconds[{self._phase()}:{label}]"].append(time.perf_counter() - started)
            if label == "ok":
                response.success()
            else:
                response.failure(label)
            return label, response.headers.get("Retry-After")

    # -- the one task --------------------------------------------------------

    @task
    def act(self) -> None:
        if self.role == "ingestion":
            self._ingest()
        else:
            self._ask()

    def _ask(self) -> None:
        plan = _plan()
        self._next_wait = self.think()
        question = self.rng.choice(plan.questions)
        label, _ = self._post_json(
            workload.EMBEDDINGS_PATH, workload.build_search_embedding_body(question),
            name="search_embedding", priority="interactive",
        )
        if label != "ok":
            return
        label, _ = self._post_json(
            workload.RERANK_PATH, workload.build_rerank_body(self.rng, question),
            name="rerank", priority="interactive",
        )
        if label != "ok":
            return
        self._stream_chat(question)

    def _stream_chat(self, question: str) -> None:
        plan = _plan()
        body = workload.build_chat_body(
            self.rng, question, profile=plan.scenario.profile, history_count=plan.scenario.history_count,
        )
        phase = self._phase()
        started = time.perf_counter()
        with self.client.post(
            workload.CHAT_PATH,
            json=body,
            headers=self.auth,
            name="chat",
            stream=True,
            catch_response=True,
            timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
        ) as response:
            label = self._classify("interactive", "chat", response)
            if label != "ok":
                _OUTCOMES[f"interactive:chat:{phase}:{label}"] += 1
                _RESULTS[f"chat_refusal_latency_seconds[{phase}:{label}]"].append(time.perf_counter() - started)
                response.failure(label)
                return
            last = None
            try:
                for line in response.iter_lines():
                    event = workload.parse_sse_data_line(line) if line else None
                    if event is None:
                        continue
                    now = time.perf_counter()
                    usage = event.get("usage")
                    if isinstance(usage, dict) and isinstance(usage.get("prompt_tokens"), int):
                        _RESULTS["chat_prompt_tokens"].append(float(usage["prompt_tokens"]))
                    if not workload.has_content(event):
                        continue
                    if last is None:
                        ttft = now - started
                        _RESULTS[f"chat_ttft_seconds[{phase}]"].append(ttft)
                        events.request.fire(
                            request_type="METRIC", name=f"chat_ttft[{phase}]", response_time=ttft * 1000,
                            response_length=0, exception=None, context={},
                        )
                    else:
                        _RESULTS[f"chat_itl_seconds[{phase}]"].append(now - last)
                    last = now
            except Exception as error:  # noqa: BLE001 - a broken stream is an outcome, not a crash
                _OUTCOMES[f"interactive:chat:{phase}:stream_error"] += 1
                _NOTES[f"interactive:chat:{phase}:stream_error:{type(error).__name__}"] += 1
                response.failure("stream_error")
                return
            if last is None:
                _OUTCOMES[f"interactive:chat:{phase}:no_content"] += 1
                response.failure("no_content")
                return
            _OUTCOMES[f"interactive:chat:{phase}:ok"] += 1
            response.success()

    def _ingest(self) -> None:
        plan = _plan()
        window = plan.scenario.ingestion_window
        elapsed = self._elapsed()
        if window is None or not window[0] <= elapsed < window[1]:
            self._next_wait = IDLE_CHECK_SECONDS
            return
        headers = {workload.PRIORITY_HEADER: "batch"} if plan.scenario.ingestion_priority == "batch" else {}
        priority = "batch" if headers else "absent_header"
        path = workload.HYBRID_EMBEDDINGS_PATH if plan.scenario.ingestion_hybrid else workload.EMBEDDINGS_PATH
        label, retry_after = self._post_json(
            path, workload.build_ingestion_body(self.rng, hybrid=plan.scenario.ingestion_hybrid),
            name="ingestion_embedding", priority=priority, headers=headers,
        )
        # Behave like the durable worker: honour Retry-After, never hammer.
        try:
            self._next_wait = float(retry_after) if label != "ok" and retry_after else 0.0
        except ValueError:
            self._next_wait = IDLE_CHECK_SECONDS


__all__ = ["RagParticipant", "RagScenarioShape", "install"]
