"""Modal deployment helpers; pure configuration imports need no Modal SDK."""

from .config import PRESETS

__all__ = ["gpu_function", "PRESETS"]


def __getattr__(name):
    if name == "gpu_function":
        from .GPU import gpu_function

        return gpu_function
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
