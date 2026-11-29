"""The 3500-question burst: send, watch, report (plan 2026-11-10, phases 4, 5 and 8).

What it proves: ``count`` questions sent in the same second through the real
mobile route, the real acceptance and the real dispatcher are all accepted and
all answered within the deadline from acceptance (480 s, GPU wake-up
included), with no error.

How (on the data server, from a one-off container of the release image, so it
shares the stack's network, database and Redis)::

    # 1. the window: synthetic students on, for the dispatcher (run book)
    RAG_LOAD_TEST_ACTORS_ENABLED=true RAG_LOAD_TEST_COURSES=<c1,c2,...>  -> restart the dispatcher alone
    # 2. send
    python -m tools.load.burst send --count 3500 --questions questions.json --courses c1,c2 --out sent.jsonl
    # 3. watch until every job ended (or the deadline passed), then report
    python -m tools.load.burst watch --sent sent.jsonl --deadline 480 --out jobs.jsonl
    python -m tools.load.burst report --jobs jobs.jsonl
    # 4. the window off again; synthetic rows stay marked by their domain

The students are ``s<n>@load-test.invalid`` (``scr/integrations/load_test_identity``):
the tool replaces only the bearer check and the enrolment read of its own
in-process app with synthetic ones; everything after the route is production
code.  Answers are stored as mobile turns, so nothing is published to Raven.

Emergency stop: switch the window off and restart the dispatcher; every
synthetic job then fails its identity check at once and the queue drains.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = ["JobTiming", "build_requests", "gate", "split_requests", "summarize"]

SYNTHETIC_DOMAIN = "@load-test.invalid"
TERMINAL_STATES = frozenset({"delivered", "failed", "uncertain"})


_LABEL = re.compile(r"^[a-z0-9][a-z0-9-]{0,15}$")


def synthetic_owner(index: int, label: str = "") -> str:
    """``s<n>@load-test.invalid``, or ``<label>-s<n>@…`` so each run has its own students."""

    if label and not _LABEL.match(label):
        raise ValueError("label must be 1..16 of a-z, 0-9 and '-'")
    return f"{label + '-' if label else ''}s{index:05d}{SYNTHETIC_DOMAIN}"


def build_requests(
    questions: Sequence[Mapping[str, Any]], *, count: int, courses: Sequence[str], seed: int = 7,
    image_share: float = 0.0, images: Sequence[bytes] = (), label: str = "",
) -> list[dict[str, Any]]:
    """``count`` asks, one per synthetic student, cycling the questions and courses.

    Each student asks once, so the per-student limit is never the bottleneck;
    a question with ``material`` ``none`` goes without a course.  Distinct
    questions keep the prefix cache from flattering the numbers.
    """

    bank = bool(questions and "text" in questions[0])
    if bank and count > len(questions):
        raise ValueError("question bank exhausted")
    if not questions or (not courses and not bank):
        raise ValueError("questions and courses must not be empty")
    if not 0 <= image_share <= 1:
        raise ValueError("image_share must be 0..1")
    # The label is part of the seed: two runs never share a request_id (a reused
    # request_id with another question is refused 417, 2026-11-29).
    rng = random.Random(f"{seed}:{label}")
    requests: list[dict[str, Any]] = []
    for index in range(count):
        question = questions[index] if bank else questions[index % len(questions)]
        material = ("selection" if question.get("lesson") else "course") if bank else question.get("material") or "course"
        body: dict[str, Any] = {"request_id": str(uuid.UUID(int=rng.getrandbits(128), version=4)),
                                "question": str(question["text"] if bank else question["question"]), "material": material}
        if bank and question.get("lesson"):
            body["lessons"] = [question["lesson"]]
        if material != "none":
            body["course"] = question["course"] if bank else courses[index % len(courses)]
        attach = bool(images) and rng.random() < image_share
        requests.append({"owner": synthetic_owner(index, label), "body": body, "image": attach})
    return requests


@dataclass(frozen=True, slots=True)
class JobTiming:
    job_id: str
    state: str
    accepted_at: datetime | None
    generation_started_at: datetime | None
    completed_at: datetime | None
    failure_kind: str | None = None

    def _seconds(self, start: datetime | None, end: datetime | None) -> float | None:
        return (end - start).total_seconds() if start is not None and end is not None else None

    @property
    def total_seconds(self) -> float | None:
        return self._seconds(self.accepted_at, self.completed_at)

    @property
    def queue_seconds(self) -> float | None:
        return self._seconds(self.accepted_at, self.generation_started_at)

    @property
    def service_seconds(self) -> float | None:
        return self._seconds(self.generation_started_at, self.completed_at)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, int(fraction * len(ordered) + 0.999999) - 1))]


def summarize(jobs: Iterable[JobTiming], *, sent: int, deadline_seconds: float) -> dict[str, Any]:
    """The burst's numbers: acceptance, answers in time, failures and percentiles."""

    rows = list(jobs)
    answered = [job for job in rows if job.state == "delivered"]
    in_time = [job for job in answered if job.total_seconds is not None and job.total_seconds <= deadline_seconds]
    failures: dict[str, int] = {}
    for job in rows:
        if job.state != "delivered":
            key = f"{job.state}:{job.failure_kind or '-'}"
            failures[key] = failures.get(key, 0) + 1
    totals = [job.total_seconds for job in answered if job.total_seconds is not None]
    queues = [job.queue_seconds for job in rows if job.queue_seconds is not None]
    services = [job.service_seconds for job in answered if job.service_seconds is not None]
    accepted_times = [job.accepted_at for job in rows if job.accepted_at is not None]
    completed_times = [job.completed_at for job in answered if job.completed_at is not None]
    return {
        "sent": sent,
        "accepted": len(rows),
        "answered": len(answered),
        "answered_in_time": len(in_time),
        "not_answered": dict(sorted(failures.items())),
        "total_p50_s": _percentile(totals, 0.50), "total_p95_s": _percentile(totals, 0.95),
        "total_max_s": max(totals) if totals else None,
        "queue_p50_s": _percentile(queues, 0.50), "queue_p95_s": _percentile(queues, 0.95),
        "service_p50_s": _percentile(services, 0.50), "service_p95_s": _percentile(services, 0.95),
        "drain_seconds": (
            (max(completed_times) - min(accepted_times)).total_seconds() if accepted_times and completed_times else None
        ),
        "deadline_s": deadline_seconds,
    }


