"""SDK control plane plus an authenticated, bounded readiness-only HTTP probe."""
from __future__ import annotations

from pathlib import Path

import httpx

from scr.gpu_modal.manifest import DeploymentManifest

from .contract import ServiceHours
from .state import drain_evidence


class ModalCapacity:
    def __init__(self, manifest: DeploymentManifest, *, workspace: str, environment: str,
                 proxy_token_file: Path, drain_file: Path, drain_grace_seconds: int,
                 hours: ServiceHours | None = None) -> None:
        manifest.require_ready(workspace=workspace)
        if (manifest.profile != 'production' or not environment
                or manifest.scaledown_window != 600):
            raise ValueError('schedule requires production Server, explicit environment and scaledown600')
        self.validate_contract(manifest, hours or ServiceHours())
        import modal  # noqa: PLC0415 -- SDK is absent from the gateway image

        active_workspace = modal.Workspace.from_context()
        active_workspace.hydrate()
        manifest.require_ready(workspace=active_workspace.name)
        self.server = modal.Server.from_name(manifest.app_name, manifest.server_class, environment_name=environment)
        if self.server.get_url() != manifest.modal_url:
            raise ValueError('resolved Server URL differs from approved deployment')
        self.manifest = manifest
        self.proxy_token_file = proxy_token_file
        self.drain_file = drain_file
        self.drain_grace_seconds = drain_grace_seconds

    @staticmethod
    def validate_contract(manifest: DeploymentManifest, hours: ServiceHours) -> None:
        if (manifest.target_concurrency, manifest.max_concurrency) != (hours.target_concurrency, hours.max_concurrency):
            raise ValueError('schedule concurrency differs from approved deployment')

    def minimum(self) -> int:
        settings = self.server.autoscaler.settings()
        if (settings.max_containers, settings.buffer_containers, settings.target_concurrency,
                settings.scaledown_window) != (
                self.manifest.max_containers, self.manifest.buffer_containers, self.manifest.target_concurrency, 600):
            raise ValueError('live Server autoscaler differs from approved manifest')
        return settings.min_containers

    def scale(self, minimum: int) -> None:
        if minimum not in (0, 1):
            raise ValueError('schedule permits only min0/min1')
        self.server.autoscaler.update(min_containers=minimum, scaledown_window=600)

    def ready(self) -> bool:
        token = self.proxy_token_file.read_text().strip()
        if not token or '\n' in token or '\r' in token:
            raise ValueError('invalid proxy token file')
        try:
            # This is never called in closed hours. No redirects, inference
            # inputs, periodic off-hours canaries, environment proxy or logs.
            with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
                response = client.get(self.manifest.modal_url + '/health',
                                      headers={'Authorization': 'Bearer ' + token, 'Cache-Control': 'no-store'})
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    def drained(self, closed_since: float, now: float) -> bool:
        return drain_evidence(self.drain_file, closed_since, now, self.drain_grace_seconds)
