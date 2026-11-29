"""The catalogue is constrained to real emitters and the safe vocabulary."""
from pathlib import Path
import re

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
    # Stream source lines: no external executable and no whole-file read of
    # the large dispatcher. Match complete quoted literals, not substrings.
    for path, stages in STAGE_SOURCES.items():
        literals = re.compile(r"(?P<quote>['\"])(?P<stage>" + "|".join(re.escape(stage) for stage in stages) + r")(?P=quote)")
        found = set()
        with (root / path).open(encoding="utf-8") as source:
            for line in source:
                found.update(match.group("stage") for match in literals.finditer(line))
        assert set(stages) <= found, (path, sorted(set(stages) - found))
