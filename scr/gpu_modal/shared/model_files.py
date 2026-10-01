"""Validate a complete local model checkpoint before a server loads it."""

import json
from pathlib import Path


def validate_model_artifacts(path: Path) -> None:
    try:
        config = json.loads((path / "config.json").read_text())
        if not isinstance(config, dict) or not config:
            raise ValueError("config.json must be a nonempty object")
        indexes = list(path.glob("*.safetensors.index.json")) + list(path.glob("pytorch_model*.bin.index.json"))
        if indexes:
            weights: set[str] = set()
            for index in indexes:
                weight_map = json.loads(index.read_text()).get("weight_map")
                if not isinstance(weight_map, dict) or not weight_map:
                    raise ValueError(f"{index.name} has no weight_map")
                weights.update(weight_map.values())
            for filename in weights:
                shard = path / filename
                if not shard.resolve().is_relative_to(path.resolve()):
                    raise ValueError("Weight index references a path outside the model directory")
                if not shard.is_file() or shard.stat().st_size == 0:
                    raise ValueError(f"Missing or empty weight shard: {filename}")
        else:
            weights = list(path.glob("*.safetensors")) + list(path.glob("pytorch_model*.bin"))
            if not weights or any(weight.stat().st_size == 0 for weight in weights):
                raise ValueError("No complete model weight files found")
            if any("-of-" in weight.name for weight in weights):
                raise ValueError("Sharded weights require a weight index")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise RuntimeError(f"Model artifacts at {path} are incomplete: {error}. Run that model's preparation job first.") from error
