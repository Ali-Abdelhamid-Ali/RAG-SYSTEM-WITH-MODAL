"""Every ``log_metric`` call in ``scr`` names a registered event, stage and field.

Plan 2026-11-10 (phase 1): an unregistered name never failed loudly; the line
turned into ``unknown`` or silently lost the field.  This scan keeps the code
and ``scr/observability.py`` in step.
"""
from __future__ import annotations

import ast
from pathlib import Path

from scr import observability

_ROOT = Path(__file__).resolve().parents[2] / "scr"


def _log_metric_calls():
    for path in sorted(_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "log_metric" and node.args and isinstance(node.args[0], ast.Constant):
                yield path.relative_to(_ROOT.parent), node


def test_every_log_metric_name_is_registered() -> None:
    problems: list[str] = []
    for path, node in _log_metric_calls():
        event = node.args[0].value
        if event not in observability._EVENTS:
            problems.append(f"{path}:{node.lineno} event {event!r}")
        for keyword in node.keywords:
            if keyword.arg is None:
                continue
            if keyword.arg not in observability._SAFE_FIELDS:
                problems.append(f"{path}:{node.lineno} field {keyword.arg!r}")
            if keyword.arg == "stage" and isinstance(keyword.value, ast.Constant):
                if keyword.value.value not in observability._STAGES:
                    problems.append(f"{path}:{node.lineno} stage {keyword.value.value!r}")
    assert problems == []


def test_every_dispatcher_job_phase_is_registered() -> None:
    from scr.integrations import raven_job_service

    assert raven_job_service._SAFE_JOB_PHASES <= observability._FINITE_VALUES["job_phase"]


def test_worker_failure_stages_survive_safe_payload_filtering() -> None:
    for stage in ("lease_release", "claimed_worker"):
        payload = observability._safe_payload("stage_failure", {"stage": stage, "error_class": "RuntimeError"})
        assert payload == {"event": "stage_failure", "stage": stage, "error_class": "RuntimeError"}
