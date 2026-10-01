"""Lifecycle helpers independent of Modal and a specific inference engine."""

import os
import signal
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


# SGLang can accept a TCP connection while its scheduler still needs several
# seconds to answer /health.  A one-second client deadline leaves the Modal
# lifecycle stuck in @enter even after the engine has become healthy.
HEALTH_PROBE_TIMEOUT_SECONDS = 5.0


def stop_server_process(process: subprocess.Popen | None, timeout: float = 15) -> None:
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


def wait_for_server(process: subprocess.Popen, port: int, timeout: float, *, engine: str) -> None:
    """Fail promptly on an engine exit and require its HTTP health response."""
    deadline = time.monotonic() + timeout
    last_health_state: str | None = None
    while time.monotonic() < deadline:
        returncode = process.poll()
        if returncode is not None:
            raise RuntimeError(f"{engine} exited during startup with code {returncode}; inspect the container logs")
        try:
            with urlopen(
                f"http://127.0.0.1:{port}/health",
                timeout=min(HEALTH_PROBE_TIMEOUT_SECONDS, max(0.01, deadline - time.monotonic())),
            ) as response:
                current_health_state = f"status_{response.status}"
                if current_health_state != last_health_state:
                    print(f"{engine} local_health={current_health_state}", flush=True)
                    last_health_state = current_health_state
                if response.status == 200:
                    return
        except HTTPError as error:
            current_health_state = f"status_{error.code}"
            if current_health_state != last_health_state:
                print(f"{engine} local_health={current_health_state}", flush=True)
                last_health_state = current_health_state
        except (URLError, TimeoutError, OSError) as error:
            current_health_state = type(error).__name__
            if current_health_state != last_health_state:
                print(f"{engine} local_health={current_health_state}", flush=True)
                last_health_state = current_health_state
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"{engine} did not become healthy within {timeout:g} seconds")
