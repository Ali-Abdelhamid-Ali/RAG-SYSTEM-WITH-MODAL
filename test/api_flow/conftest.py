"""The v2 API flow runs in process with sockets disabled by pytest.ini."""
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
