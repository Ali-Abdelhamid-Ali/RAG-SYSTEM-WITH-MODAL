from __future__ import annotations

import pytest

from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.deployment import diagnostic_options, server_options, settings_environment


def test_diagnostic_uses_one_l4_and_declared_query_environment_only() -> None:
    settings = QueryPathSettings()
    options = diagnostic_options(settings)
    environment = settings_environment(settings)

    assert options["gpu"] == "L4"
    assert options["timeout"] == settings.startup_timeout_seconds + settings.request_timeout_seconds
    assert options["min_containers"] == 0
    assert options["max_containers"] == 1
    assert options["buffer_containers"] == 0
    assert environment["RAG_QUERY_MIN_CONTAINERS"] == "1"
    assert environment["RAG_QUERY_MAX_CONTAINERS"] == "1"
    assert environment["RAG_QUERY_BUFFER_CONTAINERS"] == "0"
    assert environment["RAG_QUERY_SGLANG_QUANTIZATION"] == "auto"
    assert all("SECRET" not in key for key in environment)
    assert "RAG_QUERY_REQUESTED_SGLANG_QUANTIZATION_OVERRIDE" not in environment


def test_serving_lifecycle_has_separate_startup_and_request_bounds() -> None:
    settings = QueryPathSettings()
    options = server_options(settings)

    assert options["gpu"] == "L4"
    assert options["min_containers"] == options["max_containers"] == 1
    assert options["buffer_containers"] == 0
    assert options["target_concurrency"] == settings.target_inputs == 32
    assert options["startup_timeout"] == settings.startup_timeout_seconds == 900
    assert options["unauthenticated"] is False



@pytest.mark.parametrize("minimum,maximum,buffer", [(0, 1, 0), (1, 2, 0), (2, 2, 0), (1, 1, 1)])
def test_serving_rejects_unapproved_pool_overrides(minimum, maximum, buffer):
    settings = QueryPathSettings(min_containers=minimum, max_containers=maximum, buffer_containers=buffer)
    with pytest.raises(ValueError, match="approved serving pool"):
        server_options(settings)
    # Diagnostic lifecycle remains its explicit one-off bound, not serving overrides.
    options = diagnostic_options(settings)
    assert (options["min_containers"], options["max_containers"], options["buffer_containers"]) == (0, 1, 0)


def test_content_verification_and_http_start_share_startup_deadline(monkeypatch):
    from types import SimpleNamespace
    from scr.gpu_modal.query_path_inference import deployment as module
    settings=QueryPathSettings(verify_medmo_content=True, medmo_content_manifest_sha256='a'*64)
    monkeypatch.setattr(module, '_settings', settings)
    ticks=iter([100.0, 400.0]); monkeypatch.setattr(module.time,'monotonic',lambda: next(ticks))
    events=[]
    def verify(*args,**kwargs):
        assert kwargs['deadline']==1000.0
        events.append('verified');return {'files_verified':17}
    monkeypatch.setattr(module,'verify_model_content',verify)
    monkeypatch.setattr(module.subprocess,'Popen',lambda *a,**k: events.append('spawn') or object())
    monkeypatch.setattr(module,'wait_for_server',lambda process,port,timeout,**kwargs: events.append(timeout))
    module.QueryPathServer._get_user_cls().start._get_raw_f()(SimpleNamespace())
    assert events==['verified','spawn',600.0]


def test_content_verification_failure_prevents_http_process(monkeypatch):
    from types import SimpleNamespace
    from scr.gpu_modal.query_path_inference import deployment as module
    monkeypatch.setattr(module,'_settings',QueryPathSettings(verify_medmo_content=True,medmo_content_manifest_sha256='a'*64))
    def fail(*a,**k):raise RuntimeError('content mismatch')
    monkeypatch.setattr(module,'verify_model_content',fail)
    monkeypatch.setattr(module.subprocess,'Popen',lambda *a,**k: pytest.fail('must not start HTTP'))
    with pytest.raises(RuntimeError,match='content mismatch'):
        module.QueryPathServer._get_user_cls().start._get_raw_f()(SimpleNamespace())


def test_verified_round_caps_preserve_default_requests():
    plain = server_options(QueryPathSettings())
    assert 'cpu' not in plain and 'memory' not in plain
    bounded = server_options(QueryPathSettings(verify_medmo_content=True, medmo_content_manifest_sha256='a'*64))
    assert bounded['cpu'] == (0.125, 4)
    assert bounded['memory'] == (128, 32768)
    assert (bounded['min_containers'], bounded['max_containers'], bounded['buffer_containers']) == (1, 1, 0)
