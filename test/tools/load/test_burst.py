"""The burst tool's pure parts: the requests it sends and the gate it applies."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tools.load.burst import JobTiming, build_requests, gate, summarize, synthetic_owner

T0 = datetime(2026, 11, 10, 22, 0, tzinfo=timezone.utc)


def test_one_question_per_synthetic_student_cycling_questions_and_courses() -> None:
    questions = [{"question": "q1"}, {"question": "q2", "material": "none"}]
    requests = build_requests(questions, count=4, courses=["anatomy", "refraction"], image_share=0.0)
    assert [r["owner"] for r in requests] == [synthetic_owner(i) for i in range(4)]
    assert all(r["owner"].endswith("@load-test.invalid") for r in requests)
    assert requests[0]["body"]["course"] == "anatomy" and "course" not in requests[1]["body"]
    assert len({r["body"]["request_id"] for r in requests}) == 4
    with pytest.raises(ValueError):
        build_requests([], count=1, courses=["a"])


def _job(index: int, *, total: float, state: str = "delivered", kind: str | None = None) -> JobTiming:
    return JobTiming(
        str(index), state, T0, T0 + timedelta(seconds=total / 2),
        T0 + timedelta(seconds=total) if state == "delivered" else None, kind,
    )


def test_the_gate_passes_only_when_every_question_is_answered_in_time() -> None:
    passing = summarize([_job(i, total=100 + i) for i in range(3)], sent=3, deadline_seconds=480)
    assert gate(passing) == [] and passing["answered_in_time"] == 3 and passing["total_max_s"] == 102
    late = summarize([_job(0, total=100), _job(1, total=500)], sent=2, deadline_seconds=480)
    assert gate(late) == ["answered in time 1 of 2"]
    failed = summarize([_job(0, total=100), _job(1, total=0, state="failed", kind="timeout")], sent=3, deadline_seconds=480)
    assert any("accepted 2 of 3" in p for p in gate(failed))
    assert failed["not_answered"] == {"failed:timeout": 1}


def test_a_label_gives_each_run_its_own_students() -> None:
    questions = [{"question": "q", "material": "course"}]
    first = build_requests(questions, count=2, courses=["a"], label="run1")
    second = build_requests(questions, count=2, courses=["a"], label="run2")
    assert [r["owner"] for r in first] == ["run1-s00000@load-test.invalid", "run1-s00001@load-test.invalid"]
    assert not {r["owner"] for r in first} & {r["owner"] for r in second}


def test_a_label_is_refused_unless_it_is_a_short_slug() -> None:
    with pytest.raises(ValueError):
        synthetic_owner(0, "Bad Label")


def test_split_requests_shares_every_ask_once_over_the_processes() -> None:
    from tools.load.burst import split_requests

    questions = [{"question": "q", "material": "course"}]
    requests = build_requests(questions, count=10, courses=["a"], label="run3")
    parts = split_requests(requests, 4)
    assert [len(part) for part in parts] == [3, 3, 2, 2]
    assert sorted(r["owner"] for part in parts for r in part) == sorted(r["owner"] for r in requests)
    with pytest.raises(ValueError):
        split_requests(requests, 0)


def test_runs_with_different_labels_never_share_request_ids():
    from tools.load.burst import build_requests
    bank = [{"text": f"q{i}", "course": "microbiology"} for i in range(5)]
    first = build_requests(bank, count=5, courses=[], label="n300")
    second = build_requests(bank, count=5, courses=[], label="b300")
    assert build_requests(bank, count=5, courses=[], label="n300") == first
    assert not {r["body"]["request_id"] for r in first} & {r["body"]["request_id"] for r in second}
    assert not {r["owner"] for r in first} & {r["owner"] for r in second}
