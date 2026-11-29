import {config} from './config.js';
const escape=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
export function summary(data){
 const metrics=data.metrics||{};
 const tests=Object.keys(metrics).flatMap(m=>Object.entries(metrics[m].thresholds||{}).map(([t,v])=>({name:m+' '+t,ok:v.ok})));
 const phases=Object.keys(metrics).filter(m=>m.includes('phase:')).map(m=>({metric:m,...metrics[m].values}));
 const result={mode:config.latency,server_timing_source:'sampler accepted_at/completed_at; missing timing is unmeasured',phases,...data};
 const junit=`<?xml version="1.0"?><testsuite name="k6" tests="${tests.length}" failures="${tests.filter(t=>!t.ok).length}">${tests.map(t=>`<testcase name="${escape(t.name)}">${t.ok?'':'<failure message="threshold failed"/>'}</testcase>`).join('')}</testsuite>`;
 const rows=phases.map(p=>`<tr><td>${escape(p.metric)}</td><td>${escape(JSON.stringify(p))}</td></tr>`).join('');
 return {'summary.json':JSON.stringify(result,null,2),'summary.html':`<!doctype html><meta charset="utf-8"><h1>Load: ${escape(config.latency)}</h1><p>Server timing requires sampler; client timing includes Retry-After.</p><table>${rows}</table><pre>${escape(JSON.stringify(result,null,2))}</pre>`,'junit.xml':junit};
}
