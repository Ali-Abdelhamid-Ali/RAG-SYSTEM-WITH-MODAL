"""Write the prepare2 record a fake mounted MedMO folder needs to pass the startup identity check."""

from __future__ import annotations

import json
from pathlib import Path

from scr.gpu_modal.query_path_inference.medmo_model import PREPARE2_MANIFEST_SUFFIX, load_medmo_model_contract


def write_prepared_medmo_record(model_dir: Path) -> None:
    contract = load_medmo_model_contract()
    identity = {"kind": f"medmo-{contract.source}", "base_repository": contract.base_repository,
                "base_revision": contract.base_revision}
    model_dir.with_name(model_dir.name + PREPARE2_MANIFEST_SUFFIX).write_text(json.dumps({"identity": identity}))
