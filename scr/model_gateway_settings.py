"""The model-gateway settings every model caller shares, declared once (§11).

Every model provider (dense and hybrid embedding, rerank, query rewrite, chat)
reaches models only through ``MODEL_GATEWAY_URL``, and every chat-shaped call
names the served model ``MEDMO_SERVED_MODEL_NAME``.  Before this module each
caller read both variables itself and retyped the default model name.  The
variable names, the default and the one reader now live here; callers take the
value as an argument and fall back to ``ModelGatewaySettings.from_environment``
only when their composition root passed none.

This module is platform: it imports nothing first-party and reads no secret
(``MODEL_GATEWAY_API_KEY`` stays with each caller's own request signing).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

__all__ = [
    "DEFAULT_SERVED_MODEL_NAME",
    "MODEL_GATEWAY_URL_VARIABLE",
    "SERVED_MODEL_NAME_VARIABLE",
    "ModelGatewaySettings",
]

MODEL_GATEWAY_URL_VARIABLE = "MODEL_GATEWAY_URL"
SERVED_MODEL_NAME_VARIABLE = "MEDMO_SERVED_MODEL_NAME"
#: The served model name when the deployment names none.
DEFAULT_SERVED_MODEL_NAME = "medmo-8b-fp8"


@dataclass(frozen=True, slots=True)
class ModelGatewaySettings:
    """Where models are reached and which served model a chat call names.

    ``url`` is stripped and loses any trailing ``/``; an unset variable is the
    empty string, which each caller's own ``validate_configuration`` refuses
    (unchanged behaviour).  ``served_model_name`` is stripped; an unset
    variable is ``DEFAULT_SERVED_MODEL_NAME`` and a blank one stays blank, so
    the callers' "is required" refusal still fires for an explicit blank.
    """

    url: str = ""
    served_model_name: str = DEFAULT_SERVED_MODEL_NAME

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ModelGatewaySettings":
        env = os.environ if environ is None else environ
        return cls(
            url=env.get(MODEL_GATEWAY_URL_VARIABLE, "").strip().rstrip("/"),
            served_model_name=env.get(SERVED_MODEL_NAME_VARIABLE, DEFAULT_SERVED_MODEL_NAME).strip(),
        )
