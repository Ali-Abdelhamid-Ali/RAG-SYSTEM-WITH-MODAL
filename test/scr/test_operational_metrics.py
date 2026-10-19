import json
from pathlib import Path
from threading import Thread
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import pytest
from prometheus_client import generate_latest
from scr.operational_metrics import StageMetrics, make_handler


def test_fixed_labels_and_terminal_duration():
    metrics = StageMetrics()
    metrics.observe({'event':'stage_end','stage':'rerank','outcome':'success','duration_ms':1250,'job_id':'private-student','prompt':'secret'})
    metrics.observe({'event':'stage_end','stage':'private-student','outcome':'success','duration_ms':1})
    text = generate_latest(metrics.registry).decode()
    assert 'private-student' not in text and 'secret' not in text
    assert 'rag_stage_duration_seconds_sum{outcome="success",stage="rerank"} 1.25' in text
    assert 'rag_stage_events_total{event="stage_end",outcome="success",stage="rerank"} 1.0' in text


def test_paid_calls_are_counted_by_category_site_and_ledger_mode_with_fixed_labels():
    """M4.12: with the ledger opt-in, this counter is how paid calls are priced."""
    metrics = StageMetrics()
    metrics.observe({'event':'paid_call','paid_category':'answer','paid_site':'chat_completion','ledger_mode':'unmetered','count':1,'job_id':'private-student'})
    metrics.observe({'event':'paid_call','paid_category':'answer','paid_site':'chat_completion','ledger_mode':'unmetered','count':1})
    metrics.observe({'event':'paid_call','paid_category':'embedding','paid_site':'hybrid_embedding','ledger_mode':'metered','count':3})
    # Free text in a label, a bad count and a missing field collapse to fixed values.
    metrics.observe({'event':'paid_call','paid_category':'Fatima asked','paid_site':'ophtho-302.pdf','ledger_mode':'secret','count':True})
    text = generate_latest(metrics.registry).decode()
    assert 'rag_paid_calls_total{category="answer",ledger_mode="unmetered",site="chat_completion"} 2.0' in text
    assert 'rag_paid_calls_total{category="embedding",ledger_mode="metered",site="hybrid_embedding"} 3.0' in text
    assert 'rag_paid_calls_total{category="unknown",ledger_mode="unknown",site="unknown"} 1.0' in text
    for secret in ('private-student', 'Fatima', 'ophtho-302', 'secret'):
        assert secret not in text
    # A paid_call is not a stage event and does not move the stage counter.
    assert 'rag_stage_events_total{' not in text


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
def test_endpoint_authentication_and_unknown_paths():
    try:
        server = ThreadingHTTPServer(('127.0.0.1',0), make_handler(StageMetrics(),'x'*32))
    except PermissionError:
        pytest.skip("sandbox refuses local TCP listeners")
    thread = Thread(target=server.serve_forever,daemon=True)
    thread.start()
    url=f'http://127.0.0.1:{server.server_port}'
    try:
        for headers in [{},{'Authorization':'Bearer wrong'}]:
            with pytest.raises(HTTPError) as error:
                urlopen(Request(url+'/metrics',headers=headers))
            assert error.value.code == 401
        with urlopen(Request(url+'/metrics',headers={'Authorization':'Bearer '+'x'*32})) as response:
            assert response.status == 200
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url+'/anything',headers={'Authorization':'Bearer '+'x'*32}))
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dashboards_have_only_instrumented_metric_names():
    files=list(Path('infrastructure/monitoring/dashboards').glob('*.json'))
    assert len(files)==4
    for path in files:
        dashboard=json.loads(path.read_text())
        assert dashboard['uid'].startswith('rag-')
        for panel in dashboard['panels']:
            for target in panel.get('targets',[]):
                assert any(name in target['expr'] for name in ('rag_stage_duration_seconds_bucket','rag_stage_events_total','process_resident_memory_bytes','process_cpu_seconds_total','up{'))


def test_monitoring_configuration_is_private_and_scrapes_real_exporters():
    import yaml
    root = Path('infrastructure/monitoring')
    config = yaml.safe_load((root/'prometheus.yml').read_text())
    assert config['scrape_configs'][0]['authorization']['credentials_file'] == '/run/secrets/rag_metrics_token'
    assert len(config['scrape_configs'][0]['static_configs']) == 3
    compose = yaml.safe_load((root/'compose.yml').read_text())
    for service in compose['services'].values():
        assert all(port.startswith('127.0.0.1:') for port in service.get('ports', []))
    alerts = yaml.safe_load((root/'alerts.yml').read_text())
    assert {r['alert'] for r in alerts['groups'][0]['rules']} == {'RagMetricsTargetDown','RagStageFailures'}


def test_exporter_disabled_by_default_and_bad_secret_rejected(monkeypatch,tmp_path):
    import scr.operational_metrics as module
    monkeypatch.delenv('RAG_METRICS_ENABLED', raising=False)
    module.configure_private_exporter()
    secret=tmp_path/'token'
    secret.write_text('short')
    monkeypatch.setenv('RAG_METRICS_ENABLED','true')
    monkeypatch.setenv('RAG_METRICS_TOKEN_FILE',str(secret))
    with pytest.raises(ValueError,match='Invalid metrics credential'):
        module.configure_private_exporter()


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
def test_exporter_shutdown_and_restart(monkeypatch,tmp_path):
    import scr.operational_metrics as module
    secret=tmp_path/'token'
    secret.write_text('x'*32)
    monkeypatch.setenv('RAG_METRICS_ENABLED','true')
    monkeypatch.setenv('RAG_METRICS_TOKEN_FILE',str(secret))
    monkeypatch.setenv('RAG_METRICS_PORT','0')
    monkeypatch.setenv('RAG_METRICS_BIND','127.0.0.1')
    try:
        try:
            module.configure_private_exporter()
        except PermissionError:
            pytest.skip("sandbox refuses local TCP listeners")
        thread=module._thread
        module.configure_private_exporter()
        assert module._thread is thread
        module.shutdown_private_exporter()
        assert not thread.is_alive()
        assert module._server is None
        module.configure_private_exporter()
        assert module._thread is not thread
    finally:
        module.shutdown_private_exporter()


def test_server_bounds_admission_and_releases_on_error(monkeypatch):
    from scr.operational_metrics import PrivateMetricsServer
    from threading import BoundedSemaphore
    server=object.__new__(PrivateMetricsServer)
    server._slots=BoundedSemaphore(1)
    closed=[]
    server.shutdown_request=lambda request:closed.append(request)
    assert server._slots.acquire(blocking=False)
    server.process_request('rejected',('127.0.0.1',1))
    assert closed==['rejected']
    server._slots.release()
    def fail(*args):
        raise RuntimeError('thread start failed')
    monkeypatch.setattr(ThreadingHTTPServer,'process_request',fail)
    with pytest.raises(RuntimeError):
        server.process_request('failed',('127.0.0.1',1))
    assert server._slots.acquire(blocking=False)
