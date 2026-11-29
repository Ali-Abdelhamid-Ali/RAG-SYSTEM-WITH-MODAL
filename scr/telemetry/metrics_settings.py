"""Freeze the metrics storage mode before importing prometheus_client."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True, slots=True)
class MetricsSettings:
    multiproc_dir: Path | None = None
    bind_retry_seconds: float = 2.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> MetricsSettings:
        directory = environ.get('RAG_METRICS_MULTIPROC_DIR', '')
        if not directory:
            settings = cls()
        else:
            path = Path(directory)
            if not path.is_absolute() or not path.is_dir():
                raise ValueError('RAG_METRICS_MULTIPROC_DIR must be an existing absolute directory')
            try:
                retry = float(environ.get('RAG_METRICS_BIND_RETRY_SECONDS', '2'))
            except ValueError:
                raise ValueError('Invalid RAG_METRICS_BIND_RETRY_SECONDS') from None
            if not math.isfinite(retry) or not .01 <= retry <= 300:
                raise ValueError('RAG_METRICS_BIND_RETRY_SECONDS must be between 0.01 and 300')
            settings = cls(path.resolve(), retry)
        settings.validate_environment(environ)
        return settings

    def validate_environment(self, environ: Mapping[str, str]) -> None:
        """The client checks key presence, even for an empty standard variable."""
        configured = environ.get('RAG_METRICS_MULTIPROC_DIR', '')
        if (Path(configured).resolve() if configured else None) != self.multiproc_dir:
            raise ValueError('RAG_METRICS_MULTIPROC_DIR changed after initialization; restart the process')
        if self.multiproc_dir is None:
            if 'PROMETHEUS_MULTIPROC_DIR' in environ or 'prometheus_multiproc_dir' in environ:
                raise ValueError('PROMETHEUS_MULTIPROC_DIR requires RAG_METRICS_MULTIPROC_DIR before Python starts')
            return
        standard = environ.get('PROMETHEUS_MULTIPROC_DIR', '')
        if not standard or not Path(standard).is_absolute() or Path(standard).resolve() != self.multiproc_dir:
            raise ValueError('PROMETHEUS_MULTIPROC_DIR must match RAG_METRICS_MULTIPROC_DIR before Python starts')
        legacy = environ.get('prometheus_multiproc_dir')
        if legacy is not None and (not legacy or Path(legacy).resolve() != self.multiproc_dir):
            raise ValueError('Conflicting legacy prometheus_multiproc_dir')


# Import this module before prometheus_client: its ValueClass is chosen once.
METRICS_SETTINGS = MetricsSettings.from_env(os.environ)
