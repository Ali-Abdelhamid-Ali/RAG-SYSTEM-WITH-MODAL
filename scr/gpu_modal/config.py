"""Legacy Modal GPU presets used only by the explicit RPC fallback providers."""

PRESETS: dict[str, dict] = {
    "dev": dict(
        gpu="L4:1", cpu=4.0, memory=16384, timeout=600,
        max_containers=1, min_containers=0, buffer_containers=0, scaledown_window=120,
    ),
    "deploy": dict(
        gpu="L40S:1", cpu=8.0, memory=32768, timeout=600,
        max_containers=5, min_containers=1, buffer_containers=1, scaledown_window=300,
    ),
}

ACTIVE = "dev"
