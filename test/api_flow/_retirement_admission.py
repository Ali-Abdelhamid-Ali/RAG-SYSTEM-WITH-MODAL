"""Offline identity source with the real SQL and flock admission fence."""
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence


class SyntheticIdentityClient:
    settings = SimpleNamespace(zone=ZoneInfo('UTC'))

    def get_user(self, owner):
        return {'name': owner, 'enabled': 1, 'creation': '2025-01-02 03:04:05.000000'}


def install_admission(api, *, monkeypatch, tmp_path):
    """Keep the real barrier; replace only external account lookup and SQL backend."""
    import scr.integrations.frappe_rest.composition as composition
    engine = create_engine('sqlite:///' + str(tmp_path / 'admission.sqlite'),
                           connect_args={'check_same_thread': False})
    @event.listens_for(engine, 'connect')
    def sqlite_collation(connection, _):
        connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
    for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion):
        model.__table__.create(engine)
    api._engines.append(engine)
    api.app.state.retirement_http_barrier = RetirementWorkerBarrier(str(tmp_path), sessionmaker(engine))
    api.app.state.retirement_http_admission = RetirementHttpAdmission()
    api.app.state.account_epoch_evidence = SimpleNamespace(
        account_evidence=lambda owner: job_account_evidence(SyntheticIdentityClient(), owner))
    integration = SimpleNamespace(admission_identity_client=lambda: SyntheticIdentityClient())
    monkeypatch.setattr(composition, 'raven_integration_for', lambda _: integration)
