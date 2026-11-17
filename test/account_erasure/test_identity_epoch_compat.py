"""The shared epoch function preserves the previously persisted bytes and errors."""
import pytest
from scr.library_errors import LibraryConflict
from scr.shared.account_identity_epoch import identity_epoch_digest as shared
from scr.stores.library.contracts import identity_epoch_digest as library


def test_epoch_exports_and_existing_hashes():
    assert shared is library
    for owner, created, digest in (
        ('student@example.invalid', '2026-01-02 03:04:05', 'db64b4ba6ade62cc1aa6b14f059252ab4f24b7da4b78b8014a265d081426164c'),
        (' طالب ', ' 2026-01-02 03:04:05 ', 'cc17658839a00755d643f0a6b41a41ac3edc3039279abc785c89aa9ccbc5a533'),
        ('a|b', ' x|y ', '192fce3f627c6499c38f646bb2360ecb965ec92713bf268282c8dd2b343b8241'),
    ):
        assert shared(owner_user_id=owner, created=created) == digest


@pytest.mark.parametrize(('owner', 'created'), [('', 'x'), (' ', 'x'), ('x', ' '), (None, 'x')])
def test_epoch_invalid_input_keeps_exception(owner, created):
    with pytest.raises(LibraryConflict, match='identity epoch input is invalid'):
        shared(owner_user_id=owner, created=created)
