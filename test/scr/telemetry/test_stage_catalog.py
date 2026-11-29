"""The catalogue is constrained to real emitters and the safe vocabulary."""
from pathlib import Path
import subprocess

from scr.observability import _STAGES
from scr.telemetry.stage_catalog import JOURNEYS, STAGE_SOURCES


def test_catalogue_names_are_supported_by_production_emitters():
    all_stages = {stage for stages in STAGE_SOURCES.values() for stage in stages}
    assert all_stages <= _STAGES
    assert len(JOURNEYS) == 12
    for name, journey in JOURNEYS.items():
        assert journey.required, name
        assert set(journey.required + journey.conditional) <= all_stages, name
    root = Path(__file__).resolve().parents[3]
    # rg extracts matching source lines; the large dispatcher is never read whole.
    for path, stages in STAGE_SOURCES.items():
        matches = subprocess.run(["rg", "--no-heading", "|".join(f'"{stage}"' for stage in stages), path],
                                 cwd=root, check=True, text=True, capture_output=True).stdout
        for stage in stages:
            assert f'"{stage}"' in matches, (path, stage)
