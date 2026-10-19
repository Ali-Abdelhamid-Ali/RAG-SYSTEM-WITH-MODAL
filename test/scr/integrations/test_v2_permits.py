from datetime import timedelta

import pytest

from contracts.assistant_v2.models import Decision, ErrorCode, PromptDependency, StagePermit
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.crud.jobs import bound_job, db_now
from scr.DB.models.assistant_v2 import Permit
from scr.permits.service import PermitService, PolicyVersionMismatch
from scr.runner.contracts import stage_hash
from test.scr.v2_support import binding, now_ms


def checkpoint(world):
    claim = world.accept()
    deps = [PromptDependency(dependency_id="question", kind="question", digest=claim.envelope.question_digest, version=1)]
    service = PermitService(world.sessions)
    digest = stage_hash(claim.envelope.binding, "scope", "policy-a", deps)
    cp = service.request(claim, stage="scope", dependencies=deps, digest=digest, policy_version="policy-a")
    return service, claim, cp


def test_single_use_at_authoritative_sql_start(world):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    args = dict(binding=claim.envelope.binding, stage="scope", dependency_hash=cp.dependency_hash, now_ms=0)
    service.consume(permit, **args)
    with pytest.raises(ContractRefusal) as caught:
        service.consume(permit, **args)
    assert caught.value.code == ErrorCode.PERMIT_USED


def test_policy_mismatch_names_only_native_and_backend_versions_and_never_grants(world, caplog):
    service, claim, cp = checkpoint(world)
    issued = now_ms()
    permit = StagePermit(contract='assistant-v2', permit_id='test-policy-mismatch', checkpoint_id=cp.checkpoint_id,
        binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash, policy_version='1',
        issued_at_ms=issued, start_before_ms=issued + 1000, consumer='runner')
    decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage,
        dependency_hash=cp.dependency_hash, outcome='allow', permit=permit)
    with world.sessions.begin() as session, pytest.raises(PolicyVersionMismatch) as error:
        service.decide(session, decision)
    assert str(error.value) == 'policy_version_mismatch native_policy_version=1 backend_policy_version=policy-a'
    assert caplog.messages == [str(error.value)]
    assert error.value.code == ErrorCode.PURPOSE_DENIED
    with world.sessions() as session:
        assert session.get(Permit, (cp.binding.site, permit.permit_id)) is None


def test_stale_permit_cannot_use_caller_clock_to_reopen_window(world):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    with world.sessions.begin() as session:
        row = session.get(Permit, (permit.binding.site, permit.permit_id))
        row.start_before = db_now(session) - timedelta(milliseconds=1)
        row.issued_at = row.start_before - timedelta(milliseconds=999)
        from scr.permits.service import permit_wire
        expired = permit_wire(row, permit.binding)
    with pytest.raises(ContractRefusal) as caught:
        service.consume(expired, binding=claim.envelope.binding, stage="scope", dependency_hash=cp.dependency_hash, now_ms=permit.issued_at_ms)
    assert caught.value.code == ErrorCode.PERMIT_EXPIRED


@pytest.mark.parametrize("field,value", [("job_id", "job-b"), ("owner_pseudonym", "owner-b"), ("channel_id", "channel-b"), ("source_revision", 2), ("source_id", "source-b")])
def test_cross_owner_or_job_swapped_permit_is_refused(world, field, value):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    swapped = binding(**{field: value})
    with pytest.raises(ContractRefusal):
        service.consume(permit, binding=swapped, stage="scope", dependency_hash=cp.dependency_hash, now_ms=now_ms())
    with world.sessions() as session:
        assert session.get(Permit, (permit.binding.site, permit.permit_id)).consumed_at is None


def test_missing_authoritative_permit_fails_closed(world):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    with world.sessions.begin() as session:
        session.delete(session.get(Permit, (permit.binding.site, permit.permit_id)))
    with pytest.raises(ContractRefusal) as caught:
        service.consume(permit, binding=claim.envelope.binding, stage="scope", dependency_hash=cp.dependency_hash, now_ms=now_ms())
    assert caught.value.code == ErrorCode.UNAVAILABLE


def test_native_deny_fences_work_and_no_permit_exists(world):
    service, claim, cp = checkpoint(world)
    decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage,
                        dependency_hash=cp.dependency_hash, outcome="deny", code=ErrorCode.NOT_AUTHORIZED)
    with world.sessions.begin() as session:
        service.decide(session, decision)
        assert bound_job(session, cp.binding).state == "failed"
    with pytest.raises(ContractRefusal):
        service.lookup(cp)


def test_generation_checkpoint_requires_consumed_text_gate(world):
    service, claim, cp = checkpoint(world)
    with pytest.raises(ContractRefusal) as caught:
        service.request(claim, stage="generation", digest=cp.dependency_hash, dependencies=cp.dependencies, policy_version="policy-a")
    assert caught.value.code == ErrorCode.PERMIT_USED


def test_reordered_decision_cannot_reanimate_cancelled_checkpoint(world):
    service, claim, cp = checkpoint(world)
    replacement = service.request(claim, stage="scope", digest=cp.dependency_hash, dependencies=cp.dependencies, policy_version="policy-a")
    assert replacement.checkpoint_id != cp.checkpoint_id
    with pytest.raises(ContractRefusal):
        world.allow(cp)
    assert world.allow(replacement).checkpoint_id == replacement.checkpoint_id
