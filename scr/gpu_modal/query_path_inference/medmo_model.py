"""Which MedMO checkpoint the live app serves: one tracked file, read by prepare2 and the server.

``medmo_model.json`` names the serving folder inside the ``medmo-model`` Volume
and the model it must hold.  prepare2 builds that folder (``requantize``: the
pinned base repository quantized with the text-only FP8 recipe) and records the
identity in ``<folder>.prepare2.json``.  The server refuses to start when that
record is missing or names another model, so an account whose Volume holds a
different checkpoint under the expected name can never serve it.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Literal

CONTRACT_FILE = Path(__file__).with_name("medmo_model.json")
MEDMO_MOUNT = Path("/weights/medmo")
PREPARE2_MANIFEST_SUFFIX = ".prepare2.json"
MedmoSource = Literal["mirror", "requantize"]
_FOLDER = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REVISION = re.compile(r"\A[0-9a-f]{40}\Z")


@dataclass(frozen=True)
class MedmoModelContract:
    served_folder: str
    source: MedmoSource
    base_repository: str
    base_revision: str

    @property
    def model_path(self) -> Path:
        return MEDMO_MOUNT / self.served_folder


def load_medmo_model_contract(path: Path = CONTRACT_FILE) -> MedmoModelContract:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format_version") != 1:
        raise ValueError(f"{path.name}: unsupported format_version")
    folder, source = data.get("served_folder"), data.get("source")
    repository, revision = data.get("base_repository"), data.get("base_revision")
    if not isinstance(folder, str) or not _FOLDER.fullmatch(folder):
        raise ValueError(f"{path.name}: served_folder must be one plain folder name")
    if source not in ("mirror", "requantize"):
        raise ValueError(f"{path.name}: source must be mirror or requantize")
    if not isinstance(repository, str) or repository.count("/") != 1:
        raise ValueError(f"{path.name}: base_repository must be <owner>/<name>")
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise ValueError(f"{path.name}: base_revision must be a 40-hex commit")
    return MedmoModelContract(folder, source, repository, revision)


def prepared_model_problem(model_dir: Path, contract: MedmoModelContract) -> str | None:
    """``None`` when prepare2's record says ``model_dir`` holds the contract's model, else the reason."""

    record_path = model_dir.with_name(model_dir.name + PREPARE2_MANIFEST_SUFFIX)
    try:
        identity = json.loads(record_path.read_text(encoding="utf-8")).get("identity") or {}
    except (OSError, ValueError):
        return f"no readable prepare2 record next to {model_dir.name}; run prepare2 on this account"
    if identity.get("kind") != f"medmo-{contract.source}":
        return f"{model_dir.name} was prepared as {identity.get('kind')!r}, not medmo-{contract.source}"
    if contract.source == "mirror":
        return None  # the mirror's bytes are pinned by medmo_content_manifest.json instead
    held = (identity.get("base_repository"), identity.get("base_revision"))
    if held != (contract.base_repository, contract.base_revision):
        return f"{model_dir.name} holds {held[0]}@{held[1]}, not {contract.base_repository}@{contract.base_revision}"
    return None
