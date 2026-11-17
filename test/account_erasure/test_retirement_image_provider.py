"""Image operations reject missing providers before reading or touching storage."""
import pytest
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_image_runner import run_retirement_image_cleanup
from scr.stores.access.retirement_job_images import erase_current_job_images


def test_missing_image_provider_refuses_before_io():
    def forbidden():
        raise AssertionError('database access attempted')
    with pytest.raises(RetirementOperationConflict, match='image provider unavailable'):
        run_retirement_image_cleanup(forbidden, reference='r', image_store=None, image_root='', image_data=None)
    with pytest.raises(RetirementOperationConflict, match='image provider unavailable'):
        erase_current_job_images(None, None, image_data=None, job_data=None)


def test_answering_sql_rejects_missing_or_partial_job_provider_before_io():
    from types import SimpleNamespace
    from scr.DB.crud.retirement_sql_answering import AnsweringSQL
    from scr.integrations.retirement_erasure_composition import create_erasure_ports
    for provider in (None, SimpleNamespace(current_jobs=lambda *_: ())):
        with pytest.raises(RetirementOperationConflict, match='job provider unavailable'):
            AnsweringSQL(provider, object())
    ports = create_erasure_ports()
    assert ports.answering_sql.job_data is ports.job_data


def test_answering_sql_rejects_missing_or_partial_image_storage_before_io():
    from types import SimpleNamespace
    from scr.DB.crud.retirement_job_data import RetirementJobData
    from scr.DB.crud.retirement_sql_answering import AnsweringSQL
    for storage in (None, SimpleNamespace(erase_reserved=lambda *_args, **_kwargs: None)):
        with pytest.raises(RetirementOperationConflict, match='image storage unavailable'):
            AnsweringSQL(RetirementJobData(), storage)


def test_composed_image_storage_preserves_arguments_and_failure(monkeypatch):
    from unittest.mock import Mock
    from scr.integrations import retirement_image_storage as module
    from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence
    reserved, verified = Mock(), Mock(side_effect=OSError('storage outage'))
    monkeypatch.setattr(module, 'erase_reserved_image', reserved)
    monkeypatch.setattr(module, 'erase_and_verify_file_images', verified)
    storage = module.RetirementImageStorage()
    factory, store, rid = object(), object(), object()
    storage.erase_reserved(factory, root='root', store=store, reservation_id=rid, reference='event')
    reserved.assert_called_once_with(factory, root='root', store=store, reservation_id=rid, reference='event')
    with pytest.raises(OSError, match='storage outage'):
        storage.erase_verified(store, 'root', (('channel', 'message', 0),))
    verified.assert_called_once_with(store, 'root', (QuestionImageEvidence('channel', 'message', 0),))
