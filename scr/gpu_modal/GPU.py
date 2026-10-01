"""Legacy decorator compatibility for the explicit Modal RPC fallback."""

import modal

from .config import ACTIVE, PRESETS


def gpu_function(app: modal.App, preset: str = ACTIVE, cls: bool = False, **overrides):
    decorator = app.cls if cls else app.function
    return decorator(**{**PRESETS[preset], **overrides})
