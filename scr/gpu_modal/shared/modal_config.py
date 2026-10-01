"""Shared validated Modal Server capacity configuration."""

from dataclasses import asdict, dataclass
import math
import os
from typing import Mapping


@dataclass(frozen=True)
class HttpServiceConfig:
    gpu: str = "L4"
    cpu: float = 4.0
    memory: int = 16_384
    min_containers: int = 0
    max_containers: int = 2
    buffer_containers: int = 0
    target_concurrency: int = 1
    scaledown_window: int = 120
    startup_timeout: int = 600
    exit_grace_period: int = 120
    routing_region: str = ""

    def __post_init__(self) -> None:
        if not self.gpu.strip() or (":" in self.gpu and self.gpu.rsplit(":", 1)[1] != "1"):
            raise ValueError("GPU must name exactly one GPU")
        if not math.isfinite(self.cpu) or self.cpu <= 0:
            raise ValueError("CPU must be a positive finite number")
        for field in ("memory", "max_containers", "target_concurrency", "startup_timeout"):
            if getattr(self, field) < 1:
                raise ValueError(f"{field} must be positive")
        for field in ("min_containers", "buffer_containers", "exit_grace_period"):
            if getattr(self, field) < 0:
                raise ValueError(f"{field} must be nonnegative")
        if self.min_containers > self.max_containers or self.buffer_containers > self.max_containers:
            raise ValueError("container minimum and buffer cannot exceed max_containers")
        if not 2 <= self.scaledown_window <= 1_200:
            raise ValueError("scaledown_window must be between 2 and 1200 seconds")
        if not 0 <= self.exit_grace_period <= 3_600:
            raise ValueError("exit_grace_period must be between 0 and 3600 seconds")

    @classmethod
    def from_env(cls, prefix: str, env: Mapping[str, str] | None = None) -> "HttpServiceConfig":
        source = os.environ if env is None else env
        values: dict[str, object] = {}
        for name, default in asdict(cls()).items():
            raw = source.get(f"{prefix}_{name.upper()}", "").strip()
            if raw:
                try:
                    values[name] = type(default)(raw)
                except ValueError as error:
                    raise ValueError(f"Invalid {prefix}_{name.upper()}: expected {type(default).__name__}") from error
        return cls(**values)

    def environment(self, prefix: str) -> dict[str, str]:
        return {f"{prefix}_{key.upper()}": str(value) for key, value in asdict(self).items()}

    def server_options(self) -> dict[str, object]:
        options: dict[str, object] = {key: getattr(self, key) for key in (
            "gpu", "cpu", "memory", "min_containers", "max_containers", "buffer_containers",
            "target_concurrency", "scaledown_window", "startup_timeout", "exit_grace_period",
        )}
        options["unauthenticated"] = False
        if self.routing_region:
            options["routing_region"] = self.routing_region
        return options
