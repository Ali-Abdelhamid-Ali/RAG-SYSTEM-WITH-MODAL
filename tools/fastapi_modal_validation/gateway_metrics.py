"""Allowlisted counters from the owned gateway; /metrics does not wake Modal."""
import math
import os
from urllib.parse import urlsplit
import httpx
from prometheus_client.parser import text_string_to_metric_families
from .validate import require

SERVICES={'medmo-8b-fp8','bge-m3','bge-m3-hybrid-v1','bge-reranker-v2-m3'}
NAMES={'gateway_upstream_requests_total','gateway_cold_start_retries_total'}

def snapshot():
    url=os.environ['MODEL_GATEWAY_URL'].rstrip('/');p=urlsplit(url)
    require(p.scheme=='http' and p.hostname=='gateway' and not p.username and not p.password and not p.query and not p.fragment and p.path=='')
    with httpx.Client(timeout=10,follow_redirects=False) as client:
        response=client.get(url+'/metrics')
    require(response.status_code==200 and len(response.content)<=1048576)
    counters={};started=None
    for family in text_string_to_metric_families(response.text):
        for sample in family.samples:
            if sample.name=='process_start_time_seconds':
                require(math.isfinite(sample.value) and sample.value>0);started=sample.value
            if sample.name not in NAMES:continue
            labels=sample.labels
            if labels.get('service') not in SERVICES:continue
            if sample.name=='gateway_upstream_requests_total':
                if set(labels)!={'service','status'}:continue
                status=labels['status']
                if not (status.isdecimal() and len(status)==3 or status in {'network_error','health_network_error'} or status.startswith('health_') and status[7:].isdecimal() and len(status)==10):continue
                key=sample.name+'|'+labels['service']+'|'+status
            else:
                if set(labels)!={'service'}:continue
                key=sample.name+'|'+labels['service']
            require(math.isfinite(sample.value) and sample.value>=0)
            counters[key]=sample.value
    require(started is not None)
    return {'process_start_time_seconds':started,'counters':counters}

def delta(before,after):
    require(before['process_start_time_seconds']==after['process_start_time_seconds'])
    keys=set(before['counters'])|set(after['counters'])
    result={key:after['counters'].get(key,0)-before['counters'].get(key,0) for key in sorted(keys)}
    require(all(value>=0 for value in result.values()))
    return result
