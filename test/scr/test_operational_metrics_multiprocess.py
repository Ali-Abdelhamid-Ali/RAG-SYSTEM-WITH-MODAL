"""Use fresh interpreters: prometheus_client freezes ValueClass at import time."""
from __future__ import annotations

import errno
import multiprocessing
import os
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest


TRACE_ID = '1234567890abcdef1234567890abcdef'


def _worker(connection, directory, action, amount=0, port=0, token_file=''):
    # No application/Prometheus imports at module scope: spawn must choose its
    # backend independently of pytest's already-imported single-process client.
    try:
        if action == 'late_import':
            import prometheus_client  # noqa: F401
        os.environ.update({
            'RAG_METRICS_MULTIPROC_DIR': directory,
            'PROMETHEUS_MULTIPROC_DIR': directory,
            'RAG_METRICS_BIND_RETRY_SECONDS': '.02',
        })
        os.environ.pop('prometheus_multiproc_dir', None)
        from scr import operational_metrics as module
        from prometheus_client import Counter, generate_latest
        from prometheus_client.openmetrics.exposition import generate_latest as openmetrics

        if action in {'write', 'scrape'}:
            metrics = module.StageMetrics()
            # A gateway import registers native metrics in the default registry.
            native_counter = Counter('gateway_multiprocess_test_total', 'Gateway native registry')
            assert metrics.scrape_registry() is not metrics.scrape_registry()
            assert module._exemplar({'trace_id': TRACE_ID}) is None
            if action == 'write':
                # Verify both the pinned client's native exemplar API (no-op)
                # and the application's explicit omission in this storage mode.
                metrics.events.labels('generation', 'stage_end', 'success').inc(amount, exemplar={'trace_id': TRACE_ID})
                metrics.duration.labels('generation', 'success').observe(amount, exemplar={'trace_id': TRACE_ID})
                native_counter.inc(amount)
            connection.send(('ok', generate_latest(metrics.scrape_registry()).decode(), openmetrics(metrics.scrape_registry()).decode(), generate_latest(module.scrape_registry()).decode()))
            return
        os.environ.update({
            'RAG_METRICS_ENABLED': 'true',
            'RAG_METRICS_TOKEN_FILE': token_file,
            'RAG_METRICS_BIND': '127.0.0.1',
            'RAG_METRICS_PORT': str(port),
        })
        module.configure_private_exporter()
        module._metrics.events.labels('generation', 'stage_end', 'success').inc(amount)
        thread = module._thread
        module.configure_private_exporter()
        assert module._thread is thread
        connection.send(('ready', module._server.server_port if module._server else None))
        while True:
            command = connection.recv()
            if command == 'stop':
                module.shutdown_private_exporter()
                assert not thread.is_alive()
                connection.send(('stopped',))
                return
            if command == 'state':
                connection.send(('state', module._server.server_port if module._server else None))
    except BaseException as error:
        connection.send(('error', type(error).__name__, str(error)))
    finally:
        connection.close()


def _spawn(directory, action, **kwargs):
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child, str(directory), action), kwargs=kwargs)
    process.start()
    child.close()
    return process, parent


def _receive(connection):
    assert connection.poll(15), 'metrics child did not respond'
    return connection.recv()


def _finish(process, connection):
    connection.close()
    process.join(timeout=5)
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)
    assert process.exitcode == 0


@pytest.mark.enable_socket
def test_two_processes_aggregate_counters_histograms_and_ignore_exemplars(tmp_path):
    children = [_spawn(tmp_path, 'write', amount=amount) for amount in (2, 5)]
    try:
        for _, connection in children:
            result = _receive(connection)
            assert result[0] == 'ok', result
    finally:
        for process, connection in children:
            _finish(process, connection)
    process, connection = _spawn(tmp_path, 'scrape')
    try:
        result = _receive(connection)
        assert result[0] == 'ok', result
        _, text, openmetrics, native = result
        assert 'rag_stage_events_total{event="stage_end",outcome="success",stage="generation"} 7.0' in text
        assert 'rag_stage_duration_seconds_count{outcome="success",stage="generation"} 2.0' in text
        assert 'rag_stage_duration_seconds_sum{outcome="success",stage="generation"} 7.0' in text
        assert 'gateway_multiprocess_test_total' not in text
        assert 'gateway_multiprocess_test_total 7.0' in native
        assert 'rag_stage_' not in native
        assert text.count('rag_stage_events_total{') == 1
        assert not any(line.startswith('process_') for line in text.splitlines())
        assert TRACE_ID not in openmetrics and 'trace_id' not in openmetrics
    finally:
        _finish(process, connection)


