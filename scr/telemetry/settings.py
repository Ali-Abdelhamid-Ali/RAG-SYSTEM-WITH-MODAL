"""Typed OTLP configuration, read only by process composition roots."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Literal, Mapping
from urllib.parse import urlsplit

__all__ = ["OtelSettings"]


@dataclass(frozen=True, slots=True)
class OtelSettings:
    export: Literal["off", "otlp"] = "off"
    endpoint: str = field(default="http://otel-collector.monitoring.svc:4317", repr=False)
    service_name: str = "rag"
    sample_ratio: float = 1.0
    protocol: Literal["grpc", "http/protobuf"] = "grpc"
    max_queue_size: int = 2048
    max_export_batch_size: int = 512
    schedule_delay_ms: int = 5000
    export_timeout_ms: int = 30000

    def __post_init__(self) -> None:
        if self.export not in {"off", "otlp"} or self.protocol not in {"grpc", "http/protobuf"}:
            raise ValueError("Invalid OTLP mode or protocol")
        if not math.isfinite(self.sample_ratio) or not 0 <= self.sample_ratio <= 1:
            raise ValueError("RAG_OTEL_SAMPLE_RATIO must be between zero and one")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self.service_name):
            raise ValueError("Invalid OTEL_SERVICE_NAME")
        endpoint = urlsplit(self.endpoint)
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
            raise ValueError("Invalid OTLP endpoint")
        try:
            endpoint.port
        except ValueError:
            raise ValueError("Invalid OTLP port") from None
        if not 1 <= self.max_export_batch_size <= self.max_queue_size <= 65536:
            raise ValueError("Invalid OTLP queue or batch bound")
        if not 1 <= self.schedule_delay_ms <= 60000 or not 1 <= self.export_timeout_ms <= 120000:
            raise ValueError("Invalid OTLP delay or timeout")

    @classmethod
    def from_env(cls, environ: Mapping[str, str], *, service_name: str = "rag") -> OtelSettings:
        # Disabled means the pre-exporter startup path, even when unrelated
        # standard OTEL variables are present in the surrounding environment.
        if environ.get("RAG_OTEL_EXPORT", "off") == "off":
            return cls(service_name=service_name)
        endpoint = environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", cls().endpoint)
        protocol = environ.get("OTEL_EXPORTER_OTLP_PROTOCOL")
        try:
            if protocol is None:
                protocol = "http/protobuf" if urlsplit(endpoint).port == 4318 else "grpc"
            return cls(
                export=environ.get("RAG_OTEL_EXPORT", "off"),
                endpoint=endpoint,
                service_name=environ.get("OTEL_SERVICE_NAME", service_name),
                sample_ratio=float(environ.get("RAG_OTEL_SAMPLE_RATIO", "1.0")),
                protocol=protocol,
                max_queue_size=int(environ.get("RAG_OTEL_MAX_QUEUE_SIZE", "2048")),
                max_export_batch_size=int(environ.get("RAG_OTEL_MAX_EXPORT_BATCH_SIZE", "512")),
                schedule_delay_ms=int(environ.get("RAG_OTEL_SCHEDULE_DELAY_MS", "5000")),
                export_timeout_ms=int(environ.get("RAG_OTEL_EXPORT_TIMEOUT_MS", "30000")),
            )
        except (TypeError, ValueError):
            raise ValueError("Invalid OTLP settings") from None
