"""Offline filesystem preparation: real receipts, fake downloads and quantization."""
import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from scr.gpu_modal import prepare_weights as weights


@pytest.fixture
def prepared(monkeypatch, tmp_path):
    calls = []
    specs = tuple(replace(s, expected_files=None, revision_metadata_file=None, provenance_package=None)
                  for s in weights.prepare2.build_artifacts())
    monkeypatch.setattr(weights.prepare2, "build_artifacts", lambda: specs)

    def populate(target):
        target.mkdir(parents=True, exist_ok=True)
        (target / "config.json").write_text('{"model_type":"fixture"}')
        (target / "model.safetensors").write_bytes(b"fixture weights")

    def download(repository, revision, target):
        calls.append(("download", repository, revision))
        populate(target)

    def quantize(spec, root):
        calls.append(("quantize", spec["base_repository"], spec["base_revision"]))
        populate(root / spec["path"])

    monkeypatch.setattr(weights.prepare2, "downloader_for", lambda spec: download)
    monkeypatch.setattr(weights.prepare2, "_requantize_medmo", quantize)
    monkeypatch.setattr(weights.prepare2, "check_text_only_quantization", lambda config: {"fixture": True})
    settings = weights.WeightSettings(tmp_path / "weights")
    results = weights.run(settings)
    return settings, results, calls, specs


def test_prepares_the_live_mount_layout_and_verifiable_receipts(prepared):
    settings, results, calls, specs = prepared
    assert [c[0] for c in calls].count("download") == 2
    assert [c[0] for c in calls].count("quantize") == 1
    assert all(r["verified"] for r in results)
    for spec in specs:
        root = settings.root / ("medmo" if spec.volume == "medmo-model" else "rag")
        receipt = json.loads(weights.prepare2.manifest_path(root, spec.path).read_text())
        assert receipt["identity"]["revision"] == spec.revision
        for name, expected in receipt["files"].items():
            assert hashlib.sha256((root / spec.path / name).read_bytes()).hexdigest() == expected["sha256"]
    assert json.loads((settings.root / "model_contract.json").read_text())


def test_rerun_skips_network_and_verify_only_never_repairs(prepared):
    settings, _, calls, _ = prepared
    before = len(calls)
    assert all(r["status"] == "skipped" for r in weights.run(settings))
    assert all(r["status"] == "verified" for r in weights.run(replace(settings, verify_only=True)))
    assert len(calls) == before
    model = settings.root / "rag/source/bge-m3/model.safetensors"
    model.write_bytes(b"corrupt weights")
    with pytest.raises(RuntimeError, match="checksum differs"):
        weights.run(replace(settings, verify_only=True))
    assert model.read_bytes() == b"corrupt weights"
    assert len(calls) == before


def test_rejects_missing_or_changed_contract_and_missing_receipt(prepared):
    settings, _, _, _ = prepared
    contract = settings.root / "model_contract.json"
    original = contract.read_bytes()
    contract.write_text("{}")
    with pytest.raises(RuntimeError, match="serving contract"):
        weights.run(replace(settings, verify_only=True))
    contract.write_bytes(original)
    (settings.root / "medmo/MedMO-8B-Next-FP8.prepare2.json").unlink()
    with pytest.raises(RuntimeError, match="no readable prepare2 manifest"):
        weights.run(replace(settings, verify_only=True))


def test_force_rebuilds_every_artifact(prepared):
    settings, _, calls, _ = prepared
    weights.run(replace(settings, force=True))
    assert len(calls) == 6


def test_settings_and_cli_reject_invalid_combinations(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        weights.WeightSettings(Path("relative"))
    with pytest.raises(ValueError, match="combined"):
        weights.WeightSettings(tmp_path, force=True, verify_only=True)
    with pytest.raises(SystemExit) as error:
        weights.main(["--root", "relative"])
    assert error.value.code == 1


def test_cli_help_with_modal_import_blocked(tmp_path):
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\n"
        "class BlockModal:\n"
        " def find_spec(self, fullname, *args):\n"
        "  if fullname == 'modal' or fullname.startswith('modal.'):\n"
        "   raise RuntimeError('modal import forbidden')\n"
        "sys.meta_path.insert(0, BlockModal())\n"
    )
    import os
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-m", "scr.gpu_modal.prepare_weights", "--help"],
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "--verify-only" in result.stdout
