import json
from datetime import UTC, datetime, timedelta

import pytest

from tools.load import analyze as analyzer
from tools.load import sampler


def fixture():
    samples, events = [], []
    for t in range(0,91,5):
        jobs = [{'id':str(t),'accepted_at':t,'completed_at':t+2,'state':'delivered'}]
        samples.append({'timestamp':t,'phase':'2','resources':[{'component':'api','cpu_percent':20}],
                        'database':{'queue':{'depth':t/5,'uncertain':0,'oldest_age_s':0},'jobs':jobs}})
        events.append({'timestamp':t,'phase':'2','offered':10,'completed':5,'requests':20,'client_ms':6000})
    return samples, events


def test_breakpoint_uses_server_time_and_continuous_queue_growth():
    samples, events = fixture()
    result = analyzer.analyze(samples,events)
    stage = result['phases'][0]
    assert stage['server_ms'] == {'p50':2000,'p95':2000,'p99':2000}
    assert stage['client_ms']['p95'] == 6000
    assert stage['queue_slope_per_s'] == pytest.approx(0.2)
    assert 'queue_growing_for_60s' in stage['break_reasons']
    assert result['breakpoint'] == '2'
    assert result['recovery'] == 'unmeasured'


@pytest.mark.parametrize('fault',['drop','cpu','frappe'])
def test_generator_fault_invalidates_stage_even_if_slo_breaks(fault):
    samples, events = fixture()
    if fault == 'drop': events[0]['dropped_iterations'] = 1
    if fault == 'cpu': samples[0]['resources'].append({'component':'k6','cpu_percent':81})
    if fault == 'frappe': samples[0]['frappe'] = {'saturated':1}
    result = analyzer.analyze(samples,events)
    assert result['phases'][0]['outcome'] == 'invalid'
    assert result['breakpoint'] is None


def test_server_slo_errors_deadline_uncertain_and_recovery():
    samples, events = fixture()
    for sample in samples:
        sample['database']['jobs'][0]['completed_at'] = sample['timestamp']+500
    samples[0]['database']['queue']['uncertain'] = 1
    samples[0]['modal'] = {'mode':'modelled','running':45,'max_running':45}
    events[0].update(server_errors=1,timeouts=1)
    result = analyzer.analyze(samples,events)
    stage = result['phases'][0]
    assert {'server_p95_above_10s','5xx_above_0.1_percent','timeout','question_over_8_minutes','uncertain_or_stuck_job'} <= set(stage['break_reasons'])
    assert stage['first_error_at'] == 0
    assert stage['first_saturated']['components'] == ['modelled_gpu']
    recovery = dict(samples[-1],phase='recovery',timestamp=100)
    recovery['database'] = {'queue':{'depth':1},'jobs':[]}
    result = analyzer.analyze([recovery],[])
    assert 'recovery_failed' in result['phases'][0]['break_reasons']


def test_missing_timing_is_never_a_pass_and_late_completion_stays_in_acceptance_phase():
    result = analyzer.analyze([{'timestamp':0,'phase':'0'}])
    assert result['phases'][0]['outcome'] == 'unmeasured'
    samples = [{'timestamp':0,'phase':'a','database':{'jobs':[{'id':'x','accepted_at':0,'completed_at':None,'state':'pending'}],'queue':{'depth':1}}},
               {'timestamp':20,'phase':'recovery','database':{'jobs':[{'id':'x','accepted_at':0,'completed_at':12,'state':'delivered'}],'queue':{'depth':0}}}]
    result = analyzer.analyze(samples,phases=[{'name':'a','start':0,'end':10},{'name':'recovery','start':10,'end':30}])
    assert result['phases'][0]['server_ms']['p95'] == 12000
    assert result['phases'][1]['server_ms']['p95'] is None


def test_sampler_omits_error_strings_and_parses_resources_metrics():
    def fetch(url):
        if url.endswith('bad'): raise ValueError('sensitive-password-do-not-copy')
        if url.endswith('stats'): return '{"running":1}'
        return 'rag_stage_events{stage="answer"} 2\n# comment\nqdrant_requests 4\nsecret_metric 1\n'
    sample = sampler.collect({'frappe':'http://localhost/stats','gateway':'http://localhost/metrics','modal':'http://localhost/bad'},fetcher=fetch,resource_reader=lambda _:[])
    assert sample['frappe']['running'] == 1
    assert sample['gateway'] == {'rag_stage_events':2,'qdrant_requests':4}
    assert sample['errors'] == {'modal':'ValueError'}
    assert 'password' not in json.dumps(sample)
    docker = sampler.resources(runner=lambda _:json.dumps({'Name':'k6','CPUPerc':'81.5%','MemPerc':'2.0%'}))
    assert docker[0]['cpu_percent'] == 81.5
    kube = sampler.resources('kubectl',runner=lambda _:'local api abc 250m 12Mi\n')
    assert kube[0]['cpu_millicores'] == 250 and 'cpu_percent' not in kube[0]
    assert sampler.quantity('1Gi') == 1024**3


def test_sampler_local_guard_and_k6_adapter():
    for url in ['http://example.com/metrics','http://user:password@localhost/metrics']:
        with pytest.raises(ValueError): sampler.local_url(url)
    event = list(analyzer.k6_events([json.dumps({'type':'Point','metric':'load_server_errors','data':{'time':'2026-11-29T00:00:00Z','value':1,'tags':{'phase':'1'}}})]))[0]
    assert event['server_errors'] == 1 and event['phase'] == '1'
    assert 'غير مقاس' in analyzer.markdown(analyzer.analyze([{'timestamp':0}]))


