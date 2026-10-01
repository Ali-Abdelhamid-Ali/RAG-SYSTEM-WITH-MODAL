"""MedMO-specific SGLang and Modal configuration."""

from dataclasses import asdict, dataclass
import math
import os
from typing import Mapping

MODEL_PATH = "/weights/MedMO-8B-FP8"
SERVED_MODEL_NAME = "medmo-8b-fp8"
PORT = 8000


@dataclass(frozen=True)
class MedMoServingConfig:
    gpu: str = "L40S"
    cpu: float = 8.0
    memory: int = 32_768
    min_containers: int = 0
    max_containers: int = 2
    buffer_containers: int = 0
    target_concurrency: int = 1
    max_running_requests: int = 2
    context_length: int = 24_576
    mem_fraction_static: float = 0.85
    scaledown_window: int = 120
    startup_timeout: int = 600
    exit_grace_period: int = 120
    prefix_caching: bool = True
    disable_cuda_graph: bool = True
    routing_region: str = ""

    def __post_init__(self) -> None:
        for field in ("min_containers", "buffer_containers", "exit_grace_period"):
            if getattr(self, field) < 0:
                raise ValueError(f"MEDMO_{field.upper()} must be nonnegative")
        for field in ("memory", "max_containers", "target_concurrency", "max_running_requests", "context_length", "startup_timeout"):
            if getattr(self, field) < 1:
                raise ValueError(f"MEDMO_{field.upper()} must be positive")
        if not math.isfinite(self.cpu) or self.cpu <= 0:
            raise ValueError("MEDMO_CPU must be a positive finite number")
        if self.min_containers > self.max_containers or self.buffer_containers > self.max_containers:
            raise ValueError("MEDMO container minimum and buffer cannot exceed max_containers")
        if self.target_concurrency > self.max_running_requests:
            raise ValueError("MEDMO_TARGET_CONCURRENCY cannot exceed MEDMO_MAX_RUNNING_REQUESTS")
        if not math.isfinite(self.mem_fraction_static) or not 0 < self.mem_fraction_static < 1:
            raise ValueError("MEDMO_MEM_FRACTION_STATIC must be between 0 and 1, exclusive")
        if not 2 <= self.scaledown_window <= 1_200:
            raise ValueError("MEDMO_SCALEDOWN_WINDOW must be between 2 and 1200 seconds")
        if self.exit_grace_period > 3_600:
            raise ValueError("MEDMO_EXIT_GRACE_PERIOD cannot exceed 3600 seconds")
        if not self.gpu.strip() or (":" in self.gpu and self.gpu.rsplit(":", 1)[1] != "1"):
            raise ValueError("MEDMO_GPU must name exactly one GPU")
        if self.routing_region and self.routing_region not in {"us-east", "us-west", "ca-central", "eu-west", "ap-south", "ap-southeast-2"}:
            raise ValueError("MEDMO_ROUTING_REGION is not a supported Modal Server routing region")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "MedMoServingConfig":
        source = os.environ if env is None else env
        values: dict[str, object] = {}
        for name, default in asdict(cls()).items():
            raw = source.get(f"MEDMO_{name.upper()}", "").strip()
            if not raw:
                continue
            try:
                if isinstance(default, bool):
                    if raw.lower() not in {"true", "false", "1", "0"}:
                        raise ValueError
                    values[name] = raw.lower() in {"true", "1"}
                else:
                    values[name] = type(default)(raw)
            except ValueError as error:
                raise ValueError(f"Invalid MEDMO_{name.upper()}: expected {type(default).__name__}") from error
        return cls(**values)

    def environment(self) -> dict[str, str]:
        return {f"MEDMO_{key.upper()}": str(value).lower() if isinstance(value, bool) else str(value) for key, value in asdict(self).items()}

    def server_options(self) -> dict[str, object]:
        options = {key: getattr(self, key) for key in (
            "gpu", "cpu", "memory", "min_containers", "max_containers", "buffer_containers",
            "target_concurrency", "scaledown_window", "startup_timeout", "exit_grace_period",
        )}
        options["unauthenticated"] = False
        if self.routing_region:
            options["routing_region"] = self.routing_region
        return options

    def sglang_command(self) -> list[str]:
        command = [
            "sglang", "serve", "--model-path", MODEL_PATH, "--served-model-name", SERVED_MODEL_NAME,
            "--host", "0.0.0.0", "--port", str(PORT), "--context-length", str(self.context_length),
            "--max-running-requests", str(self.max_running_requests), "--mem-fraction-static", str(self.mem_fraction_static),
            "--enable-multimodal", "--enable-cache-report",
        ]
        if not self.prefix_caching:
            command.append("--disable-radix-cache")
        if self.disable_cuda_graph:
            command.append("--disable-cuda-graph")
        return command
