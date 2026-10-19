"""``scr/routes/schemes/process.py``: the durable job-status contract."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.routes.schemes.process import ProcessStatusResponse


def test_process_status_requires_its_subject_and_leaves_error_code_unset_by_default() -> None:
    body = {"job_id": "j-1", "status": "pending", "subject_id": "s-1", "subject_type": "version"}
    assert ProcessStatusResponse.model_validate(body).error_code is None
    for missing in body:
        with pytest.raises(ValidationError):
            ProcessStatusResponse.model_validate({key: value for key, value in body.items() if key != missing})
