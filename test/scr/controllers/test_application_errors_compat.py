"""Old and neutral paths preserve exactly the same live error contracts."""
import pytest
from scr.controllers import basecontroller as legacy
from scr.shared import application_errors as shared


@pytest.mark.parametrize(('name', 'status', 'code'), [
    ('DomainError', 400, 'bad_request'), ('BadRequest', 400, 'bad_request'),
    ('Forbidden', 403, 'forbidden'), ('DependencyUnavailable', 503, 'dependency_unavailable'),
])
def test_identity_and_error_contract(name, status, code):
    error_type = getattr(shared, name)
    assert getattr(legacy, name) is error_type
    assert issubclass(error_type, legacy.DomainError)
    assert (error_type.status_code, error_type.error_code) == (status, code)
    for message, expected in ((None, code), ('', code), ('safe detail', 'safe detail')):
        error = error_type(message)
        assert error.message == expected and str(error) == expected and error.args == (expected,)


def test_private_identity_failure_reaches_old_exception_handler_contract(monkeypatch):
    from scr.stores.library import private_upload_identity as identity
    monkeypatch.setattr(identity, 'require_identity_writable', lambda *_args, **_kwargs: None)
    with pytest.raises(legacy.DependencyUnavailable, match='current account identity is unavailable') as caught:
        identity.require_fresh_private_identity(object(), site='site', owner_user_id='student',
                                                identity_epoch='a' * 64, resolver=None)
    assert caught.value.status_code == 503 and caught.value.error_code == 'dependency_unavailable'