@pytest.mark.enable_socket
def test_import_before_configuration_is_rejected(tmp_path):
    process, connection = _spawn(tmp_path, 'late_import')
    try:
        result = _receive(connection)
        assert result[:2] == ('error', 'ValueError'), result
        assert 'imported before metrics storage configuration' in result[2]
    finally:
        _finish(process, connection)


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(['127.0.0.1'])
def test_second_worker_retries_bind_and_takes_over_scraping(tmp_path):
    token = tmp_path / 'token'
    token.write_text('x' * 32)
    children = []
    try:
        first, owner = _spawn(tmp_path, 'serve', amount=2, token_file=str(token))
        children.append((first, owner))
        ready = _receive(owner)
        assert ready[0] == 'ready', ready
        port = ready[1]
        second, follower = _spawn(tmp_path, 'serve', amount=5, port=port, token_file=str(token))
        children.append((second, follower))
        assert _receive(follower) == ('ready', None)
        request = Request(f'http://127.0.0.1:{port}/metrics', headers={'Authorization': 'Bearer ' + 'x' * 32})
        with urlopen(request, timeout=3) as response:
            assert 'stage="generation"} 7.0' in response.read().decode()
        owner.send('stop')
        assert _receive(owner) == ('stopped',)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            follower.send('state')
            if _receive(follower) == ('state', port):
                break
            time.sleep(.02)
        else:
            pytest.fail('follower did not acquire the closed listener')
        with urlopen(request, timeout=3) as response:
            assert 'stage="generation"} 7.0' in response.read().decode()
        follower.send('stop')
        assert _receive(follower) == ('stopped',)
    finally:
        for process, connection in children:
            if process.is_alive():
                try:
                    connection.send('stop')
                    _receive(connection)
                except (BrokenPipeError, EOFError):
                    pass
            _finish(process, connection)


@pytest.mark.parametrize('number', [errno.EADDRINUSE, errno.EACCES, errno.EADDRNOTAVAIL])
@pytest.mark.parametrize('multiproc', [False, True])
def test_only_address_in_use_is_retryable_in_multiprocess(monkeypatch, tmp_path, number, multiproc):
    from scr import operational_metrics as module
    def fail(*args):
        raise OSError(number, 'synthetic bind failure')
    monkeypatch.setattr(module, 'PrivateMetricsServer', fail)
    monkeypatch.setattr(module, 'METRICS_SETTINGS', SimpleNamespace(multiproc_dir=tmp_path if multiproc else None))
    if multiproc and number == errno.EADDRINUSE:
        assert module._bind_server(('127.0.0.1', 9108), object()) is None
    else:
        with pytest.raises(OSError) as error:
            module._bind_server(('127.0.0.1', 9108), object())
        assert error.value.errno == number


def test_default_registry_and_exemplars_remain_unchanged():
    from scr import operational_metrics as module
    from prometheus_client import ProcessCollector
    from prometheus_client.openmetrics.exposition import generate_latest
    metrics = module.StageMetrics()
    assert metrics.scrape_registry() is metrics.registry
    # On macOS ProcessCollector has no /proc samples but remains registered.
    assert any(isinstance(collector, ProcessCollector) for collector in metrics.registry._collector_to_names)
    assert module._exemplar({'trace_id': TRACE_ID}) == {'trace_id': TRACE_ID}
    metrics.events.labels('generation', 'stage_end', 'success').inc(exemplar=module._exemplar({'trace_id': TRACE_ID}))
    assert TRACE_ID in generate_latest(metrics.registry).decode()


