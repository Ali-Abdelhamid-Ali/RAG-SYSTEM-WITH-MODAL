"""Bounded MedMo client that communicates only with the model gateway."""

from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
import hmac
import json
import math
import os
import secrets
import threading
import time
from typing import Callable

import httpx

from scr.helper import MAX_IMAGE_BYTES, MEDMO_DEFAULT_MAX_NEW_TOKENS
from scr.integrations.model_telemetry import (
    InputAttachmentSnapshot,
    ModelInvocation,
    ModelInvocationFinish,
    PromptMessageSnapshot,
    ProviderUsage,
    RequestParametersSnapshot,
)
from scr.observability import log_metric
from scr.stores.llm.prompts import MEDMO_SYSTEM_PROMPT
from scr.stores.llm.rag_telemetry import RagModelTelemetryAdapter, TrustedRagModelCall


class MedMoConfigurationError(RuntimeError):
    """Invalid gateway configuration; no inference was attempted."""


class MedMoRequestError(RuntimeError):
    """Inference failure with no credentials or prompt contents in its message."""


class MedMoBusyError(MedMoRequestError):
    """The gateway or backend admission limit was reached."""


class MedMoInputError(ValueError):
    """The serving engine rejected the prompt or multimodal input."""


class MedMoTelemetryUnavailable(MedMoRequestError):
    """Required pre-dispatch RAG telemetry could not be persisted."""


