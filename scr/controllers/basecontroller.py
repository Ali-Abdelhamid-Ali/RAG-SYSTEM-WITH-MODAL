"""Compatibility exports for the framework-independent application errors."""
from scr.shared.application_errors import BadRequest, DependencyUnavailable, DomainError, Forbidden

__all__ = ["DomainError", "BadRequest", "Forbidden", "DependencyUnavailable"]
