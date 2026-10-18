"""Certificate trust scoped to this bridge's outbound HTTP requests."""
import ssl
from pathlib import Path

import frappe
import requests


def bridge_tls_verify() -> bool | str:
    """Use normal verified TLS unless this bridge has its own valid CA bundle."""
    value = frappe.conf.get("raven_chat_bridge_ca_bundle")
    if value is None:
        return True
    try:
        if (not isinstance(value, str) or not value or len(value) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError
        path = Path(value)
        if not path.is_absolute() or not path.is_file():
            raise ValueError
        # Validate trust material before any request; never silently fall back.
        ssl.create_default_context(cafile=value)
    except (OSError, ValueError, ssl.SSLError):
        raise requests.exceptions.SSLError("Raven bridge TLS configuration is invalid") from None
    return value
