"""Production gateway composition, isolated to Host3 SQL and sealing keys."""
from __future__ import annotations

import os

from contracts.assistant_v2.models import Binding, GenerationProvenance, PromptManifest, StagePermit
from scr.DB.database import create_session_factory
from scr.exchange.results import SqlResultSealer
from scr.gpu_modal.gateway.app import create_app as gateway_app
from scr.permits.service import PermitService
from scr.shared.secret_keys import load_keys


class GatewayPermitAdapter:
    """Normalize the independently packaged gateway's wire types before SQL CAS."""
    def __init__(self, service):
        self.service = service

    def consume(self, permit, *, binding, stage, dependency_hash, now_ms):
        return self.service.consume(StagePermit.model_validate(permit.model_dump(mode="json")),
            binding=Binding.model_validate(binding.model_dump(mode="json")), stage=stage,
            dependency_hash=dependency_hash, now_ms=now_ms)


class GatewaySealingAdapter:
    def __init__(self, service):
        self.service = service

    def seal(self, *, result_id, manifest, plaintext, now_ms, provenance=None):
        return self.service.seal(result_id=result_id, manifest=PromptManifest.model_validate(manifest.model_dump(mode="json")),
                                 plaintext=plaintext, now_ms=now_ms,
                                 provenance=GenerationProvenance.model_validate(provenance.model_dump(mode="json")) if provenance else None)


def create_app():
    sessions = create_session_factory()
    try:
        keys = load_keys(os.environ["ASSISTANT_RESULT_SEALING_KEY_FILE"])
        app = gateway_app(permit_consumer=GatewayPermitAdapter(PermitService(sessions)),
                          result_sealer=GatewaySealingAdapter(SqlResultSealer(sessions, keys)))
    except Exception:
        sessions.kw["bind"].dispose()
        raise
    app.state.assistant_sessions = sessions
    app.state.assistant_close = sessions.kw["bind"].dispose
    return app
