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


@pytest.mark.parametrize('legacy', [True, False])
def test_production_api_checks_actual_window_before_serving_and_closes_on_refusal(world, monkeypatch, tmp_path, legacy):
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    import scr.main as main
    from scr.DB.models.permit_window import permit_window_sql

    engine = sa.create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE rag_stage_permits (stage TEXT, issued_at DATETIME, start_before DATETIME, '
            'CONSTRAINT v2_permit_max_window CHECK (' + permit_window_sql('sqlite', legacy=legacy) + '))'))
    sessions = sessionmaker(engine)
    cursor = tmp_path / 'cursor'
    cursor.write_bytes(b'x' * 32)
    cursor.chmod(0o600)
    monkeypatch.setenv('ASSISTANT_CURSOR_KEY_FILE', str(cursor))
    monkeypatch.setenv('ASSISTANT_RESPONSE_KEYRING_FILE', 'unused-test-keyring')
    monkeypatch.setenv('ASSISTANT_FILES_KEY_FILE', 'unused-test-keyring')
    closed, disposed, serving = [], [], []
    sa.event.listen(engine, 'engine_disposed', lambda _: disposed.append(True))

    async def initialize(app):
        app.state.raven_service_auth_settings = world.auth

    async def close(app):
        closed.append(True)

    monkeypatch.setattr(main, 'initialize_service_auth', initialize)
    monkeypatch.setattr(main, 'close_service_auth', close)
    monkeypatch.setattr(main.ServiceAuthSettings, 'from_keyring_file', lambda **_: world.response_auth)
    monkeypatch.setattr(main, 'create_session_factory', lambda: sessions)
    monkeypatch.setattr(main, 'load_keys', lambda _: None)
    monkeypatch.setattr(main, 'configure_private_exporter', lambda: None)
    monkeypatch.setattr(main, 'shutdown_private_exporter', lambda: None)
    monkeypatch.setattr(main.CollectorStore, 'configured', lambda: None)

    async def start():
        app = main.create_app()
        async with app.router.lifespan_context(app):
            serving.append(True)

    if legacy:
        with pytest.raises(RuntimeError, match='permit_window_schema_incompatible.*30000ms.*alembic upgrade 20261023_permit_window'):
            asyncio.run(start())
        assert serving == []
    else:
        asyncio.run(start())
        assert serving == [True]
    assert closed == disposed == [True]


@pytest.mark.parametrize('stage', ['scope', 'text-rerank'])
def test_runner_30_second_decision_is_consumable_after_five_second_transport_delay(world, stage):
    service, claim, cp = checkpoint(world)
    if stage == 'text-rerank':
        scope = world.allow(cp)
        service.consume(scope, binding=cp.binding, stage='scope', dependency_hash=cp.dependency_hash)
        cp = service.request(claim, stage=stage, digest=stage_hash(cp.binding, stage, 'policy-a', cp.dependencies),
            dependencies=cp.dependencies, policy_version='policy-a')
    issued = now_ms() - 5_000
    permit = StagePermit(contract='assistant-v2', permit_id='delayed-runner-permit', checkpoint_id=cp.checkpoint_id,
        binding=cp.binding, stage=stage, dependency_hash=cp.dependency_hash, policy_version='policy-a',
        issued_at_ms=issued, start_before_ms=issued + 30_000, consumer='runner')
    decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=stage,
        dependency_hash=cp.dependency_hash, outcome='allow', permit=permit)
    with world.sessions.begin() as session:
        service.decide(session, decision)
    service.consume(permit, binding=cp.binding, stage=stage, dependency_hash=cp.dependency_hash)
    with world.sessions() as session:
        assert session.get(Permit, (cp.binding.site, permit.permit_id)).consumed_at is not None
    with pytest.raises(ContractRefusal) as error:
        service.consume(permit, binding=cp.binding, stage=stage, dependency_hash=cp.dependency_hash)
    assert error.value.code == ErrorCode.PERMIT_USED
