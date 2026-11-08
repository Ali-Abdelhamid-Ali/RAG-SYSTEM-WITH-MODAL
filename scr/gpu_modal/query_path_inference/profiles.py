"""The tracked deploy profiles of the query-path GPU app (plan 2026-11-08, phase 5A).

Before this, the production GPU class lived only on the deploy command line
(``RAG_QUERY_MODAL_GPU=L40S``); a deploy that forgot it fell back to the code
default L4, the GPU that ran out of capacity on 2026-11-01.  A profile names
``QueryPathSettings`` fields and their deploy values; ``prepare2`` applies one
(``--profile``, default ``production``) and refuses a conflicting value given
in the environment instead of silently overriding it.  A measured change to
a serving setting (KV dtype, memory fraction, the decoding guard) is made
here, in a reviewed commit.
"""
from __future__ import annotations

from typing import Mapping

from .config import QueryPathSettings

__all__ = ["DEFAULT_PROFILE", "PROFILES", "ProfileConflict", "apply_profile", "profile_environment"]

_ENV_PREFIX = "RAG_QUERY_"

PROFILES: Mapping[str, Mapping[str, str]] = {
    # The live deploy (owner, 2026-11-01): L40S; every other setting stays at
    # its code default until a replay measurement changes it here.
    "production": {"modal_gpu": "L40S"},
}
DEFAULT_PROFILE = "production"


class ProfileConflict(ValueError):
    """The environment sets a profile field to another value."""


def profile_environment(name: str) -> dict[str, str]:
    """The ``RAG_QUERY_*`` variables of a profile, validated against the settings model."""

    if name not in PROFILES:
        raise ValueError(f"unknown deploy profile: {name}")
    values = dict(PROFILES[name])
    unknown = sorted(set(values) - set(QueryPathSettings.model_fields))
    if unknown:
        raise ValueError(f"deploy profile {name} names unknown settings: {unknown}")
    environment = {f"{_ENV_PREFIX}{field.upper()}": value for field, value in values.items()}
    QueryPathSettings.from_env(environment)  # the profile itself must be a valid settings set
    return environment


def apply_profile(environ: Mapping[str, str], name: str) -> dict[str, str]:
    """``environ`` with the profile's values; a different explicit value is refused."""

    merged = dict(environ)
    for key, value in profile_environment(name).items():
        if key in merged and merged[key] != value:
            raise ProfileConflict(f"{key}={merged[key]} conflicts with deploy profile {name} ({value})")
        merged[key] = value
    return merged