def _positive_setting(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        raise MedMoConfigurationError(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise MedMoConfigurationError(f"{name} must be a positive number")
    return value


def _image_mime_type(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("MedMo image must be PNG, JPEG, or WebP")


class MedMoModalClient:
    """Application-side OpenAI client; only the gateway owns Modal access."""

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        model_telemetry_adapter: RagModelTelemetryAdapter | None = None,
    ):
        self.gateway_url = os.getenv("MODEL_GATEWAY_URL", "").strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self.model_name = os.getenv("MEDMO_SERVED_MODEL_NAME", "medmo-8b-fp8").strip()
        self.salt_secret = os.getenv("MEDMO_CACHE_SALT_SECRET", "")
        self.request_timeout = _positive_setting("MEDMO_REQUEST_TIMEOUT_SECONDS", 660)
        self.read_timeout = _positive_setting("MEDMO_READ_TIMEOUT_SECONDS", 120)
        capacity = _positive_setting("MEDMO_MAX_INFLIGHT_REQUESTS", 8)
        if not capacity.is_integer():
            raise MedMoConfigurationError("MEDMO_MAX_INFLIGHT_REQUESTS must be an integer")
        self._slots = threading.BoundedSemaphore(int(capacity))
        self._model_telemetry_adapter = model_telemetry_adapter
        self._owns_http_client = http_client is None
        self._http = http_client or httpx.Client(
            follow_redirects=False,
            limits=httpx.Limits(max_connections=int(capacity), max_keepalive_connections=int(capacity)),
        )

    def validate_configuration(self) -> None:
        """Validate the gateway contract locally without opening a connection."""

        try:
            url = httpx.URL(self.gateway_url)
        except httpx.InvalidURL:
            raise MedMoConfigurationError("MODEL_GATEWAY_URL is invalid") from None
        # HTTP is accepted for a local loopback or Docker gateway in development;
        # production deployment policy chooses HTTPS at the gateway boundary.
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise MedMoConfigurationError("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")
        if not self.gateway_api_key or any(c in self.gateway_api_key for c in "\r\n"):
            raise MedMoConfigurationError("MODEL_GATEWAY_API_KEY is required")
        if len(self.salt_secret) < 32:
            raise MedMoConfigurationError("MEDMO_CACHE_SALT_SECRET must have at least 32 characters")
        if not self.model_name:
            raise MedMoConfigurationError("MEDMO_SERVED_MODEL_NAME is required")

    def close(self) -> None:
        if self._owns_http_client:
            self._http.close()

    def _identity_key(self, purpose: str, *values: str) -> str:
        payload = json.dumps([purpose, *values], ensure_ascii=False, separators=(",", ":"))
        return hmac.new(self.salt_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def predict(
        self,
        *,
        text: str | None,
        image_bytes: bytes | None = None,
        image_filename: str | None = None,
        user_id: str | None = None,
        chat_id: str | None = None,
        cache_epoch: str = "",
        max_new_tokens: int = MEDMO_DEFAULT_MAX_NEW_TOKENS,
        telemetry_call: TrustedRagModelCall | None = None,
        before_dispatch: Callable[[], bool] | None = None,
    ) -> str:
        self.validate_configuration()
        if type(max_new_tokens) is not int or not 1 <= max_new_tokens <= MEDMO_DEFAULT_MAX_NEW_TOKENS:
            raise ValueError("max_new_tokens is outside the configured output budget")
        if chat_id and not user_id:
            raise ValueError("A chat affinity key requires a trusted user identity")
        if image_bytes is not None:
            if len(image_bytes) > MAX_IMAGE_BYTES:
                raise ValueError("MedMo image exceeds MAX_IMAGE_BYTES")
            _image_mime_type(image_bytes)
        if not (text and text.strip()) and image_bytes is None:
            raise ValueError("MedMo requires text or an image")
        if self._model_telemetry_adapter is not None and telemetry_call is None:
            raise MedMoTelemetryUnavailable("RAG model telemetry requires a trusted persisted source")
        if telemetry_call is not None and self._model_telemetry_adapter is None:
            raise MedMoTelemetryUnavailable("RAG model telemetry adapter is not configured")
        if not self._slots.acquire(blocking=False):
            raise MedMoBusyError("MedMo request capacity is busy; retry later")
        try:
            return self._predict_gateway(
                text,
                image_bytes,
                image_filename,
                user_id,
                chat_id,
                cache_epoch,
                max_new_tokens,
                telemetry_call=telemetry_call,
                before_dispatch=before_dispatch,
            )
        finally:
            self._slots.release()

    def _predict_gateway(
        self,
        text: str | None,
        image_bytes: bytes | None,
        image_filename: str | None,
        user_id: str | None,
        chat_id: str | None,
        cache_epoch: str,
        max_new_tokens: int,
        *,
        telemetry_call: TrustedRagModelCall | None,
        before_dispatch: Callable[[], bool] | None,
    ) -> str:
        content: str | list[dict[str, object]] = text or ""
        attachment: InputAttachmentSnapshot | None = None
        if image_bytes is not None:
            mime_type = _image_mime_type(image_bytes)
            image_url = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
            content = [{"type": "text", "text": text or ""}, {"type": "image_url", "image_url": {"url": image_url}}]
            # Preserve only fixed safe metadata. User-controlled filenames and
            # image bytes are deliberately excluded from durable telemetry.
            attachment = InputAttachmentSnapshot(content_type=mime_type, name="attachment", byte_count=len(image_bytes))
        headers = {"Authorization": f"Bearer {self.gateway_api_key}"}
        if user_id and chat_id:
            # Kept for compatible gateway tracing/cache-affinity deployments.
            headers["Modal-Session-Id"] = self._identity_key("chat", user_id, chat_id, cache_epoch)
        body = {
            "model": self.model_name,
            "messages": [{"role": "system", "content": MEDMO_SYSTEM_PROMPT}, {"role": "user", "content": content}],
            "max_tokens": max_new_tokens,
            "cache_salt": self._identity_key("user", user_id) if user_id else secrets.token_hex(32),
        }
        invocation: ModelInvocation | None = None
        if telemetry_call is not None:
            invocation = ModelInvocation(
                run_id=telemetry_call.run_id,
                chat_id=telemetry_call.chat_id,
                kind="answer",
                configured_model=self.model_name,
                owner=telemetry_call.owner,
                provider="gateway",
                logical_request_id=telemetry_call.logical_request_id,
                triggering_message_id=telemetry_call.question_message_id,
                prompt_messages=(
                    PromptMessageSnapshot(role="system", content=MEDMO_SYSTEM_PROMPT),
                    # This exactly records the text component sent alongside an
                    # image, while ``input_attachment`` describes the binary.
                    PromptMessageSnapshot(role="user", content=text or ""),
                ),
                request_parameters=RequestParametersSnapshot(model=self.model_name, max_tokens=max_new_tokens),
                input_attachment=attachment,
            )
            headers["X-Request-ID"] = str(invocation.run_id)
            if not self._model_telemetry_adapter or not self._model_telemetry_adapter.start(invocation):
                raise MedMoTelemetryUnavailable("RAG model telemetry is unavailable before dispatch")
            if before_dispatch is not None:
                try:
                    retrieval_recorded = before_dispatch()
                except Exception as error:
                    self._finish_telemetry(
                        invocation,
                        outcome="failed",
                        latency_ms=0,
                        failure_kind="retrieval_analytics_unavailable",
                    )
                    raise MedMoTelemetryUnavailable("RAG retrieval telemetry is unavailable before dispatch") from error
                if retrieval_recorded is not True:
                    self._finish_telemetry(
                        invocation,
                        outcome="failed",
                        latency_ms=0,
                        failure_kind="retrieval_analytics_unavailable",
                    )
                    raise MedMoTelemetryUnavailable("RAG retrieval telemetry is unavailable before dispatch")

        started = time.monotonic()
        try:
            response = self._http.post(
                f"{self.gateway_url}/v1/chat/completions",
                json=body,
                headers=headers,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    min(self.read_timeout, self.request_timeout),
                    connect=min(10, self.request_timeout),
                    pool=min(1, self.request_timeout),
                ),
            )
        except httpx.TimeoutException as error:
            self._finish_telemetry(invocation, outcome="uncertain", latency_ms=_elapsed_ms(started), failure_kind="timeout")
            raise MedMoRequestError("MedMo gateway request timed out") from error
        except httpx.HTTPError as error:
            self._finish_telemetry(invocation, outcome="uncertain", latency_ms=_elapsed_ms(started), failure_kind="network_error")
            raise MedMoRequestError("MedMo gateway is unreachable") from error

        status = response.status_code
        gateway_request_id = response.headers.get("X-Request-ID") or (str(invocation.run_id) if invocation else None)
        if status != 200:
            not_dispatched = response.headers.get("X-RAG-Dispatch-State") == "not-dispatched"
            response.close()
            if status in {429, 503} and not_dispatched:
                self._finish_telemetry(
                    invocation,
                    outcome="failed",
                    latency_ms=_elapsed_ms(started),
                    upstream_http_status=status,
                    gateway_request_id=gateway_request_id,
                    failure_kind="gateway_admission_rejected",
                )
                raise MedMoBusyError("MedMo gateway is busy before dispatch")
            if status >= 500:
                self._finish_telemetry(
                    invocation,
                    outcome="uncertain",
                    latency_ms=_elapsed_ms(started),
                    upstream_http_status=status,
                    gateway_request_id=gateway_request_id,
                    failure_kind="upstream_5xx",
                )
                raise MedMoRequestError(f"MedMo gateway request failed with status {status}")
            self._finish_telemetry(
                invocation,
                outcome="failed",
                latency_ms=_elapsed_ms(started),
                upstream_http_status=status,
                gateway_request_id=gateway_request_id,
                failure_kind="gateway_http_error",
            )
            if status == 400:
                raise MedMoInputError("MedMo rejected the input; reduce the context or image size")
            raise MedMoRequestError(f"MedMo gateway request failed with status {status}")

        result: dict[str, object] | None = None
        usage = ProviderUsage()
        returned_model: str | None = None
        finish_reason: str | None = None
        try:
            raw = response.json()
            if not isinstance(raw, dict):
                raise ValueError("response must be an object")
            result = raw
            usage = _provider_usage(raw)
            returned = raw.get("model")
            returned_model = returned if isinstance(returned, str) and len(returned) <= 255 else None
            choices = raw.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = choice.get("message") if isinstance(choice, dict) else None
            answer = message.get("content") if isinstance(message, dict) else None
            reason = choice.get("finish_reason") if isinstance(choice, dict) else None
            finish_reason = reason if isinstance(reason, str) and len(reason) <= 64 else None
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("no text answer")
        except (ValueError, KeyError, IndexError, TypeError) as error:
            self._finish_telemetry(
                invocation,
                outcome="failed",
                latency_ms=_elapsed_ms(started),
                upstream_http_status=status,
                gateway_request_id=gateway_request_id,
                returned_model=returned_model,
                finish_reason=finish_reason,
                usage=usage,
                failure_kind="invalid_provider_response",
            )
            raise MedMoRequestError("MedMo gateway response contains no valid text answer") from error
        finally:
            response.close()

        self._finish_telemetry(
            invocation,
            outcome="succeeded",
            latency_ms=_elapsed_ms(started),
            upstream_http_status=status,
            gateway_request_id=gateway_request_id,
            returned_model=returned_model,
            finish_reason=finish_reason,
            usage=usage,
        )
        log_metric(
            "medmo_gateway",
            duration_ms=_elapsed_ms(started),
            attempts=1,
            **{
                key: value
                for key, value in {
                    "prompt_tokens": usage.input_tokens,
                    "completion_tokens": usage.output_tokens,
                    "cached_tokens": usage.cached_tokens,
                }.items()
                if value is not None
            },
        )
        return answer

    def _finish_telemetry(
        self,
        invocation: ModelInvocation | None,
        *,
        outcome: str,
        latency_ms: int,
        upstream_http_status: int | None = None,
        gateway_request_id: str | None = None,
        failure_kind: str | None = None,
        returned_model: str | None = None,
        finish_reason: str | None = None,
        usage: ProviderUsage = ProviderUsage(),
    ) -> None:
        if invocation is None or self._model_telemetry_adapter is None:
            return
        self._model_telemetry_adapter.finish(
            invocation,
            ModelInvocationFinish(
                outcome=outcome,  # type: ignore[arg-type]
                latency_ms=latency_ms,
                upstream_http_status=upstream_http_status,
                gateway_request_id=gateway_request_id,
                failure_kind=failure_kind,
                returned_model=returned_model,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )

    def image_to_text(self, *, image_bytes: bytes, filename: str) -> str:
        return self.predict(
            text=("Extract visible text and write a concise factual description of this uploaded image for document retrieval. "
                  "Do not diagnose, infer patient identity, or provide treatment advice."),
            image_bytes=image_bytes, image_filename=filename,
        )


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _provider_usage(result: dict[str, object]) -> ProviderUsage:
    usage = result.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}

    def value(mapping: dict[str, object], key: str) -> int | None:
        candidate = mapping.get(key)
        return candidate if type(candidate) is int and candidate >= 0 else None

    return ProviderUsage(
        input_tokens=value(usage, "prompt_tokens"),
        output_tokens=value(usage, "completion_tokens"),
        total_tokens=value(usage, "total_tokens"),
        cached_tokens=value(details, "cached_tokens"),
        usage_source="upstream_reported" if usage else None,
    )


@lru_cache(maxsize=1)
def get_medmo_client() -> MedMoModalClient:
    return MedMoModalClient()
