export function thresholds(profile) {
 const abort=profile==='breakpoint';
 return {checks:['rate>0.99'],http_req_failed:['rate<0.001'],
 load_server_errors:[{threshold:'rate<=0.001',abortOnFail:abort,delayAbortEval:'60s'}],
 journey_server_ms:[{threshold:'p(95)<=10000',abortOnFail:abort,delayAbortEval:'60s'}],
 journey_timeouts:[{threshold:'count==0',abortOnFail:abort,delayAbortEval:'60s'}],
 dropped_iterations:[{threshold:'count==0',abortOnFail:true,delayAbortEval:'10s'}]};
}