def gate(summary: Mapping[str, Any]) -> list[str]:
    """Why the burst failed the owner's bar; empty when it passed."""

    problems = []
    if summary["accepted"] != summary["sent"]:
        problems.append(f"accepted {summary['accepted']} of {summary['sent']}")
    if summary["answered_in_time"] != summary["sent"]:
        problems.append(f"answered in time {summary['answered_in_time']} of {summary['sent']}")
    if summary["not_answered"]:
        problems.append(f"not answered: {summary['not_answered']}")
    return problems


# --- the parts that run against the stack (server, one-off container) ------

def split_requests(requests: Sequence[dict[str, Any]], processes: int) -> list[list[dict[str, Any]]]:
    """Round-robin ``requests`` over ``processes`` senders (each one app, like a uvicorn worker)."""

    if processes < 1:
        raise ValueError("processes must be at least 1")
    return [list(requests[index::processes]) for index in range(processes)]


async def _send_slice(  # pragma: no cover - needs the production stack
    requests: Sequence[dict[str, Any]], images: Sequence[bytes], start_at: float,
) -> list[dict[str, Any]]:
    """One process's share: its own app (as one API worker), all asks released at ``start_at``."""

    from dataclasses import replace

    import httpx

    from scr.main import create_app
    from scr.shared.student_principal import StudentPrincipal

    app = create_app()

    class SyntheticVerifier:
        def verify(self, token: str, *, client_ip: str) -> StudentPrincipal:
            if not token.endswith(SYNTHETIC_DOMAIN):
                raise PermissionError("not a synthetic student")
            return StudentPrincipal(sub=token, role="student", channel="mobile", client_id="load-test", expires_at=None)

    class SyntheticEnrollments:
        def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
            return owner_user_id.endswith(SYNTHETIC_DOMAIN)

    async with app.router.lifespan_context(app):
        service = app.state.assistant_mobile_service
        if service is None:
            raise RuntimeError("the mobile assistant is not mounted in this container's settings")
        app.state.assistant_mobile_service = replace(
            service, verifier=SyntheticVerifier(), enrollments=SyntheticEnrollments(),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://burst") as client:
            gate_open = asyncio.Event()

            async def one(item: dict[str, Any]) -> dict[str, Any]:
                await gate_open.wait()
                sent_at = time.time()
                headers = {"Authorization": f"Bearer {item['owner']}"}
                if item["image"] and images:
                    # multipart: the same text fields plus one ``image`` part.
                    image = images[sum(map(ord, item["owner"])) % len(images)]
                    response = await client.post(
                        "/v1/assistant/ask", headers=headers, data={k: [str(part) for part in v] if isinstance(v, list) else str(v)
                              for k, v in item["body"].items()},
                        files={"image": ("q.png", image, "image/png")}, timeout=120,
                    )
                else:
                    response = await client.post("/v1/assistant/ask", headers=headers, json=item["body"], timeout=120)
                return {"owner": item["owner"], "request_id": item["body"]["request_id"], "status": response.status_code,
                        "accept_seconds": round(time.time() - sent_at, 3), "accepted_at": round(time.time(), 3)}

            tasks = [asyncio.create_task(one(item)) for item in requests]
            await asyncio.sleep(max(0.0, start_at - time.time()))
            gate_open.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
    return [result if isinstance(result, dict) else {"error": type(result).__name__} for result in results]


def _send_slice_in_process(  # pragma: no cover - a spawned sender process
    requests: list[dict[str, Any]], images: list[bytes], start_at: float,
) -> list[dict[str, Any]]:
    return asyncio.run(_send_slice(requests, images, start_at))


def _send(args: argparse.Namespace) -> int:  # pragma: no cover - needs the production stack
    path = os.environ.get("QUESTIONS_FILE") or args.questions
    if not path:
        raise ValueError("QUESTIONS_FILE or --questions is required")
    if os.environ.get("QUESTIONS_FILE"):
        with open(path, encoding="utf-8") as source:
            questions = [json.loads(line) for line in source if line.strip()]
    else:
        questions = json.loads(Path(path).read_text(encoding="utf-8"))
    images = [path.read_bytes() for path in sorted(Path(args.images).glob("*"))] if args.images else []
    requests = build_requests(
        questions, count=args.count, courses=args.courses.split(","), image_share=args.image_share, images=images,
        label=args.label,
    )
    started = time.time()
    # Every process builds its app first; the asks of all of them are released
    # together at ``start_at``, as the burst arrives at every worker at once.
    start_at = started + args.startup_seconds
    if args.processes == 1:
        results = asyncio.run(_send_slice(requests, images, start_at))
    else:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor

        slices = split_requests(requests, args.processes)
        with ProcessPoolExecutor(max_workers=args.processes, mp_context=multiprocessing.get_context("spawn")) as pool:
            futures = [pool.submit(_send_slice_in_process, part, images, start_at) for part in slices]
            results = [row for future in futures for row in future.result()]
    with open(args.out, "w", encoding="utf-8") as handle:
        for row in results:
            handle.write(json.dumps(row) + "\n")
    accepted = sum(1 for r in results if r.get("status") in {200, 202})
    last = max((r["accepted_at"] for r in results if "accepted_at" in r), default=start_at)
    print(json.dumps({"sent": len(requests), "accepted_http": accepted, "processes": args.processes,
                      "accept_phase_seconds": round(last - start_at, 1), "seconds": round(time.time() - started, 1)}))
    return 0 if accepted == len(requests) else 1


def _watch(args: argparse.Namespace) -> int:  # pragma: no cover - needs the production stack
    from sqlalchemy import select

    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.models.rag_chat_job import RagChatJob

    session_factory = create_session_factory(DatabaseSettings.from_environment())
    owners = {json.loads(line)["owner"] for line in Path(args.sent).read_text(encoding="utf-8").splitlines() if line.strip()}
    owners.discard(None)
    started = time.time()
    while True:
        with session_factory() as session:
            rows = session.execute(
                select(RagChatJob).where(RagChatJob.owner_user_id.like(f"%{SYNTHETIC_DOMAIN}"),
                                         RagChatJob.kind == "answer")
            ).scalars().all()
            jobs = [
                JobTiming(str(row.id), row.state, row.accepted_at, row.generation_started_at, row.completed_at,
                          row.failure_kind)
                for row in rows if row.owner_user_id in owners
            ]
        done = all(job.state in TERMINAL_STATES for job in jobs) and len(jobs) >= len(owners)
        print(json.dumps({"elapsed_s": round(time.time() - started), "jobs": len(jobs),
                          "ended": sum(job.state in TERMINAL_STATES for job in jobs)}), flush=True)
        if done or time.time() - started >= args.deadline + args.grace:
            break
        delay = max(1.0, args.poll)
        if time.time() - started + delay >= args.deadline + args.grace:
            break
        time.sleep(delay)
    with open(args.out, "w", encoding="utf-8") as handle:
        for job in jobs:
            handle.write(json.dumps({
                "job_id": job.job_id, "state": job.state, "failure_kind": job.failure_kind,
                "accepted_at": job.accepted_at.isoformat() if job.accepted_at else None,
                "generation_started_at": job.generation_started_at.isoformat() if job.generation_started_at else None,
                "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            }) + "\n")
    return 0


def _read_jobs(path: str) -> list[JobTiming]:
    def when(value: Any) -> datetime | None:
        return datetime.fromisoformat(value) if isinstance(value, str) else None

    jobs = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            jobs.append(JobTiming(row["job_id"], row["state"], when(row["accepted_at"]),
                                  when(row["generation_started_at"]), when(row["completed_at"]), row.get("failure_kind")))
    return jobs


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.load.burst", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send")
    send.add_argument("--count", type=int, default=3500)
    send.add_argument("--questions", default="")
    send.add_argument("--courses", default="")
    send.add_argument("--images", default="")
    send.add_argument("--image-share", type=float, default=0.0)
    send.add_argument("--out", required=True)
    send.add_argument("--label", default="", help="per-run student prefix, so runs never share students")
    send.add_argument("--processes", type=int, default=1, help="sender processes, one app each (like API workers)")
    send.add_argument("--startup-seconds", type=float, default=30.0, help="time for every process to build its app")
    watch = commands.add_parser("watch")
    watch.add_argument("--sent", required=True)
    watch.add_argument("--deadline", type=float, default=480)
    watch.add_argument("--grace", type=float, default=120)
    watch.add_argument("--poll", type=float, default=10)
    watch.add_argument("--out", required=True)
    report = commands.add_parser("report")
    report.add_argument("--jobs", required=True)
    report.add_argument("--sent", type=int, required=True)
    report.add_argument("--deadline", type=float, default=480)
    args = parser.parse_args(argv)
    if args.command == "send":
        return _send(args)
    if args.command == "watch":
        return _watch(args)
    summary = summarize(_read_jobs(args.jobs), sent=args.sent, deadline_seconds=args.deadline)
    problems = gate(summary)
    print(json.dumps({**summary, "passed": not problems, "problems": problems}, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
