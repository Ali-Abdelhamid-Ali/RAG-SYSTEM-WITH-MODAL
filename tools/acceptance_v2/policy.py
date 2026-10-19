"""Exercise the real gateway config validator without starting any service."""
from __future__ import annotations

import os
from dataclasses import replace

from scr.gpu_modal.gateway.config import GatewaySettings
from scr.gpu_modal.manifest import load_manifest


def egress_dry_run(manifest_path):
    manifest = load_manifest(manifest_path)
    manifest.require_ready()
    settings = GatewaySettings(api_key="", modal_proxy_token="", medmo_url=manifest.modal_url,
        embedding_url="https://retrieval", reranker_url="https://retrieval")
    previous = os.environ.get("ASSISTANT_MODAL_MANIFEST")
    previous_profile = os.environ.get("ASSISTANT_MODAL_PROFILE")
    try:
        # validate_egress loads this same approved manifest. No network client,
        # server, API key, model loading or live configuration is involved.
        os.environ["ASSISTANT_MODAL_MANIFEST"] = str(manifest_path)
        os.environ["ASSISTANT_MODAL_PROFILE"] = "production"
        settings.validate_egress()  # positive control prevents vacuous refusal
        try:
            replace(settings, medmo_url="https://api.openai.com/v1").validate_egress()
        except ValueError:
            return True
        return False
    finally:
        for key, value in (("ASSISTANT_MODAL_MANIFEST", previous), ("ASSISTANT_MODAL_PROFILE", previous_profile)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