def test_retry_thread_takes_ownership_and_stops_without_network(monkeypatch, tmp_path):
    from scr import operational_metrics as module
    attempted, available, serving, closed = (Event() for _ in range(4))
    server = SimpleNamespace(serve_forever=lambda: (serving.set(), closed.wait(3)))
    def bind(*args):
        attempted.set()
        return server if available.is_set() else None
    monkeypatch.setattr(module, 'METRICS_SETTINGS', SimpleNamespace(multiproc_dir=tmp_path, bind_retry_seconds=.01))
    monkeypatch.setattr(module, '_bind_server', bind)
    monkeypatch.setattr(module, '_server', None)
    stop = Event()
    thread = Thread(target=module._serve_multiprocess, args=(None, ('127.0.0.1', 9108), object(), stop))
    thread.start()
    try:
        assert attempted.wait(2)
        assert module._server is None and thread.is_alive()
        available.set()
        assert serving.wait(2)
        assert module._server is server
    finally:
        stop.set()
        closed.set()
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_stopped_follower_does_not_attempt_another_bind(monkeypatch):
    from scr import operational_metrics as module
    def unexpected_bind(*args):
        pytest.fail('stopped follower must not bind')
    monkeypatch.setattr(module, '_bind_server', unexpected_bind)
    stop = Event()
    stop.set()
    module._serve_multiprocess(None, ('127.0.0.1', 9108), object(), stop)


@pytest.mark.parametrize('extra', [
    {}, {'PROMETHEUS_MULTIPROC_DIR': ''}, {'PROMETHEUS_MULTIPROC_DIR': '/other'},
    {'PROMETHEUS_MULTIPROC_DIR': '/same', 'prometheus_multiproc_dir': '/other'},
])
def test_multiprocess_environment_must_be_configured_consistently(tmp_path, extra):
    from scr.telemetry.metrics_settings import MetricsSettings
    extra = {key: str(tmp_path) if value == '/same' else value for key, value in extra.items()}
    with pytest.raises(ValueError, match='PROMETHEUS_MULTIPROC_DIR|Conflicting legacy'):
        MetricsSettings.from_env({'RAG_METRICS_MULTIPROC_DIR': str(tmp_path), **extra})


@pytest.mark.parametrize('standard', ['PROMETHEUS_MULTIPROC_DIR', 'prometheus_multiproc_dir'])
def test_even_empty_standard_variable_selects_client_multiprocess_mode(standard):
    from scr.telemetry.metrics_settings import MetricsSettings
    with pytest.raises(ValueError, match='before Python starts'):
        MetricsSettings.from_env({standard: ''})


@pytest.mark.parametrize('retry', ['0', '-1', 'nan', 'inf', '301', 'bad'])
def test_retry_interval_is_bounded_and_typed(tmp_path, retry):
    from scr.telemetry.metrics_settings import MetricsSettings
    with pytest.raises(ValueError, match='RAG_METRICS_BIND_RETRY_SECONDS'):
        MetricsSettings.from_env({'RAG_METRICS_MULTIPROC_DIR': str(tmp_path), 'PROMETHEUS_MULTIPROC_DIR': str(tmp_path), 'RAG_METRICS_BIND_RETRY_SECONDS': retry})


def test_valid_typed_settings_reject_later_environment_changes(tmp_path):
    from scr.telemetry.metrics_settings import MetricsSettings
    environment = {'RAG_METRICS_MULTIPROC_DIR': str(tmp_path), 'PROMETHEUS_MULTIPROC_DIR': str(tmp_path), 'RAG_METRICS_BIND_RETRY_SECONDS': '.05'}
    settings = MetricsSettings.from_env(environment)
    assert settings.multiproc_dir == tmp_path.resolve()
    assert settings.bind_retry_seconds == .05
    with pytest.raises(ValueError, match='changed after initialization'):
        settings.validate_environment({})
