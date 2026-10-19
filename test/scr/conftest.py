import pytest
from test.scr.v2_support import World

@pytest.fixture
def world():
    value = World()
    try:
        yield value
    finally:
        value.client.close()
        value.engine.dispose()
