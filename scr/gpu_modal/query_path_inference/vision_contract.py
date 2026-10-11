"""Local serving overlay; never mutate the shared quantized checkpoint."""
import json
from pathlib import Path

MIN_PIXELS = 1024
MAX_PIXELS = 1638400


def prepare_vision_overlay(source: Path, destination: Path) -> Path:
    """Remove contradictory tokenizer defaults before AutoProcessor merges kwargs."""
    tokenizer = json.loads((source / "tokenizer_config.json").read_text())
    processor = json.loads((source / "preprocessor_config.json").read_text())
    if processor.get("processor_class") != "Qwen3VLProcessor":
        raise RuntimeError("unexpected MedMo vision processor")
    if processor.get("patch_size") != 16 or processor.get("merge_size") != 2:
        raise RuntimeError("unexpected MedMo vision geometry")
    tokenizer.update(min_pixels=MIN_PIXELS, max_pixels=MAX_PIXELS)
    processor.update(min_pixels=MIN_PIXELS, max_pixels=MAX_PIXELS,
                     size={"shortest_edge": MIN_PIXELS, "longest_edge": MAX_PIXELS})
    destination.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if entry.name not in {"tokenizer_config.json", "preprocessor_config.json"}:
            (destination / entry.name).symlink_to(entry.resolve(), target_is_directory=entry.is_dir())
    for name, data in [("tokenizer_config.json", tokenizer), ("preprocessor_config.json", processor)]:
        (destination / name).write_text(json.dumps(data, indent=2))
    return destination


def consolidate_system_messages(messages: list[dict]) -> list[dict]:
    """Qwen's mounted template renders only the first system message."""
    systems = []
    index = 0
    for message in messages:
        if message.get("role") != "system":
            break
        content = message["content"]
        if isinstance(content, str):
            systems.append(content)
        else:
            if any(part.get("type") != "text" for part in content):
                raise ValueError("system messages must contain text only")
            systems.append("\n".join(part["text"] for part in content))
        index += 1
    if any(message.get("role") == "system" for message in messages[index:]):
        raise ValueError("system messages must precede conversation turns")
    if not systems:
        return messages
    return [{"role": "system", "content": "\n\n".join(systems)}, *messages[index:]]
