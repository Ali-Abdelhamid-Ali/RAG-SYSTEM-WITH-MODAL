"""Portable proof of the per-mount RO rule used on OrbStack FUSE."""
import pytest
from tools.fastapi_modal_local.mount_probe import readonly_mount
@pytest.mark.parametrize('line,expected',[
    ('45 20 0:42 / /run/rag-local ro,relatime - virtiofs shared rw',True),
    ('45 20 0:42 / /run/rag-local rw,relatime - virtiofs shared ro',False),
    ('45 20 0:42 / /run/rag-local-copy ro,relatime - virtiofs shared rw',False),
    ('45 20 0:42 / /run/rag-local ro,rw - virtiofs shared ro',False),
    ('malformed mountinfo',False),
    ('45 20 0:42 / /run/rag-local ro,relatime - virtiofs shared rw\n46 20 0:43 / /run/rag-local ro,relatime - virtiofs shared rw',False),
])
def test_exact_mountpoint_options_override_superblock_statvfs_assumption(line,expected):
    assert readonly_mount('/run/rag-local',line) is expected
