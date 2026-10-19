"""Stable UUID5 IDs and strict frozen v2 wire contracts replace callbacks."""
import pytest
from pydantic import ValidationError

from contracts.assistant_v2.models import JobEnvelope
from scr.integrations import raven_job_contract as contract
from test.scr.v2_support import envelope


def test_uuid5_revision_ids_remain_deterministic():
    args = ("university.test", "channel-a", "source-a")
    assert contract.deterministic_job_id(*args, 1) == contract.deterministic_job_id(*args, 1)
    assert contract.deterministic_job_id(*args, 1) != contract.deterministic_job_id(*args, 2)
    assert contract.deterministic_reply_id(*args, 1) != contract.deterministic_job_id(*args, 1)
    assert contract.deterministic_job_id(*args).version == 5


def test_callback_client_and_payload_are_absent():
    assert not hasattr(contract, "RavenBridgeDeliveryClient")
    assert not hasattr(contract, "RavenDeliveryCallback")


@pytest.mark.parametrize("field,value", [("owner_user_id", "student"), ("history", []), ("images", []), ("profile", "extended")])
def test_a0_refuses_legacy_owner_history_image_and_extended_inputs(field, value):
    payload = envelope().model_dump(mode="json")
    payload[field] = value
    with pytest.raises(ValidationError):
        JobEnvelope.model_validate(payload)
