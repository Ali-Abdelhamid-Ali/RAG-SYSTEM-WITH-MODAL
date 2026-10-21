"""Clean, private SGLang initialization for Modal GPU snapshots (opt-in only).

See README.md for the exact SDK APIs and compatibility/acceptance limits.
No HTTP transport, student request, credential loader or execution state lives
here. SGLang's administrative memory endpoints stay on loopback.
"""
from __future__ import annotations

import os
import resource
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from scr.gpu_modal.query_path_inference.generation_http import child_environment, generation_command
from scr.gpu_modal.query_path_inference.runtime import default_query_model_paths
from scr.gpu_modal.query_path_inference.startup_timeline import mark
from scr.gpu_modal.query_path_inference.vision_contract import prepare_vision_overlay
from scr.gpu_modal.shared.model_files import verify_model_content
from scr.gpu_modal.shared.server_process import stop_server_process, wait_for_server


class SnapshotEngine:
    def __init__(self, manifest, settings):
        self.manifest = manifest
        self.settings = settings
        self.process = None
        self.directory = None

    def prepare(self) -> None:
        # Reject misplaced application credentials rather than merely filtering
        # the child's env: Modal snapshots the parent memory/environment too.
        forbidden = ('MODAL_PROXY_', 'GATEWAY_', 'FRAPPE_', 'RAVEN_', 'ASSISTANT_EXECUTION_')
        if any(key.startswith(forbidden) or key in {'MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET',
                'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'MEDMO_SERVER_URL',
                'ASSISTANT_GENERATION_ENGINE_PID'} for key in os.environ):
            raise ValueError('application credentials/runtime wiring cannot enter a model snapshot')
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        mark('snapshot_prepare_begin')
        deadline = time.monotonic() + self.manifest.startup_timeout
        paths = default_query_model_paths()
        verify_model_content(paths.medmo_model, Path(__file__).with_name('medmo_content_manifest.json'),
            expected_sha256=self.manifest.content_manifest_sha256, deadline=deadline)
        self.directory = Path(tempfile.mkdtemp(prefix='generation-snapshot-'))
        try:
            overlay = self.directory / 'model'
            overlay.mkdir()
            prepare_vision_overlay(paths.medmo_model, overlay)
            command = generation_command(self.settings, overlay)
            command += ['--enable-memory-saver', '--enable-weights-cpu-backup']
            self.process = subprocess.Popen(command, start_new_session=True,
                env={**child_environment(str(self.directory)), 'TORCHINDUCTOR_COMPILE_THREADS': '1'},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait_for_server(self.process, 8000, self._remaining(deadline), engine='generation')
            # Internal startup warmup only, no university/user prompts. Offload
            # weights and discard empty KV/graphs following Modal's example.
            self._memory('release', deadline)
            mark('snapshot_prepared')
        except BaseException:
            self.close()
            raise

    def resume(self, manifest, *, deadline: float) -> None:
        # Policy is mounted independently from the image. Refuse reuse if it
        # changed; Volume changes alone do NOT invalidate a Modal snapshot.
        if manifest != self.manifest or self.process is None or self.process.poll() is not None:
            raise ValueError('snapshot deployment identity or engine changed')
        self._memory('resume', deadline)
        wait_for_server(self.process, 8000, self._remaining(deadline), engine='generation')
        mark('snapshot_engine_ready')

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('generation snapshot startup deadline exceeded')
        return remaining

    def _memory(self, action: str, deadline: float) -> None:
        try:
            # Short-lived clients/connections are closed before capture.
            with httpx.Client(trust_env=False, follow_redirects=False) as client:
                response = client.post(f'http://127.0.0.1:8000/{action}_memory_occupation',
                    json={}, timeout=self._remaining(deadline))
                if response.status_code != 200:
                    raise RuntimeError('generation snapshot memory transition failed')
        except httpx.HTTPError:
            raise RuntimeError('generation snapshot memory transition failed') from None

    def close(self) -> None:
        stop_server_process(self.process)
        self.process = None
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None
