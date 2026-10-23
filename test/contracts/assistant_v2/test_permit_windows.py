"""Every shipped reader enforces the declared stage-specific TTL ceilings."""
import importlib.util
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from contracts.assistant_v2.models import OPERATION_PERMIT_TTL_MS, RUNNER_PERMIT_TTL_MS, StagePermit

ROOT = Path(__file__).resolve().parents[3]


def mirror(path):
    spec = importlib.util.spec_from_file_location('permit_mirror', ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.StagePermit.model_rebuild(_types_namespace=vars(module))
    assert module.RUNNER_PERMIT_TTL_MS == RUNNER_PERMIT_TTL_MS
    assert module.OPERATION_PERMIT_TTL_MS == OPERATION_PERMIT_TTL_MS
    return module.StagePermit


MODELS = [StagePermit, mirror('bridge/raven_chat_bridge/v2_models.py'), mirror('scr/gpu_modal/gateway/assistant_v2.py')]
BASE = next(v['value'] for v in json.loads((ROOT / 'contracts/assistant_v2/vectors/valid.json').read_text())
            if v['schema'] == 'stage_permit')


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('stage,consumer,limit', [('scope', 'runner', RUNNER_PERMIT_TTL_MS),
    ('text-rerank', 'runner', RUNNER_PERMIT_TTL_MS), ('generation', 'gateway', OPERATION_PERMIT_TTL_MS),
    ('delivery', 'bridge', OPERATION_PERMIT_TTL_MS), ('view', 'bridge', OPERATION_PERMIT_TTL_MS)])
def test_stage_ttl_ceiling_validates_in_all_readers(model, stage, consumer, limit):
    record = {**BASE, 'stage': stage, 'consumer': consumer, 'start_before_ms': BASE['issued_at_ms'] + limit}
    assert model.model_validate(record).start_before_ms - BASE['issued_at_ms'] == limit
    for window in [0, -1, limit + 1]:
        with pytest.raises(ValidationError):
            model.model_validate({**record, 'start_before_ms': BASE['issued_at_ms'] + window})
