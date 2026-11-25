"""The actual revision graph, runtime and preflight must agree on one exact head."""
from scr.schema_revision import CURRENT_SCHEMA_REVISION
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from scr.integrations import raven_persistence
from scr.stores.library import evaluation_entrypoint
from tools.check_isolated_rollout_preflight import EXPECTED_REVISION
ROOT=Path(__file__).resolve().parents[2]

def test_every_current_schema_consumer_matches_the_actual_single_revision_graph():
    config=Config(str(ROOT/'alembic.ini'));config.set_main_option('script_location',str(ROOT/'alembic'))
    heads=ScriptDirectory.from_config(config).get_heads()
    assert heads==[CURRENT_SCHEMA_REVISION]
    assert raven_persistence._REQUIRED_NATIVE_SCHEMA_REVISION==heads[0]
    assert raven_persistence._COMPATIBLE_NATIVE_SCHEMA_REVISIONS==frozenset(heads)
    assert evaluation_entrypoint._EVALUATION_SCHEMA_HEADS==frozenset(heads)
    assert EXPECTED_REVISION==heads[0]


def test_evaluation_and_preflight_follow_the_runtime_delivery_cursor_head():
    assert evaluation_entrypoint._EVALUATION_SCHEMA_HEADS == raven_persistence._COMPATIBLE_NATIVE_SCHEMA_REVISIONS
    assert EXPECTED_REVISION == raven_persistence._REQUIRED_NATIVE_SCHEMA_REVISION
