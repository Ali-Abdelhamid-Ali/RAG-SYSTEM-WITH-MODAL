"""Synthetic exporter failure/latency contracts; no database connection."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

MODULE = Path(__file__).resolve().parents[3] / "infrastructure/k8s/components/observability/queue_metrics.py"
spec = spec_from_file_location("k8s_queue_metrics", MODULE)
metrics = module_from_spec(spec)
spec.loader.exec_module(metrics)


class Result:
    def __init__(self, values):
        self.values = values

    def one(self):
        return self.values

    def all(self):
        return self.values


class Connection:
    def __init__(self, durations=(), fail=False):
        self.durations = durations
        self.fail = fail

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement):
        query = str(statement)
        if self.fail:
            raise RuntimeError("sensitive exception must never appear in the scrape")
        if query == metrics.DURATIONS_QUERY:
            return Result([(d,) for d in self.durations])
        if query == metrics.OUTCOMES_QUERY:
            return Result((100, 2))
        return Result((3, 80))


def test_p95_includes_queue_wait_from_acceptance_and_error_ratio():
    body = metrics.collect_metrics(lambda: Connection(range(1, 101))).decode()
    assert "rag_question_duration_p95_seconds 95.0" in body
    assert "rag_question_error_ratio 0.02" in body
    assert "rag_chat_queue_depth 3.0" in body
    assert "rag_library_queue_oldest_seconds 80.0" in body
    assert "rag_queue_scrape_success 1.0" in body
    assert "accepted_at, completed_at" in metrics.DURATIONS_QUERY
    assert "state='delivered' AND kind='answer'" in metrics.DURATIONS_QUERY


def test_failed_sql_does_not_claim_a_zero_queue_or_disclose_the_error():
    body = metrics.collect_metrics(lambda: Connection(fail=True)).decode()
    assert "rag_queue_scrape_success 0.0" in body
    assert "rag_chat_queue_depth" not in body
    assert "sensitive" not in body


def test_empty_success_window_and_bounded_sampling():
    empty = metrics.collect_metrics(lambda: Connection()).decode()
    assert "rag_question_duration_p95_seconds 0.0" in empty
    assert "rag_question_duration_sample_count 0.0" in empty
    assert "rag_queue_scrape_success 1.0" in empty
    large = metrics.collect_metrics(lambda: Connection(range(5001))).decode()
    assert "rag_question_duration_sample_count 5000.0" in large
    assert "rag_question_duration_samples_truncated 1.0" in large
