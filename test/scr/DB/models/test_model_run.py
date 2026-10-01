"""Mirrors `scr/DB/models/model_run.py` telemetry shape."""
from scr.DB.models.model_run import ModelRun


def test_model_run_keeps_native_lineage_and_unknown_usage_columns() -> None:
    assert {"prompt_messages", "request_parameters", "input_tokens", "output_tokens", "total_tokens", "finish_reason", "raven_source_revision"} <= set(ModelRun.__table__.c.keys())
