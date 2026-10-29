"""Opt-in local readiness gate: leave durable jobs unclaimed during GPU startup."""
import os
import httpx


def local_gpu_ready() -> bool:
    url = os.environ.get('RAVEN_LOCAL_GPU_CONTROL_URL', '')
    if not url:
        return True
    if url != 'http://gpu-control:8090/readyz':
        raise RuntimeError('Unexpected local GPU control URL')
    try:
        with httpx.Client(timeout=2, trust_env=False) as client:
            response = client.get(url)
            return response.status_code == 200 and response.json().get('ready') is True
    except (httpx.HTTPError, ValueError, AttributeError):
        return False
