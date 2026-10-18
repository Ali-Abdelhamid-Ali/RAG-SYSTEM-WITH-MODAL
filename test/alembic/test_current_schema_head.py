"""The active v2 runner and migration graph agree on one exact head."""
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from scr.DB.models.assistant_v2 import Base
from scr.DB.alembic_ownership import ACTIVE_OWNED_TABLES, V2_OWNED_TABLES, V2_RETIRED_TABLES, active_metadata

ROOT = Path(__file__).resolve().parents[2]


def test_v2_is_the_single_head_and_retired_models_are_not_active():
    config = Config(str(ROOT / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT / 'alembic'))
    assert ScriptDirectory.from_config(config).get_heads() == ['20261022_assistant_v2']
    metadata = active_metadata(Base.metadata)
    assert V2_OWNED_TABLES <= set(metadata.tables)
    assert not V2_RETIRED_TABLES & set(metadata.tables)