def test_sampler_database_is_read_only_bounded_and_guarded():
    statements = []
    class Rows:
        def __init__(self, rows): self.rows = rows
        def __iter__(self): return iter(self.rows)
        def mappings(self): return self
        def one(self): return self.rows[0]
        def all(self): return self.rows
        def first(self): return self.rows[0] if self.rows else None
    class Connection:
        def __enter__(self): return self
        def __exit__(self,*_): pass
        def exec_driver_sql(self, statement):
            statements.append(statement)
            if statement == 'SHOW GLOBAL STATUS': return Rows([('Threads_running','2'),('unwanted','3')])
            if statement.startswith('SHOW GLOBAL VARIABLES'): return Rows([('max_connections','100')])
            return Rows([])
        def execute(self, statement, params):
            statement = str(statement)
            statements.append(statement)
            assert params['synthetic'] == '%@load-test.invalid'
            if 'COUNT(*)' in statement: return Rows([{'accepted':2,'completed':1,'depth':1,'uncertain':0,'oldest_age_s':5}])
            return Rows([{'id':'job','accepted_at':datetime(2026,11,29),'completed_at':None,'state':'pending'}])
        def rollback(self): statements.append('ROLLBACK')
    class Engine:
        def connect(self): return Connection()
        def dispose(self): statements.append('DISPOSE')
    def factory(*args,**kwargs): return Engine()
    data = sampler.database_snapshot('mysql+pymysql://synthetic@localhost/rag_load_test',datetime.now(),datetime.now(),engine_factory=factory)
    assert data['queue']['depth'] == 1
    assert data['jobs'][0]['completed_at'] is None
    assert statements[0] == 'START TRANSACTION READ ONLY'
    assert statements[-2:] == ['ROLLBACK','DISPOSE']
    assert all(s.startswith(('START TRANSACTION READ ONLY','SHOW GLOBAL','SELECT','ROLLBACK','DISPOSE')) for s in statements)
    assert any('LIMIT 10001' in s for s in statements)
    with pytest.raises(ValueError): sampler.database_snapshot('mysql+pymysql://synthetic@remote.example/rag_local',None,None,engine_factory=factory)
    with pytest.raises(ValueError): sampler.database_snapshot('mysql+pymysql://synthetic@localhost/production',None,None,engine_factory=factory)


def test_phase_clocks_align_samples_with_k6_stages():
    events = [{'timestamp':100,'phase':'0','clock_ms':0,'phase_start_ms':0,'phase_end_ms':10000},
              {'timestamp':110,'phase':'1','clock_ms':10000,'phase_start_ms':10000,'phase_end_ms':20000},
              {'timestamp':119,'phase':'1','requests':1}]
    phases = analyzer.inferred_phases(events)
    assert phases[0] == {'name':'0','start':100,'end':110}
    result = analyzer.analyze([{'timestamp':105},{'timestamp':115}],events,phases=phases)
    assert [p['phase'] for p in result['phases']] == ['0','1']


def test_kubernetes_cpu_is_measured_against_limits_without_reading_pod_env():
    calls = []
    def runner(args):
        calls.append(args)
        return 'load generator k6 900m 20Mi\n' if args[1] == 'top' else 'load generator k6 1000m\n'
    row = sampler.resources('kubectl',runner=runner)[0]
    assert row['cpu_percent'] == 90
    assert 'resources.limits.cpu' in calls[1][-1]
    assert '.env' not in calls[1][-1]


def test_late_client_completion_uses_accepted_phase_tag():
    phases = [{'name':'0','start':0,'end':10},{'name':'1','start':10,'end':30}]
    events = [{'timestamp':20,'phase':'0','tagged_phase':True,'client_ms':20000,'completed':1}]
    result = analyzer.analyze([{'timestamp':5},{'timestamp':15}],events,phases=phases)
    assert result['phases'][0]['client_ms']['p95'] == 20000
    assert result['phases'][1]['client_ms']['p95'] is None


def test_gateway_saturation_is_derived_per_pool_not_from_a_sum_of_capacities():
    text = '\n'.join([
        'gateway_pool_inflight{pool="gpu",priority="interactive"} 8',
        'gateway_pool_inflight{pool="idle",priority="interactive"} 0',
        'gateway_pool_capacity{pool="gpu",limit="capacity"} 8',
        'gateway_pool_capacity{pool="gpu",limit="interactive_reserve"} 4',
        'gateway_pool_capacity{pool="idle",limit="capacity"} 100',
        'collections_total 2'])
    data = sampler.metrics(text)
    assert data['gateway_pool_utilization'] == 1
    assert 'gateway_pool' in analyzer.saturated({'gateway':data})
    assert data['collections_total'] == 2


def test_recovery_does_not_require_new_questions_to_pass():
    samples = [{'timestamp':t,'phase':'recovery','database':{'queue':{'depth':0,'uncertain':0,'oldest_age_s':0},'jobs':[]}} for t in (0,5,10)]
    result = analyzer.analyze(samples)
    assert result['recovery'] == 'passed'
    assert result['phases'][0]['server_ms']['p95'] is None


def test_unfinished_jobs_cannot_disappear_from_a_passing_stage():
    samples = [{'timestamp':t,'database':{'queue':{'depth':1},'jobs':[{'id':'x','accepted_at':0,'completed_at':None,'state':'pending'}]}} for t in (0,5)]
    stage = analyzer.analyze(samples,[{'timestamp':0,'requests':1}])['phases'][0]
    assert stage['outcome'] == 'unmeasured'
    assert 'incomplete_jobs' in stage['unmeasured']
